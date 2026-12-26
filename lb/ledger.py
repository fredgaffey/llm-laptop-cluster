"""lb-ledger: the central usage service. One per tailnet.

Every POLL seconds it reads each Claude account's live limits from Claude
Code's own `rate_limit_event` (stream-json output of a tiny Haiku prompt,
about 2 s and a third of a cent), stores the readings in SQLite, and answers
over HTTP in milliseconds:

    GET  /usage                  latest reading per account + pacing advice
    GET  /history?hours=6        readings, for charts and calibration
    GET  /slots                  who holds agent slots now
    POST /slots/acquire          {"holder", "project"} -> {"granted", "slot_id", "account", ...}
    POST /slots/renew            {"slot_id"}   (every minute; leases last LEASE s)
    POST /slots/release          {"slot_id"}
    POST /report                 {"account", "event"}: a rate_limit_event seen elsewhere
    POST /claims                 {"holder", "agents", "project"}: agent count without
                                 leases (like claims.json); expires after CLAIM_TTL s
    GET  /claims                 current claims
    POST /nodes/report           a machine's load snapshot (lb-agent, every 15 s)
    GET  /nodes                  latest snapshot per machine
    GET  /nodes/history?hours=6  cpu %, memory %, GPU % per machine
    GET  /network                tailnet peers: online, direct or relayed, traffic
    GET  /jobs                   Nomad jobs and allocations (when Nomad runs)
    GET  /                       the web dashboard

Reads are open to the tailnet. Writes need the header X-LB-Token (the token
is in ~/.config/lb/ledger.token on each machine).

    python3 -m lb.ledger [--bind 100.x.y.z] [--port 7480] [--poll 60]
    python3 -m lb.ledger --poll 0 ...              # serve only (wombat: no Claude login there)
    python3 -m lb.ledger --report-to URL --poll 60  # probe here, POST /report to URL (Mac, deb)

The hub is wombat (http://100.79.119.47:7480; lb-sched also answers GET /usage,
/history, /slots and /claims on :7490). The Mac and deb run reporters: either one
keeps the readings fresh. Each skips its probe when the hub's reading is already fresh,
so two reporters cost no more than one.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from lb.claude import load_accounts

DB = os.path.expanduser("~/.local/share/lb/ledger.sqlite")
TOKEN_FILE = os.path.expanduser("~/.config/lb/ledger.token")
PROBE_DIR = os.path.expanduser("~/.cache/lb/probe")  # empty folder: no CLAUDE.md to load
LEASE = 120
NO_NEW_AT = 90.0     # % of the 5-hour window: no new agents
STOP_AT = 97.0       # %: running agents finish their step and stop
MAX_SLOTS = 8        # hard ceiling whatever the maths says
CLAIM_TTL = 900      # a claim not refreshed for 15 min no longer counts
NODE_KEEP = 2 * 86400  # keep machine samples this long
NODE_STALE = 60        # s without a report: machine shown as offline
DASHBOARD = os.path.join(os.path.dirname(__file__), "dashboard.html")
PRIOR_PER_AGENT = 8.0  # %/h per agent until the data says otherwise (hub, 2026-12-21: 6-10)


# ---------------------------------------------------------------- readings
def parse_event(ev: dict) -> dict | None:
    """rate_limit_event.rate_limit_info -> {five_hour: {...}, seven_day: {...}}."""
    info = ev.get("rate_limit_info", ev)
    windows = info.get("unifiedWindows") or {}
    out = {}
    for w in ("five_hour", "seven_day"):
        if w in windows:
            u = windows[w]
            out[w] = {"pct": round(100 * float(u.get("utilization", 0)), 1),
                      "resets_at": int(u.get("resetsAt", 0)),
                      "status": u.get("status", "")}
    return out or None


def probe(config_dir: str) -> dict | None:
    """One tiny Haiku prompt; return the parsed rate_limit_event, if any."""
    os.makedirs(PROBE_DIR, exist_ok=True)
    env = dict(os.environ, CLAUDE_CONFIG_DIR=os.path.expanduser(config_dir), LB_NO_AGENTHOOK="1")
    p = subprocess.run(
        ["claude", "-p", "Reply with one word: ok", "--model", "haiku",
         "--output-format", "stream-json", "--verbose"],
        cwd=PROBE_DIR, env=env, capture_output=True, text=True, timeout=120)
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "rate_limit_event":
            return parse_event(d)
    return None


# ---------------------------------------------------------------- store
class Store:
    def __init__(self, path: str = DB):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.path = path
        self.lock = threading.Lock()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS readings(
                account TEXT, ts REAL, five_pct REAL, five_reset INTEGER,
                week_pct REAL, week_reset INTEGER, source TEXT);
            CREATE INDEX IF NOT EXISTS readings_acct_ts ON readings(account, ts);
            CREATE TABLE IF NOT EXISTS claims(
                holder TEXT PRIMARY KEY, agents INTEGER, project TEXT, updated REAL);
            CREATE TABLE IF NOT EXISTS node_samples(
                name TEXT, ts REAL, data TEXT);
            CREATE INDEX IF NOT EXISTS node_samples_ts ON node_samples(ts);
            CREATE TABLE IF NOT EXISTS tokens(
                machine TEXT, ts_from REAL, ts_to REAL, data TEXT);
            CREATE INDEX IF NOT EXISTS tokens_ts ON tokens(ts_to);
            CREATE TABLE IF NOT EXISTS usd_minutes(
                machine TEXT, minute INTEGER, usd REAL, PRIMARY KEY(machine, minute));
            CREATE TABLE IF NOT EXISTS tracker(
                ts REAL PRIMARY KEY, session REAL, weekly REAL, session_resets TEXT,
                weekly_resets TEXT, note TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS slots(
                id TEXT PRIMARY KEY, holder TEXT, project TEXT, account TEXT,
                acquired REAL, expires REAL);
        """)
        from lb import usagedb
        usagedb.init(self.db)
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(readings)")]
        if "agents" not in cols:
            self.db.execute("ALTER TABLE readings ADD COLUMN agents INTEGER")
            self.db.commit()

    def add_reading(self, account: str, r: dict, ts: float, source: str, agents: int | None = None) -> None:
        f, w = r.get("five_hour", {}), r.get("seven_day", {})
        if agents is None:
            agents = self.agents(ts)
        with self.lock:
            self.db.execute("INSERT INTO readings (account, ts, five_pct, five_reset, week_pct, week_reset, source, agents)"
                            " VALUES (?,?,?,?,?,?,?,?)",
                            (account, ts, f.get("pct"), f.get("resets_at"),
                             w.get("pct"), w.get("resets_at"), source, agents))
            self.db.commit()

    def set_claim(self, holder: str, agents: int, project: str, now: float) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO claims VALUES (?,?,?,?)", (holder, agents, project, now))
            self.db.commit()

    def claims(self, now: float) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT holder, agents, project, updated FROM claims WHERE updated >= ?",
                                   (now - CLAIM_TTL,)).fetchall()
        return [dict(zip(("holder", "agents", "project", "updated"), r)) for r in rows]

    def agents(self, now: float) -> int:
        """Running agents: leased slots plus claimed counts."""
        return len(self.live_slots(now)) + sum(c["agents"] for c in self.claims(now))

    def history(self, account: str, since: float) -> list[tuple]:
        with self.lock:
            return self.db.execute(
                "SELECT ts, five_pct, five_reset, week_pct, week_reset, agents FROM readings "
                "WHERE account=? AND ts>=? ORDER BY ts", (account, since)).fetchall()

    def latest(self, account: str):
        with self.lock:
            return self.db.execute(
                "SELECT ts, five_pct, five_reset, week_pct, week_reset, source FROM readings "
                "WHERE account=? ORDER BY ts DESC LIMIT 1", (account,)).fetchone()

    def live_slots(self, now: float) -> list[dict]:
        with self.lock:
            self.db.execute("DELETE FROM slots WHERE expires < ?", (now,))
            self.db.commit()
            rows = self.db.execute("SELECT id, holder, project, account, acquired, expires FROM slots").fetchall()
        keys = ("slot_id", "holder", "project", "account", "acquired", "expires")
        return [dict(zip(keys, r)) for r in rows]

    def put_slot(self, s: dict) -> None:
        with self.lock:
            self.db.execute("INSERT INTO slots VALUES (?,?,?,?,?,?)",
                            (s["slot_id"], s["holder"], s["project"], s["account"], s["acquired"], s["expires"]))
            self.db.commit()

    def renew(self, slot_id: str, until: float) -> bool:
        with self.lock:
            n = self.db.execute("UPDATE slots SET expires=? WHERE id=?", (until, slot_id)).rowcount
            self.db.commit()
        return n == 1

    def release(self, slot_id: str) -> bool:
        with self.lock:
            n = self.db.execute("DELETE FROM slots WHERE id=?", (slot_id,)).rowcount
            self.db.commit()
        return n == 1


