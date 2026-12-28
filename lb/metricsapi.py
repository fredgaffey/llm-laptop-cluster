"""lb-metrics over HTTP, on wombat's Tailscale address only (:7493). Reading is open to the
tailnet; only the laptops themselves can add readings, each only its own.

    GET  /                     a page with the reports, a chart and an SQL box
    GET  /docs                 tables, columns, units, examples, the time-saved formula (text)
    GET  /q                    the ready-made reports; /q/NAME?days=30[&format=csv] runs one
    GET  /sql?q=SELECT...      or POST /sql with the query as the body; [?format=csv]
    POST /ingest/NODE          lb-collect
    POST /backup-ok            the backup machine, after checking its copy
"""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse

from lb import macsave, metricsql
from lb.collect import FIELDS
from lb.metricsdb import DATASETS, MAX_BATCH, Store, log

SYNC_S, MAINTAIN_S = 300, 3600
# Speed tests: each pair of laptops each way, and each disk, about once a week; one laptop a
# day to the internet. At 4 MB each that is under 200 MB a week inside, 30 MB outside.
TEST_GAP_S = 1800               # the laptops share one Wi-Fi channel: one test at a time, seldom
PAIR_S, DISK_S, INTERNET_S = 7 * 86400, 7 * 86400, 86400
INTERNET_MONTH = 200e6

EXAMPLES = """
-- average temperature and power per hour yesterday, one laptop
SELECT date_trunc('hour', time) AS hour, avg(temp_c), sum(pkg_j) / 3600 AS wh FROM readings
WHERE node = 'dingo' AND ts > epoch(now()) - 86400 GROUP BY 1 ORDER BY 1;

-- jobs and the hottest their laptop got while they ran
SELECT j.id, j.kind, j.node, max(r.temp_c) AS hottest FROM jobs j
JOIN readings r ON r.node = j.node AND r.ts BETWEEN j.started AND j.finished
WHERE j.finished > epoch(now()) - 7200 GROUP BY ALL ORDER BY hottest DESC LIMIT 20;

-- who held which laptop, and for how long
SELECT node, owner, reason, to_timestamp(created) AS since, (coalesce(released, epoch(now())) - created) / 3600 AS hours FROM leases;

-- kinds of job that found their cached files less often than they looked
SELECT kind, node, sum(cache_hits) AS hits, sum(cache_misses) AS misses FROM jobs WHERE cache_misses > 0 GROUP BY ALL;
"""


def docs() -> str:
    from lb.metricsdb import SCHEMA
    out = [__doc__, "Every table has times in epoch seconds; readings, load and heat also have `time` (local).",
           "Limits: one SELECT, 20 s, 10,000 rows (200,000 as CSV), 300 MB. Nothing can be written.\n", "readings: one row per laptop per 15 s"]
    out += [f"  {k:<18} {u:<9} {what}" for k, (u, what) in FIELDS.items()]
    out += ["  (columns filled once a minute: SSD temperature, latency, Wi-Fi, battery capacity, free space; ssd_*: every 30 min)\n",
            f"load: one row per machine per minute since 21 Dec 2026, the Mac too: {', '.join(DATASETS['load'])}",
            "heat: speed cap per laptop per minute: cap_pct, speed (estimated share of full speed)\n"]
    for line in SCHEMA.split("CREATE TABLE IF NOT EXISTS ")[4:]:
        name, _, cols = line.partition("(")
        if name not in ("retired", "marks", "senders"):
            out.append(f"{name}: " + " ".join(cols.replace("DOUBLE", "").replace("TEXT", "").replace("INTEGER", "").split()).rsplit(")", 1)[0])
    out += ["", "Examples", EXAMPLES, "Time saved", macsave.__doc__, "Reports (/q/NAME?days=30)"]
    out += [f"  {k:<16} {t}. {n}" for k, (t, n, _) in metricsql.REPORTS.items()]
    return "\n".join(out) + "\n"


def next_test(store: Store, node: str, homes: list[str], now: float) -> dict | None:
    """A speed test for this laptop to run now, or None."""
    if node not in homes:
        return None
    c = store.db()
    asked = c.execute("SELECT v FROM marks WHERE k='test'").fetchone()
    if asked and now - asked[0] < TEST_GAP_S:
        return None
    quiet = {r[0] for r in c.execute(
        "SELECT node FROM readings WHERE ts > ? GROUP BY node HAVING AVG(cpu_pct) < 10 AND AVG(COALESCE(net_rx_mb, 0) + COALESCE(net_tx_mb, 0)) < 2 "
        "AND COUNT(*) >= 10", (now - 700,))}
    busy = {r[0] for r in c.execute("SELECT node FROM jobs WHERE state IN ('running', 'dispatched') AND COALESCE(filler, 0) = 0")}
    if node not in quiet - busy:
        return None
    last = {(r[0], r[1], r[2]): r[3] for r in c.execute("SELECT kind, node, peer, MAX(ts) FROM speed_tests GROUP BY 1, 2, 3")}
    tests = [(last.get(("disk_write", node, ""), 0) + DISK_S, {"kind": "disk"})]
    tests += [(last.get(("net", node, p), 0) + PAIR_S, {"kind": "net", "peer": p}) for p in homes if p != node and p in quiet - busy]
    month = c.execute("SELECT COALESCE(SUM(bytes), 0) FROM speed_tests WHERE kind='internet' AND ts > ?", (now - 30 * 86400,)).fetchone()[0]
    if month < INTERNET_MONTH:
        # one a day, by turns: nobody within a day, and this laptop is the one that waited longest
        ages = {n: last.get(("internet", n, ""), 0) for n in homes}
        if ages[node] == min(ages.values()):
            tests.append((max(ages.values()) + INTERNET_S, {"kind": "internet"}))
    due = [t for t in tests if t[0] <= now]
    if not due:
        return None
    store.mark("test", now)
    return min(due, key=lambda t: t[0])[1]


