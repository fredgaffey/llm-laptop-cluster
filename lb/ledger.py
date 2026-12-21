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

Reads are open to the tailnet. Writes need the header X-LB-Token (the token
is in ~/.config/lb/ledger.token on each machine).

    python3 -m lb.ledger [--bind 100.x.y.z] [--port 7480] [--poll 60]
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import subprocess
import threading
import time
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
    env = dict(os.environ, CLAUDE_CONFIG_DIR=os.path.expanduser(config_dir))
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
        self.lock = threading.Lock()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS readings(
                account TEXT, ts REAL, five_pct REAL, five_reset INTEGER,
                week_pct REAL, week_reset INTEGER, source TEXT);
            CREATE INDEX IF NOT EXISTS readings_acct_ts ON readings(account, ts);
            CREATE TABLE IF NOT EXISTS slots(
                id TEXT PRIMARY KEY, holder TEXT, project TEXT, account TEXT,
                acquired REAL, expires REAL);
        """)

    def add_reading(self, account: str, r: dict, ts: float, source: str) -> None:
        f, w = r.get("five_hour", {}), r.get("seven_day", {})
        with self.lock:
            self.db.execute("INSERT INTO readings VALUES (?,?,?,?,?,?,?)",
                            (account, ts, f.get("pct"), f.get("resets_at"),
                             w.get("pct"), w.get("resets_at"), source))
            self.db.commit()

    def history(self, account: str, since: float) -> list[tuple]:
        with self.lock:
            return self.db.execute(
                "SELECT ts, five_pct, five_reset, week_pct, week_reset FROM readings "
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


def advice(five_pct: float | None, five_reset: int | None, rate: float | None,
           slots_held: int, now: float) -> dict:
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
    if rate and rate > 0 and slots_held > 0 and needed is not None:
        per_slot = rate / slots_held
        target = int(min(MAX_SLOTS, max(1, needed / per_slot)))
        why = f"need {needed}%/h, running {rate}%/h with {slots_held} slots"
    else:
        target = min(MAX_SLOTS, max(slots_held, 2))
        why = "not enough history to calibrate yet"
    return {"new_agents_ok": slots_held < target, "stop_now": False, "target_slots": target,
            "needed_pct_per_h": needed, "recent_pct_per_h": rate, "why": why}


# ---------------------------------------------------------------- service
class Ledger:
    def __init__(self, store: Store, accounts: list[dict], token: str):
        self.store, self.accounts, self.token = store, accounts, token

    def usage(self, now: float) -> dict:
        slots = self.store.live_slots(now)
        out = {"now": now, "accounts": {}, "slots_held": len(slots)}
        for a in self.accounts:
            row = self.store.latest(a["name"])
            if not row:
                out["accounts"][a["name"]] = None
                continue
            ts, fp, fr, wp, wr, src = row
            rate = recent_rate(self.store.history(a["name"], now - 1800), now)
            held = sum(1 for s in slots if s["account"] == a["name"])
            out["accounts"][a["name"]] = {
                "five_hour": {"pct": fp, "resets_at": fr},
                "seven_day": {"pct": wp, "resets_at": wr},
                "read_at": ts, "age_s": round(now - ts), "source": src,
                "advice": advice(fp, fr, rate, held, now)}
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
        slots = self.store.live_slots(now)
        acct = self.pick_account(now)
        if not acct:
            return {"granted": False, "why": "no account below the no-new-agents line"}
        u = self.usage(now)["accounts"][acct]["advice"]
        held = sum(1 for s in slots if s["account"] == acct)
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

        def log_message(self, *a):  # quiet
            pass

        def do_GET(self):
            u = urlparse(self.path)
            now = time.time()
            if u.path == "/usage":
                return self._send(200, ledger.usage(now))
            if u.path == "/slots":
                return self._send(200, {"slots": ledger.store.live_slots(now)})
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
    ap.add_argument("--poll", type=int, default=60)
    args = ap.parse_args(argv)
    bind = args.bind or subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                                       text=True).stdout.split()[0]
    ledger = Ledger(Store(), load_accounts(), load_token())
    threading.Thread(target=poller, args=(ledger, args.poll), daemon=True).start()
    print(f"lb-ledger on http://{bind}:{args.port}  (poll every {args.poll}s)", flush=True)
    ThreadingHTTPServer((bind, args.port), make_handler(ledger)).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