# ---------------------------------------------------------------- pacing
def machine_name() -> str:
    """A stable name. On a Mac, gethostname() can be the ISP's reverse DNS
    (e.g. 60-241-170-18), so prefer the Mac's own LocalHostName."""
    if os.environ.get("LB_NODE"):
        return os.environ["LB_NODE"]
    if sys.platform == "darwin":
        try:
            return subprocess.run(["/usr/sbin/scutil", "--get", "LocalHostName"], capture_output=True,
                                  text=True, timeout=5).stdout.strip().lower() or socket.gethostname()
        except OSError:
            pass
    return socket.gethostname().split(".")[0].lower()


def _node_methods():
    # ------------------------------------------------ tokens and plan size
    def add_tokens(self, machine: str, body: dict) -> None:
        with self.lock:
            self.db.execute("INSERT INTO tokens VALUES (?,?,?,?)",
                            (machine, float(body["from"]), float(body["to"]), json.dumps(body.get("by_model") or {})))
            self.db.commit()

    def import_tracker(self, lines: list[str]) -> int:
        """readings.jsonl of ~/junkcode/usage-tracker (Oct-Dec 2026, Mac-only token counts)."""
        import datetime as dt
        n = 0
        with self.lock:
            for line in lines:
                try:
                    r = json.loads(line)
                    ts = dt.datetime.fromisoformat(r["at"].replace("Z", "+00:00")).timestamp()
                except (ValueError, KeyError):
                    continue
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO tracker VALUES (?,?,?,?,?,?,?)",
                    (ts, r.get("session"), r.get("weekly"), r.get("sessionResets"), r.get("weeklyResets"),
                     r.get("note"), json.dumps(r.get("tokensSincePrev") or {})))
                n += cur.rowcount
            self.db.commit()
        return n

    @staticmethod
    def _sum(by_model: dict) -> dict:
        """Totals of a {model: bucket} report, including its API-equivalent USD
        (exact per-message sums when the reporter sent them; else priced here)."""
        from lb.prices import bucket_usd
        t = {"total": 0, "output": 0, "messages": 0, "usd": 0.0}
        for model, b in by_model.items():
            t["total"] += sum(b.get(k, 0) for k in ("input", "cacheWrite", "cacheRead", "output"))
            t["output"] += b.get("output", 0)
            t["messages"] += b.get("messages", 0)
            t["usd"] += bucket_usd(model, b)
        t["usd"] = round(t["usd"], 4)
        return t

    def plan(self, account: str) -> list[dict]:
        """Per week: how much of the weekly limit was used and what it cost in tokens,
        so tokens per 1% (the real size of the plan) can be watched week by week.
        Old weeks come from the tracker (Mac tokens only); new ones from the ledger
        readings plus every machine's token reports."""
        import datetime as dt
        weeks: dict[str, dict] = {}
        rows = self.db.execute("SELECT ts, weekly, data FROM tracker ORDER BY ts").fetchall()
        # Exact API value per minute from every machine's logs (backfill), when present:
        # priced per message by the model actually used then.
        mins = self.db.execute("SELECT CAST(ts / 60 AS INT) * 60 AS minute, TOTAL(usd_then) FROM message_cost "
                               "GROUP BY minute ORDER BY minute").fetchall()
        mm = [m for m, _ in mins]
        cum = [0.0]
        for _, u in mins:
            cum.append(cum[-1] + u)
        import bisect

        def usd_between(a: float, b: float) -> float | None:
            if not mm or a < mm[0] - 86400:
                return None
            return cum[bisect.bisect_right(mm, b)] - cum[bisect.bisect_right(mm, a)]

        def window(ts: float) -> tuple[str, float]:
            """The weekly-limit window a time falls in: it resets Tuesday 09:00 local."""
            d = dt.datetime.fromtimestamp(ts)
            r = d.replace(hour=9, minute=0, second=0, microsecond=0) + dt.timedelta(days=(1 - d.weekday()) % 7)
            if r <= d:
                r += dt.timedelta(days=7)
            return "to " + r.strftime("%a %d %b"), r.timestamp()
        # Old tracker: it sometimes read two or three meters (likely more than one
        # account) interleaved, so whole weeks can't be trusted. Split the readings into
        # continuous tracks (each reading joins the track it continues: +0..8 %), and use
        # only long steady ones. Each is priced exactly from usd_minutes when present.
        tracks: list[dict] = []
        for ts, weekly, data in rows:
            if weekly is None:
                continue
            fits = [k for k in tracks if 0 <= weekly - k["last"] <= 8 and ts - k["t1"] < 12 * 3600]
            if fits:
                k = min(fits, key=lambda k: weekly - k["last"])
            else:
                k = {"t0": ts, "p0": weekly, "n": 0, "tok": {"total": 0, "output": 0, "usd": 0.0}}
                tracks.append(k)
            k.update(last=weekly, t1=ts, n=k["n"] + 1)
            t = self._sum(json.loads(data or "{}"))
            for f in ("total", "output", "usd"):
                k["tok"][f] += t[f]
        for k in tracks:
            pct = k["last"] - k["p0"]
            if k["n"] < 60 or pct < 8 or k["t1"] - k["t0"] < 18 * 3600:   # long, steady stretches only
                continue
            exact = usd_between(k["t0"], k["t1"])
            label = (dt.datetime.fromtimestamp(k["t0"]).strftime("%d %b") + "–"
                     + dt.datetime.fromtimestamp(k["t1"]).strftime("%d %b"))
            weeks["T" + str(k["t0"])] = {
                "week": label, "pct": float(pct), "total": k["tok"]["total"], "output": k["tok"]["output"],
                "usd": exact if exact is not None else k["tok"]["usd"],
                "machines": "all machines (from logs)" if exact is not None else "Mac only",
                "start": k["t0"], "end": k["t1"], "source": "tracker"}
        # ledger era: per weekly window
        for reset, lo, hi, t0, t1 in self.db.execute(
                "SELECT week_reset, MIN(week_pct), MAX(week_pct), MIN(ts), MAX(ts) FROM readings "
                "WHERE account=? AND week_pct IS NOT NULL GROUP BY week_reset ORDER BY week_reset", (account,)):
            toks = {"total": 0, "output": 0, "usd": 0.0}
            machines = set()
            for m, data in self.db.execute("SELECT machine, data FROM tokens WHERE ts_to > ? AND ts_to <= ?", (t0, t1)):
                s_ = self._sum(json.loads(data or "{}"))
                toks["total"] += s_["total"]
                toks["output"] += s_["output"]
                toks["usd"] += s_["usd"]
                machines.add(m)
            wk = ("to " + dt.datetime.fromtimestamp(reset).strftime("%a %d %b")) if reset else "?"
            exact = usd_between(t0, t1)
            if exact is not None and exact > 0:
                toks["usd"] = exact         # every machine's logs, re-sent hourly: survives lost reports
            weeks["L" + str(reset)] = {"week": wk, "pct": (hi or 0) - (lo or 0), "total": toks["total"],
                                       "output": toks["output"], "usd": toks["usd"], "machines": ", ".join(sorted(machines)) or "none yet",
                                       "start": t0, "end": t1, "source": "ledger", "resets_at": reset}
        out = []
        for w in weeks.values():
            if w["pct"] >= 1:
                w["tokens_per_pct"] = round(w["total"] / w["pct"]) if w["total"] else None
                w["output_per_pct"] = round(w["output"] / w["pct"]) if w["output"] else None
                w["weekly_budget_total"] = w["tokens_per_pct"] * 100 if w["tokens_per_pct"] else None
                w["weekly_budget_output"] = w["output_per_pct"] * 100 if w["output_per_pct"] else None
                # API-equivalent value: comparable across model mixes (the main measure)
                w["usd"] = round(w.get("usd") or 0, 2)
                w["usd_per_pct"] = round(w["usd"] / w["pct"], 2) if w["usd"] else None
                w["weekly_budget_usd"] = round(w["usd_per_pct"] * 100) if w["usd_per_pct"] else None
            out.append(w)
        return sorted(out, key=lambda w: w["start"])

    def usage_log(self, account: str, since: float) -> dict:
        tr = [list(r) for r in self.db.execute(
            "SELECT ts, session, weekly, note FROM tracker WHERE ts >= ? ORDER BY ts", (since,))]
        rd = [list(r) for r in self.db.execute(
            "SELECT ts, five_pct, week_pct, source, agents FROM readings WHERE account=? AND ts >= ? ORDER BY ts",
            (account, since))]
        tk = {}
        for m, t1, data in self.db.execute("SELECT machine, ts_to, data FROM tokens WHERE ts_to >= ?", (since,)):
            hour = int(t1 // 3600 * 3600)
            s_ = self._sum(json.loads(data or "{}"))
            k = (m, hour)
            b = tk.setdefault(k, {"machine": m, "hour": hour, "total": 0, "output": 0, "messages": 0, "usd": 0.0})
            for f in ("total", "output", "messages", "usd"):
                b[f] += s_[f]
            b["usd"] = round(b["usd"], 4)
        return {"tracker": tr, "readings": rd, "tokens_hourly": sorted(tk.values(), key=lambda b: b["hour"])}

    def add_node(self, snap: dict, now: float) -> None:
        with self.lock, self.db:
            self.db.execute("INSERT INTO node_samples VALUES(?,?,?)",
                            (snap["name"], now, json.dumps(snap)))
            if int(now) % 300 < 15:  # prune now and then
                self.db.execute("DELETE FROM node_samples WHERE ts < ?", (now - NODE_KEEP,))

    def nodes(self, now: float) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT name, MAX(ts), data FROM node_samples GROUP BY name ORDER BY name").fetchall()
        out = []
        for name, ts, data in rows:
            d = json.loads(data)
            d.update(received_at=ts, age_s=round(now - ts), online=now - ts < NODE_STALE)
            out.append(d)
        return out

    def node_history(self, since: float, points: int = 360) -> dict:
        with self.lock:
            rows = self.db.execute("SELECT name, ts, data FROM node_samples WHERE ts >= ? ORDER BY ts",
                                   (since,)).fetchall()
        by: dict[str, list] = {}
        for name, ts, data in rows:
            d = json.loads(data)
            mem = 100 * (1 - d["mem_avail"] / d["mem_total"]) if d.get("mem_total") else None
            gpu = d["gpus"][0]["util_pct"] if d.get("gpus") else None
            by.setdefault(name, []).append([round(ts), d.get("cpu_pct"), round(mem, 1) if mem is not None else None, gpu])
        for name, rows in by.items():  # thin to about `points` rows per machine
            step = max(1, len(rows) // points)
            by[name] = rows[::step]
        return {"columns": ["ts", "cpu_pct", "mem_pct", "gpu_pct"], "nodes": by}
    return add_node, nodes, node_history, add_tokens, import_tracker, _sum, plan, usage_log


(Store.add_node, Store.nodes, Store.node_history, Store.add_tokens, Store.import_tracker,
 Store._sum, Store.plan, Store.usage_log) = _node_methods()


class Network:
    """`tailscale status` with traffic rates worked out between calls."""
    def __init__(self):
        self.lock = threading.Lock()
        self.prev: dict[str, tuple[float, int, int]] = {}
        self.cache: tuple[float, dict] | None = None

    def status(self, now: float) -> dict:
        with self.lock:
            if self.cache and now - self.cache[0] < 10:
                return self.cache[1]
            try:
                raw = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                                                text=True, timeout=10).stdout)
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                return {"error": f"tailscale status failed: {e}", "peers": []}
            peers = []
            for p in raw.get("Peer", {}).values():
                key, rx, tx = p.get("PublicKey", p.get("HostName")), p.get("RxBytes", 0), p.get("TxBytes", 0)
                rate_rx = rate_tx = None
                if key in self.prev:
                    t0, rx0, tx0 = self.prev[key]
                    if now > t0 and rx >= rx0 and tx >= tx0:
                        rate_rx, rate_tx = (rx - rx0) / (now - t0), (tx - tx0) / (now - t0)
                self.prev[key] = (now, rx, tx)
                ip = (p.get("TailscaleIPs") or [""])[0]
                peers.append({
                    "name": p.get("HostName"), "dns": (p.get("DNSName") or "").split(".")[0], "os": p.get("OS"),
                    "ip": ip, "online": bool(p.get("Online")),
                    "path": "direct" if p.get("CurAddr") else ("relay " + p["Relay"] if p.get("Relay") else "none"),
                    "rx_bytes": rx, "tx_bytes": tx, "rx_rate": rate_rx, "tx_rate": rate_tx,
                    "last_seen": p.get("LastSeen")})
            peers.sort(key=lambda x: (not x["online"], x["name"] or ""))
            s = raw.get("Self", {})
            out = {"self": {"name": s.get("HostName"), "ip": (s.get("TailscaleIPs") or [""])[0]},
                   "peers": peers, "read_at": now}
            self.cache = (now, out)
            return out