class Api(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, store: Store, senders: dict[str, str], homes: list[str] = ()):
        super().__init__(addr, Handler)
        self.store, self.senders, self.homes = store, senders, list(homes)
        self.slots = threading.BoundedSemaphore(2)      # queries at once; more wait their turn


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 60

    def log_message(self, *a):
        pass

    def send(self, code: int, body, kind: str = "application/json") -> None:
        raw = body.encode() if isinstance(body, str) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def body(self, most: int) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 <= n <= most:
            raise ValueError("too big")
        return self.rfile.read(n)

    def ask(self, run, as_csv: bool) -> None:
        if not self.server.slots.acquire(timeout=30):
            return self.send(503, {"error": "busy with other queries, try again"})
        try:
            res = run()
        except (ValueError, TimeoutError, MemoryError) as e:
            return self.send(400, {"error": str(e)})
        finally:
            self.server.slots.release()
        self.send(200, metricsql.as_csv(res), "text/csv") if as_csv else self.send(200, res)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        parts, d, csv = [p for p in url.path.split("/") if p], self.server.store.dir, q.get("format") == "csv"
        if not parts:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "metrics.html")) as f:
                return self.send(200, f.read(), "text/html")
        if parts == ["health"]:
            return self.send(200, {"ok": True})
        if parts == ["docs"]:
            return self.send(200, docs(), "text/plain")
        if parts == ["q"]:
            return self.send(200, {k: {"title": t, "note": n} for k, (t, n, _) in metricsql.REPORTS.items()})
        if parts[0] == "q" and len(parts) == 2 and parts[1] in metricsql.REPORTS:
            try:
                days = min(max(float(q.get("days") or 30), 0.01), 36500)
            except ValueError:
                return self.send(400, {"error": "days is a number"})
            return self.ask(lambda: metricsql.report(d, parts[1], days), csv)
        if parts == ["sql"] and q.get("q"):
            return self.ask(lambda: metricsql.query(d, q["q"], rows=metricsql.CSV_ROWS if csv else metricsql.MAX_ROWS), csv)
        self.send(404, {"error": "try /, /docs, /q, /q/NAME, /sql?q=SELECT..."})

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        parts, store, ip = [p for p in url.path.split("/") if p], self.server.store, self.client_address[0]
        try:
            if parts == ["sql"]:
                sql, csv = self.body(20_000).decode(), "format=csv" in url.query
                return self.ask(lambda: metricsql.query(store.dir, sql, rows=metricsql.CSV_ROWS if csv else metricsql.MAX_ROWS), csv)
            who = next((n for n, a in self.server.senders.items() if a == ip), None)
            if len(parts) == 2 and parts[0] == "ingest":
                if who != parts[1]:
                    return self.send(403, {"error": "a laptop sends its own readings only"})
                res = store.ingest(who, self.body(MAX_BATCH))
                return self.send(200, {**res, "test": next_test(store, who, self.server.homes, time.time())})
            if parts == ["backup-ok"]:
                if who is None:
                    return self.send(403, {"error": "not one of the cluster's machines"})
                b = json.loads(self.body(4000))
                store.db().execute("INSERT OR REPLACE INTO backups VALUES (?,?,?,?,?)",
                                   (who, time.time(), str(b["snapshot"])[:40], int(b["files"]), float(b["bytes"])))
                store.status()
                return self.send(200, {"ok": True})
        except (ValueError, KeyError, TypeError) as e:
            return self.send(400, {"error": str(e)})
        except OSError as e:
            return self.send(503, {"error": str(e)})
        self.send(404, {"error": "no such address"})


def pairs(text: str) -> dict[str, str]:
    return dict(x.split("=", 1) for x in text.split(",") if "=" in x)


def serve(a) -> int:
    store = Store(a.dir)
    api = Api((a.host, a.port), store, pairs(os.environ.get("LB_PEERS", "")), os.environ.get("LB_TEST_NODES", "").split(","))
    threading.Thread(target=api.serve_forever, daemon=True).start()
    log(f"lb-metrics on {a.host}:{a.port}, {a.dir}")
    last = 0.0
    while True:
        t = time.time()
        try:
            store.sync(a.sched_db)
        except Exception as e:          # the scheduler restarting: next round
            log("sync:", repr(e))
        if t - last >= MAINTAIN_S:
            last = t
            try:
                r = subprocess.run(["nice", "-n", "19", sys.executable, "-m", "lb.metricsdb", "maintain", "--dir", a.dir, "--bench", a.bench],
                                   capture_output=True, text=True, timeout=3000)
                log("maintain:", r.stdout.strip()[:500], r.stderr.strip()[-500:])
            except (OSError, subprocess.SubprocessError) as e:
                log("maintain:", repr(e))
        time.sleep(max(5.0, SYNC_S - (time.time() - t)))