def nomad_jobs() -> dict:
    """Jobs and their allocations from the local Nomad agent, if there is one."""
    addr = os.environ.get("NOMAD_ADDR", "http://127.0.0.1:4646")
    tok_file = os.path.expanduser("~/.config/lb/nomad.token")
    headers = {"X-Nomad-Token": open(tok_file).read().strip()} if os.path.exists(tok_file) else {}
    def get(path):
        req = urllib.request.Request(addr + path, headers=headers)
        return json.loads(urllib.request.urlopen(req, timeout=3).read())
    try:
        allocs = get("/v1/allocations")
        nodes = {n["ID"]: n["Name"] for n in get("/v1/nodes")}
    except Exception as e:
        return {"available": False, "why": f"Nomad not reachable at {addr} ({type(e).__name__})"}
    out = [{"job": a["JobID"], "task_group": a["TaskGroup"], "node": nodes.get(a["NodeID"], a["NodeID"][:8]),
            "status": a["ClientStatus"], "created": a["CreateTime"] / 1e9, "modified": a["ModifyTime"] / 1e9}
           for a in allocs if a["ClientStatus"] in ("pending", "running") or
           time.time() - a["ModifyTime"] / 1e9 < 3600]
    out.sort(key=lambda a: -a["modified"])
    return {"available": True, "allocations": out, "nodes": sorted(nodes.values())}


def recent_rate(hist: list[tuple], now: float, window: float = 1800) -> float | None:
    """%/hour over the last `window` s, within the current 5-hour window only."""
    if not hist:
        return None
    cur_reset = hist[-1][2]
    pts = [(ts, pct) for ts, pct, reset, *_ in hist if reset == cur_reset and ts >= now - window]
    if len(pts) < 2 or pts[-1][0] - pts[0][0] < 300:
        return None
    (t0, p0), (t1, p1) = pts[0], pts[-1]
    return round((p1 - p0) / ((t1 - t0) / 3600), 1)


def fit_rate_model(hist: list[tuple], min_span: float = 300) -> tuple[float, float] | None:
    """Fit %/h = base + per_agent * agents from consecutive readings.

    base is the fixed cost of parent and interactive sessions (an orchestrator
    re-reading a huge context every turn); per_agent is what each agent adds.
    Uses intervals of >= min_span s inside the current 5-hour window. If the
    agent count hardly varied, per_agent falls back to PRIOR_PER_AGENT.
    """
    if not hist:
        return None
    cur = hist[-1][2]
    pts = [(h[0], h[1], h[5] or 0) for h in hist if h[2] == cur and h[1] is not None]
    xs, ys = [], []
    i = 0
    while i < len(pts) - 1:
        j = i + 1
        while j < len(pts) and pts[j][0] - pts[i][0] < min_span:
            j += 1
        if j >= len(pts):
            break
        (t0, p0, a0), (t1, p1, a1) = pts[i], pts[j]
        xs.append((a0 + a1) / 2)
        ys.append((p1 - p0) / ((t1 - t0) / 3600))
        i = j
    if not xs:
        return None
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    var = sum((x - mx) ** 2 for x in xs)
    per = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var if var >= 0.5 * n and n >= 3 else PRIOR_PER_AGENT
    per = max(per, 1.0)  # an agent never makes usage go down
    base = max(my - per * mx, 0.0)
    return round(base, 1), round(per, 1)


def advice(five_pct: float | None, five_reset: int | None, rate: float | None,
           slots_held: int, now: float, model: tuple[float, float] | None = None) -> dict:
    """Same rules as the ~/usage-coord protocol, computed once, centrally."""
    if five_pct is None:
        return {"new_agents_ok": False, "stop_now": False, "target_slots": 0, "why": "no reading yet"}
    hours = max((five_reset - now) / 3600, 0.01) if five_reset else None
    needed = round((100 - five_pct) / hours, 1) if hours else None
    if five_pct >= STOP_AT:
        return {"new_agents_ok": False, "stop_now": True, "target_slots": 0,
                "needed_pct_per_h": needed, "recent_pct_per_h": rate, "why": f"at {five_pct}% (stop at {STOP_AT}%)"}
    if five_pct >= NO_NEW_AT:
        return {"new_agents_ok": False, "stop_now": False, "target_slots": slots_held,
                "needed_pct_per_h": needed, "recent_pct_per_h": rate, "why": f"at {five_pct}% (no new at {NO_NEW_AT}%)"}
    if model and needed is not None:
        base, per = model
        target = int(min(MAX_SLOTS, max(0, (needed - base) / per)))
        why = (f"need {needed}%/h; base {base}%/h (parent/interactive sessions) "
               f"+ {per}%/h per agent")
    elif rate and rate > 0 and slots_held > 0 and needed is not None:
        per_slot = rate / slots_held
        target = int(min(MAX_SLOTS, max(1, needed / per_slot)))
        why = f"need {needed}%/h, running {rate}%/h with {slots_held} slots"
    else:
        target = min(MAX_SLOTS, max(slots_held, 2))
        why = "not enough history to calibrate yet"
    out = {"new_agents_ok": slots_held < target, "stop_now": False, "target_slots": target,
           "agents_now": slots_held, "needed_pct_per_h": needed, "recent_pct_per_h": rate, "why": why}
    if model:
        out["model"] = {"base_pct_per_h": model[0], "per_agent_pct_per_h": model[1]}
    return out


# ---------------------------------------------------------------- service
class Ledger:
    def __init__(self, store: Store, accounts: list[dict], token: str):
        self.store, self.accounts, self.token = store, accounts, token
        self.network = Network()

    def usage(self, now: float) -> dict:
        slots = self.store.live_slots(now)
        out = {"now": now, "accounts": {}, "slots_held": len(slots), "claims": self.store.claims(now)}
        for a in self.accounts:
            row = self.store.latest(a["name"])
            if not row:
                out["accounts"][a["name"]] = None
                continue
            ts, fp, fr, wp, wr, src = row
            rate = recent_rate(self.store.history(a["name"], now - 1800), now)
            model = fit_rate_model(self.store.history(a["name"], now - 5 * 3600))
            held = self.store.agents(now) if len(self.accounts) == 1 else \
                sum(1 for s in slots if s["account"] == a["name"])
            out["accounts"][a["name"]] = {
                "five_hour": {"pct": fp, "resets_at": fr},
                "seven_day": {"pct": wp, "resets_at": wr},
                "read_at": ts, "age_s": round(now - ts), "source": src,
                "advice": advice(fp, fr, rate, held, now, model)}
        return out

    def pick_account(self, now: float) -> str | None:
        """The account with the most headroom that is still taking new agents."""
        best, best_pct = None, None
        for a in self.accounts:
            row = self.store.latest(a["name"])
            if not row or row[1] is None or row[1] >= NO_NEW_AT:
                continue
            if best_pct is None or row[1] < best_pct:
                best, best_pct = a["name"], row[1]
        return best

    def acquire(self, holder: str, project: str, now: float) -> dict:
        acct = self.pick_account(now)
        if not acct:
            return {"granted": False, "why": "no account below the no-new-agents line"}
        u = self.usage(now)["accounts"][acct]["advice"]
        held = u["agents_now"]
        if held >= u["target_slots"]:
            return {"granted": False, "why": f"pool full: {held}/{u['target_slots']} ({u['why']})"}
        s = {"slot_id": secrets.token_hex(6), "holder": holder, "project": project,
             "account": acct, "acquired": now, "expires": now + LEASE}
        self.store.put_slot(s)
        return {"granted": True, **s, "lease_s": LEASE}


def make_handler(ledger: Ledger):
    class H(BaseHTTPRequestHandler):
        def _send(self, code: int, body: dict) -> None:
            data = json.dumps(body, indent=1).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _html(self) -> None:
            data = open(DASHBOARD, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):  # quiet
            pass

        def do_GET(self):
            u = urlparse(self.path)
            now = time.time()
            if u.path in ("/", "/index.html"):
                return self._html()
            if u.path.startswith("/msg/"):
                from lb import usagedb
                q = parse_qs(u.query)
                try:
                    if u.path == "/msg/breakdown":
                        by = (q.get("by", ["day"])[0]).split(",")
                        since = float(q.get("since", [now - 30 * 86400])[0])
                        until = float(q.get("until", [now + 60])[0])
                        with ledger.store.lock:
                            return self._send(200, usagedb.breakdown(ledger.store.db, by, since, until))
                    if u.path == "/msg/sql":
                        return self._send(200, usagedb.readonly_query(ledger.store.path, q.get("q", [""])[0]))
                    if u.path == "/msg/prices":
                        cur = ledger.store.db.execute("SELECT * FROM prices ORDER BY model, effective_from")
                        return self._send(200, {"columns": [d[0] for d in cur.description],
                                                "rows": [list(r) for r in cur.fetchall()]})
                except (ValueError, sqlite3.Error) as e:
                    return self._send(400, {"error": str(e)})
                return self._send(404, {"error": "try /msg/breakdown, /msg/sql, /msg/prices"})
            if u.path in ("/burn/plan", "/burn/tasks"):
                from lb import burn
                with ledger.store.lock:
                    if u.path == "/burn/plan":
                        return self._send(200, burn.plan(ledger.store, now=now))
                    return self._send(200, burn.tasks(ledger.store, parse_qs(u.query).get("state", [None])[0]))
            if u.path == "/nodes":
                return self._send(200, {"nodes": ledger.store.nodes(now)})
            if u.path == "/nodes/history":
                hours = float(parse_qs(u.query).get("hours", ["6"])[0])
                return self._send(200, ledger.store.node_history(now - hours * 3600))
            if u.path == "/network":
                return self._send(200, ledger.network.status(now))
            if u.path == "/jobs":
                return self._send(200, nomad_jobs())
            if u.path == "/usage":
                return self._send(200, ledger.usage(now))
            if u.path == "/claims":
                return self._send(200, {"claims": ledger.store.claims(now)})
            if u.path == "/slots":
                return self._send(200, {"slots": ledger.store.live_slots(now)})
            if u.path == "/plan":
                return self._send(200, {a["name"]: ledger.store.plan(a["name"]) for a in ledger.accounts})
            if u.path == "/usage-log":
                days = float(parse_qs(u.query).get("days", ["120"])[0])
                return self._send(200, {a["name"]: ledger.store.usage_log(a["name"], now - days * 86400)
                                        for a in ledger.accounts})
            if u.path == "/history":
                hours = float(parse_qs(u.query).get("hours", ["6"])[0])
                return self._send(200, {a["name"]: ledger.store.history(a["name"], now - hours * 3600)
                                        for a in ledger.accounts})
            return self._send(404, {"error": "unknown path"})

        def do_POST(self):
            if self.headers.get("X-LB-Token") != ledger.token:
                return self._send(403, {"error": "bad or missing X-LB-Token"})
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"error": "body is not JSON"})
            now = time.time()
            p = urlparse(self.path).path
            if p == "/slots/acquire":
                return self._send(200, ledger.acquire(body.get("holder", "?"), body.get("project", "?"), now))
            if p == "/slots/renew":
                return self._send(200, {"ok": ledger.store.renew(body.get("slot_id", ""), now + LEASE)})
            if p == "/slots/release":
                return self._send(200, {"ok": ledger.store.release(body.get("slot_id", ""))})
            if p == "/claims":
                try:
                    agents = int(body["agents"])
                except (KeyError, TypeError, ValueError):
                    return self._send(400, {"error": "need holder and integer agents"})
                ledger.store.set_claim(body.get("holder", "?"), agents, body.get("project", ""), now)
                return self._send(200, {"ok": True, "agents_total": ledger.store.agents(now)})
            if p == "/nodes/report":
                if not isinstance(body.get("name"), str) or not body["name"]:
                    return self._send(400, {"error": "need name"})
                ledger.store.add_node(body, now)
                return self._send(200, {"ok": True})
            if p == "/tokens":
                if not isinstance(body.get("machine"), str) or "from" not in body:
                    return self._send(400, {"error": "need machine, from, to, by_model"})
                ledger.store.add_tokens(body["machine"][:40], body)
                return self._send(200, {"ok": True})
            if p == "/burn/tasks":
                from lb import burn
                try:
                    with ledger.store.lock:
                        return self._send(200, burn.task_post(ledger.store, body))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if p == "/messages":
                from lb import usagedb
                if not isinstance(body.get("machine"), str) or not isinstance(body.get("rows"), list):
                    return self._send(400, {"error": "need machine, rows"})
                with ledger.store.lock:
                    return self._send(200, {"stored": usagedb.insert(ledger.store.db, body["machine"], body["rows"])})
            if p == "/prices":
                # add a dated price row: {"model", "effective_from" (epoch), "input", "cw5", "cw1h",
                # "cache_read", "output", optional long_threshold/long_factor/fast_factor/source}
                f = ["model", "effective_from", "input", "cw5", "cw1h", "cache_read", "output",
                     "long_threshold", "long_factor", "fast_factor", "source"]
                if not all(k in body for k in f[:7]):
                    return self._send(400, {"error": "need " + ", ".join(f[:7])})
                with ledger.store.lock:
                    ledger.store.db.execute("INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                            [body.get(k) for k in f])
                    ledger.store.db.commit()
                return self._send(200, {"ok": True})
            if p == "/usd-minutes":
                n = 0
                with ledger.store.lock:
                    for m, rows_ in (body.get("machines") or {}).items():
                        for minute, usd in rows_.items():
                            ledger.store.db.execute("INSERT OR REPLACE INTO usd_minutes VALUES (?,?,?)",
                                                    (str(m)[:40], int(minute), float(usd)))
                            n += 1
                    ledger.store.db.commit()
                return self._send(200, {"stored": n})
            if p == "/import-tracker":
                return self._send(200, {"imported": ledger.store.import_tracker(body.get("lines") or [])})
            if p == "/report":
                r = parse_event(body.get("event", {}))
                if not r or body.get("account") not in {a["name"] for a in ledger.accounts}:
                    return self._send(400, {"error": "need a known account and a rate_limit_event"})
                ledger.store.add_reading(body["account"], r, now, "report")
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "unknown path"})
    return H


def poller(ledger: Ledger, every: int) -> None:
    while True:
        for a in ledger.accounts:
            row = ledger.store.latest(a["name"])
            if row and time.time() - row[0] < every * 0.9:
                continue  # a fresh report already arrived; skip the probe
            try:
                r = probe(a["config_dir"])
                if r:
                    ledger.store.add_reading(a["name"], r, time.time(), "probe")
            except Exception as e:
                print(f"probe {a['name']} failed: {e}", flush=True)
        time.sleep(every)


def send_messages(url: str, token: str, machine: str, since: float) -> int:
    """Send this machine's Claude message metadata (no text) since `since`, in chunks."""
    import urllib.request
    from lb import usagedb
    rows = usagedb.scan_messages(since)
    for i in range(0, len(rows), 5000):
        req = urllib.request.Request(f"{url.rstrip('/')}/messages", method="POST",
                                     data=json.dumps({"machine": machine, "rows": rows[i:i + 5000]}).encode(),
                                     headers={"Content-Type": "application/json", "X-LB-Token": token})
        urllib.request.urlopen(req, timeout=120).read()
    return len(rows)


def probe_event(env: dict, claude: str = "claude") -> dict | None:
    """One tiny Haiku reply; its rate_limit_event carries the plan's 5-hour and weekly use."""
    os.makedirs(PROBE_DIR, exist_ok=True)
    p = subprocess.run([claude, "-p", "Reply with one word: ok", "--model", "haiku",
                        "--output-format", "stream-json", "--verbose"],
                       cwd=PROBE_DIR, env=dict(env, LB_NO_AGENTHOOK="1"), capture_output=True, text=True, timeout=120)
    ev = None
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "rate_limit_event":
            ev = d
    return ev


def send_reading(url: str, token: str, account: str, ev: dict, tries: int = 3) -> None:
    """POST a reading to the hub; patient, for slow links (60 s a try)."""
    import urllib.request
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(f"{url.rstrip('/')}/report", method="POST",
                                         data=json.dumps({"account": account, "event": ev}).encode(),
                                         headers={"Content-Type": "application/json", "X-LB-Token": token})
            urllib.request.urlopen(req, timeout=60).read()
            return
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    raise last


def reporter(url: str, every: int, token: str) -> None:
    """Probe here (this machine has a Claude login) and send readings to the hub."""
    import urllib.request
    url = url.rstrip("/")
    machine = machine_name()
    last_minutes = 0.0
    while True:
        try:
            from lb import tokens as _tok
            t = _tok.scan()
            if not t.get("first"):
                req = urllib.request.Request(f"{url}/tokens", method="POST",
                                             data=json.dumps(dict(t, machine=machine)).encode(),
                                             headers={"Content-Type": "application/json", "X-LB-Token": token})
                urllib.request.urlopen(req, timeout=60).read()
        except Exception as e:
            print(f"tokens report failed: {e}", flush=True)
        if time.time() - last_minutes > 600:      # message metadata, last 26 h (re-sent: self-healing)
            try:
                send_messages(url, token, machine, time.time() - 26 * 3600)
                last_minutes = time.time()
            except Exception as e:
                print(f"messages report failed: {e}", flush=True)
        for a in load_accounts():
            try:
                with urllib.request.urlopen(f"{url}/usage", timeout=30) as r:
                    acc = (json.loads(r.read()).get("accounts") or {}).get(a["name"]) or {}
                if acc.get("age_s") is not None and acc["age_s"] < every * 0.9:
                    continue        # another reporter just sent one
            except Exception:
                pass
            try:
                ev = probe_event(dict(os.environ, CLAUDE_CONFIG_DIR=os.path.expanduser(a["config_dir"])))
                if ev:
                    send_reading(url, token, a["name"], ev)
            except Exception as e:
                print(f"report {a['name']} failed: {e}", flush=True)
        time.sleep(every)


def load_token() -> str:
    if not os.path.exists(TOKEN_FILE):
        os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
        with open(os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(24))
    return open(TOKEN_FILE).read().strip()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="lb-ledger")
    ap.add_argument("--bind", default=None, help="address (default: this machine's Tailscale IP)")
    ap.add_argument("--port", type=int, default=7480)
    ap.add_argument("--poll", type=int, default=60, help="seconds between probes; 0 = never probe here")
    ap.add_argument("--report-to", metavar="URL", help="don't serve: probe here and POST readings to this hub")
    ap.add_argument("--backfill-messages", action="store_true",
                    help="with --report-to: send ALL of this machine's message metadata once, then exit")
    args = ap.parse_args(argv)
    if args.report_to and args.backfill_messages:
        n = send_messages(args.report_to, load_token(), machine_name(), 0)
        print(f"sent {n} messages")
        return
    if args.report_to:
        print(f"lb-ledger reporter -> {args.report_to} (every {args.poll}s)", flush=True)
        reporter(args.report_to, max(args.poll, 30), load_token())
        return 0
    bind = args.bind or subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                                       text=True).stdout.split()[0]
    ledger = Ledger(Store(), load_accounts(), load_token())
    if args.poll > 0:
        threading.Thread(target=poller, args=(ledger, args.poll), daemon=True).start()
    print(f"lb-ledger on http://{bind}:{args.port}  (poll every {args.poll}s)", flush=True)
    ThreadingHTTPServer((bind, args.port), make_handler(ledger)).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
