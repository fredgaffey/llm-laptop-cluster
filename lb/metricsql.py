"""Questions to the measurement database: read-only SQL (DuckDB) over live rows and old files
as one, and the ready-made reports.

Each query runs in its own short-lived process that can't write a byte to any file (the kernel
refuses), can read only the database's own folder, takes one SELECT, and is killed at its time
limit. `python3 -m lb.metricsql` is that process: a JSON request on stdin, rows on stdout.
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import subprocess
import sys
import time

TIMEOUT_S, MAX_ROWS, MEMORY = 20, 10_000, "300MB"
CSV_ROWS = 200_000
EXT = os.environ.get("LB_DUCKDB_EXT") or "/opt/lb-metrics/ext"        # DuckDB's own sqlite reader, put there by setup/metrics.yml
PLAIN = ("jobs", "runs", "leases", "maintenance", "alerts", "heat_changes", "battery", "restarts", "speeds", "speed_tests",
         "job_energy", "mac_jobs", "mac_days", "backups", "senders", "files")


def attach(k, d: str) -> None:
    k.execute(f"SET extension_directory='{EXT}'")
    k.execute("SET autoinstall_known_extensions=false")
    k.execute("LOAD sqlite")
    k.execute(f"ATTACH '{d}/live.db' AS live (TYPE sqlite, READ_ONLY)")


def open_view(d: str, memory: str = MEMORY):
    """A locked-down connection where every table is whole. One transaction, so the file list
    and the live rows are from the same moment."""
    import duckdb
    from lb.metricsdb import DATASETS
    d = os.path.realpath(d)
    k = duckdb.connect(":memory:", config={"memory_limit": memory, "threads": 1, "temp_directory": ""})
    attach(k, d)
    k.execute(f"SET allowed_directories=['{d}/parquet']")
    k.execute("SET enable_external_access=false")
    k.execute("SET lock_configuration=true")
    k.execute("BEGIN")
    files: dict[str, list[str]] = {}
    for ds, p in k.execute("SELECT dataset, path FROM live.files ORDER BY path").fetchall():
        files.setdefault(ds, []).append(f"'{d}/parquet/{p}'")
    for ds, cols in DATASETS.items():
        cast = lambda c: c if c == "role" else f"{c}::FLOAT AS {c}"
        q = f"SELECT node, ts::DOUBLE AS ts, {', '.join(map(cast, cols))} FROM live.{ds}"
        if files.get(ds):
            q += f" UNION ALL BY NAME SELECT * REPLACE (ts::DOUBLE AS ts) FROM read_parquet([{', '.join(files[ds])}], union_by_name=true)"
        k.execute(f"CREATE TEMP VIEW {ds} AS SELECT to_timestamp(ts) AS time, * FROM ({q})")
    for t in PLAIN:
        k.execute(f"CREATE TEMP VIEW {t} AS SELECT * FROM live.{t}")
    return k


def one_select(k, sql: str):
    import duckdb
    st = k.extract_statements(sql)
    word = re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql, flags=re.S).lstrip(" \t\r\n(")[:7].lower()
    if not re.match(r"(select|with|from)\b", word):        # PRAGMA and SHOW count as SELECT for DuckDB
        raise ValueError("one SELECT (or WITH ... SELECT) please")
    if len(st) != 1 or st[0].type != duckdb.StatementType.SELECT:
        raise ValueError("one SELECT (or WITH ... SELECT) please")
    return st[0]


def _write(q: dict) -> int:
    """Rows into a new Parquet file, synced, and what both sides add up to (Store.write_file)."""
    import duckdb
    from lb.metricsdb import fsync
    try:
        k = duckdb.connect(":memory:", config={"memory_limit": "400MB", "threads": 1, "temp_directory": q["dir"] + "/tmp"})
        if q["live"]:
            attach(k, q["dir"])
        k.execute(f"COPY ({q['select']}) TO '{q['write']}' ({q['engine']})")
        digest = "count(*), coalesce(bit_xor(hash(t)), 0), min(ts), max(ts)"
        a = k.execute(f"SELECT {digest} FROM ({q['select']}) t").fetchone()
        fsync(q["write"])
        b = k.execute(f"SELECT {digest} FROM read_parquet('{q['write']}') t").fetchone()
        print(json.dumps({"wrote": a, "read": b}))
    except Exception as e:
        print(json.dumps({"error": " ".join(str(e).split())[:500]}))
    return 0


def _child() -> int:
    import resource
    q = json.load(sys.stdin)
    if "write" in q:            # from lb-metrics itself, never from a request
        return _write(q)
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))       # no file can grow: not a copy, not a temp file
    try:
        k = open_view(q["dir"], q.get("memory") or MEMORY)
        cur = k.execute(one_select(k, q["sql"]))
        names = [c[0] for c in cur.description]
        single = [str(c[1]) == "FLOAT" for c in cur.description]       # stored as 32-bit: 6 digits mean something
        rows = cur.fetchmany(q["rows"] + 1)
    except Exception as e:
        print(json.dumps({"error": " ".join(str(e).split())[:500]}))
        return 0
    more, rows = len(rows) > q["rows"], rows[:q["rows"]]
    clean = lambda v, f=False: (float(f"{v:.6g}") if f and v is not None and math.isfinite(v) else None if isinstance(v, float) and not math.isfinite(v) else round(v, 6) if isinstance(v, float) else v
                       if isinstance(v, (int, str, bool, type(None))) else str(v))
    json.dump({"columns": names, "rows": [[clean(v, f) for v, f in zip(r, single)] for r in rows], "truncated": more}, sys.stdout)
    return 0


def child(req: dict, timeout: float) -> dict:
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "PYTHONPATH", "LB_DUCKDB_EXT", "HOME", "TZ")}
    p = subprocess.run([sys.executable, "-m", "lb.metricsql"], input=json.dumps(req), capture_output=True, text=True,
                       timeout=timeout, env=env, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise MemoryError("the query process died (out of memory?): " + p.stderr.strip()[-200:])


def query(d: str, sql: str, timeout: float = TIMEOUT_S, rows: int = MAX_ROWS, memory: str = MEMORY) -> dict:
    t0 = time.monotonic()
    if len(sql) > 20_000:
        raise ValueError("query too long")
    try:
        res = child({"dir": d, "sql": sql, "rows": rows, "memory": memory}, timeout)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"stopped after {timeout:g} s: ask for less time or fewer columns")
    if "error" in res:
        raise ValueError(res["error"])
    res["seconds"] = round(time.monotonic() - t0, 2)
    return res


def as_csv(res: dict) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(res["columns"])
    w.writerows(res["rows"])
    return out.getvalue()


# ------------------------------------------------------------------ energy per job
ENERGY = """
WITH todo AS (SELECT id, node, started, finished, cores_used * run_s AS cpu_s FROM jobs
              WHERE state IN ('done', 'failed') AND cores_used IS NOT NULL AND run_s >= 30 AND finished > {after} AND finished < {before}
                AND id NOT IN (SELECT job FROM job_energy)),
     cores AS (SELECT node, max(cores) AS n FROM load GROUP BY node)
SELECT t.id, t.node, sum(r.pkg_j) / 3600 * least(1, any_value(t.cpu_s) / nullif(sum(r.cpu_pct / 100 * c.n * 15), 0)) AS wh,
       sum(r.pkg_j) / 3600 AS laptop_wh, least(100, 100 * count(r.pkg_j) * 15 / any_value(t.finished - t.started)) AS covered
FROM todo t JOIN cores c USING (node) JOIN readings r ON r.node = t.node AND r.ts > t.started AND r.ts <= t.finished + 15
WHERE r.ts > {after} - 700000 GROUP BY t.id, t.node HAVING covered >= 80
"""


def job_energy(store, now: float | None = None) -> int:
    """ESTIMATE: the laptop's CPU-package energy while the job ran, times the job's share of
    the CPU time used there. Idle power is shared out too; screen, SSD and Wi-Fi aren't in it."""
    now = now or time.time()
    res = query(store.dir, ENERGY.format(after=now - 8 * 86400, before=now - 900), timeout=300, rows=100_000, memory="500MB")
    with store.tx() as c:
        c.executemany("INSERT OR REPLACE INTO job_energy VALUES (?,?,?,?,?)", [r for r in res["rows"] if r[2] is not None])
    return len(res["rows"])


# ------------------------------------------------------------------ ready-made reports
# {s} = start (epoch seconds) of the period asked for. (title, note, SQL)
REPORTS = {
    "overview": ("Each laptop at a glance", "", """
        SELECT node, max(time) AS last_reading, round(avg(cpu_pct), 1) AS cpu_pct, round(avg(temp_c), 1) AS avg_c, max(temp_c) AS max_c,
               round(sum(pkg_j) / 3.6e6, 3) AS cpu_kwh, round(sum(disk_write_mb) / 1000, 1) AS written_gb,
               round(sum(net_rx_mb + net_tx_mb) / 1000, 1) AS network_gb, round(avg(self_cpu_ms) / 150, 3) AS collector_pct_of_a_core
        FROM readings WHERE ts > {s} GROUP BY node ORDER BY node"""),
    "efficiency": ("Work per watt-hour, by laptop", "Work = billions of CPU cycles run; energy = CPU package only (no screen, SSD, Wi-Fi). "
                   "Cycles on different CPUs aren't equal work: see job_efficiency for the same jobs side by side.", """
        WITH c AS (SELECT node, max(cores) AS n FROM load GROUP BY node)
        SELECT node, round(sum(pkg_j) / 3600, 1) AS wh, round(sum(cpu_pct / 100 * n * 15) / 3600, 1) AS core_hours,
               round(sum(cpu_pct / 100 * n * 15 * mhz_busy / 1000) / nullif(sum(pkg_j) / 3600, 0)) AS gcycles_per_wh,
               round(sum(cpu_pct / 100 * n * 15) / 3600 / nullif(sum(pkg_j) / 3600, 0), 3) AS core_hours_per_wh
        FROM readings JOIN c USING (node) WHERE ts > {s} AND pkg_j IS NOT NULL AND mhz_busy IS NOT NULL GROUP BY node ORDER BY 4 DESC"""),
    "job_efficiency": ("Energy per run of the same kind of job (estimated)", "Only kinds with 3 or more runs on 2 or more laptops. "
                       "vs_best = energy against the most frugal laptop for that kind.", """
        WITH e AS (SELECT kind, j.node, count(*) AS runs, median(wh / coalesce(nullif(est_s, 0), 1)) AS per_unit, median(wh) AS wh
                   FROM job_energy x JOIN jobs j ON j.id = x.job WHERE state = 'done' AND finished > {s} GROUP BY ALL HAVING runs >= 3)
        SELECT kind, node, runs, round(wh, 4) AS median_wh, round(per_unit / min(per_unit) OVER (PARTITION BY kind), 2) AS vs_best
        FROM e QUALIFY count(*) OVER (PARTITION BY kind) >= 2 ORDER BY kind, vs_best"""),
    "clock_limits": ("Best clock per laptop", "Cycles per joule at each clock while at least 40% busy, 5 minutes of readings or more. "
                     "Lower clocks are nearly always more frugal; speed_pct is what that clock costs.", """
        WITH c AS (SELECT node, max(cores) AS n FROM load GROUP BY node),
             b AS (SELECT node, round(mhz_busy / 200) * 200 AS mhz, count(*) AS readings, avg(temp_c) AS c,
                          sum(cpu_pct / 100 * n * 15 * mhz_busy / 1000) / sum(pkg_j) AS gj
                   FROM readings JOIN c USING (node) WHERE ts > {s} AND cpu_pct >= 40 AND pkg_j > 0 AND mhz_busy IS NOT NULL
                   GROUP BY ALL HAVING count(*) >= 20)
        SELECT node, mhz, readings, round(c, 1) AS avg_c, round(gj, 3) AS gcycles_per_joule,
               round(100 * mhz / max(mhz) OVER (PARTITION BY node)) AS speed_pct, gj = max(gj) OVER (PARTITION BY node) AS best
        FROM b ORDER BY node, mhz"""),
    "links": ("Slowest links first", "Time to open a connection; Wi-Fi link speed is what the card negotiated, not measured throughput.", """
        SELECT node, round(median(lat_hub_ms), 1) AS to_wombat_ms, round(quantile_cont(lat_hub_ms, 0.95), 1) AS p95_ms,
               round(median(lat_router_ms), 1) AS to_router_ms, round(median(lat_nas_ms), 1) AS to_nas_ms, round(avg(wifi_dbm)) AS wifi_dbm,
               round(median(wifi_tx_mbit)) AS wifi_tx_mbit, round(median(wifi_rx_mbit)) AS wifi_rx_mbit,
               round(sum(wifi_retry_n) / nullif(sum(net_tx_mb), 0), 1) AS retries_per_mb, sum(wifi_fail_n) AS failed_sends
        FROM readings WHERE ts > {s} GROUP BY node ORDER BY wifi_tx_mbit"""),
    "hot_full": ("Hours hot, and hours at full charge", "Hot hours come from the minute history kept since 21 Dec 2026; "
                 "charge hours from the detailed readings. CPU heat only stands in for battery heat.", """
        WITH h AS (SELECT node, count(*) / 60 AS hours, count(*) FILTER (temp_c >= 75) / 60 AS over_75, count(*) FILTER (temp_c >= 90) / 60 AS over_90
                   FROM load WHERE ts > {s} AND temp_c IS NOT NULL GROUP BY node),
             b AS (SELECT node, count(*) / 240 AS hours, count(*) FILTER (bat_pct >= 95) / 240 AS f, count(*) FILTER (bat_pct >= 95 AND temp_c >= 75) / 240 AS hf
                   FROM readings WHERE ts > {s} AND bat_pct IS NOT NULL OR ts > {s} AND temp_c IS NOT NULL GROUP BY node)
        SELECT node, round(h.hours, 1) AS hours_seen, round(over_75, 1) AS over_75_c, round(over_90, 1) AS over_90_c, round(b.hours, 1) AS detailed_hours,
               round(f, 1) AS at_95_charge, round(hf, 1) AS hot_and_full FROM h FULL JOIN b USING (node) ORDER BY over_75 DESC NULLS LAST"""),
    "battery": ("Battery capacity", "change = percentage points since the first reading. Trend needs 14 days. doubtful = the laptop reports exactly 100% and 0 cycles.", """
        SELECT node, max(day) AS day, round(100 * arg_max("full" / design, day), 1) AS health_pct,
               round(100 * (arg_max("full" / design, day) - arg_min("full" / design, day)), 1) AS change, count(*) AS days,
               CASE WHEN count(*) >= 14 THEN round(3000 * regr_slope("full" / design, ts / 86400), 2) END AS points_per_month,
               nullif(arg_max(cycles, day), 0) AS cycles, arg_max(charge_pct, day) AS charge_pct, arg_max(charge_limit, day) AS charge_limit,
               bool_and("full" = design AND coalesce(cycles, 0) = 0) AS doubtful
        FROM battery GROUP BY node ORDER BY health_pct"""),
    "ssd": ("SSD wear", "years_left is a straight line from the drive's own figure for life used, at the hours it is on; blank until it reports 1% or more.", """
        SELECT node, max(ssd_written_gb) AS written_gb_ever, round(sum(disk_write_mb) / 1000 / nullif((max(ts) - min(ts)) / 86400, 0), 1) AS gb_per_day,
               max(ssd_used_pct) AS life_used_pct, min(ssd_spare_pct) AS spare_pct, max(ssd_hours) AS hours_on,
               CASE WHEN max(ssd_used_pct) >= 1 THEN round(max(ssd_hours) * (100 - max(ssd_used_pct)) / max(ssd_used_pct) / 8766, 1) END AS years_left,
               max(ssd_media_err_n) AS media_errors, max(ssd_unsafe_n) AS power_losses
        FROM readings WHERE ts > {s} GROUP BY node ORDER BY gb_per_day DESC"""),
    "ssd_jobs": ("Which jobs write most", "Counted by the job wrapper; jobs before it was installed have none.", """
        SELECT kind, owner, count(*) AS runs, round(sum(wrote_mb) / 1000, 1) AS written_gb, round(median(wrote_mb)) AS median_mb, round(sum(read_mb) / 1000, 1) AS read_gb
        FROM jobs WHERE finished > {s} AND wrote_mb IS NOT NULL GROUP BY ALL ORDER BY sum(wrote_mb) DESC LIMIT 50"""),
    "throttling": ("Time the CPU held itself back", "Time counts, not the number of events: possum logged 14.7 million events in under 6 seconds of throttling.", """
        SELECT node, round(sum(throttle_pkg_ms) / 3.6e6, 2) AS hours, round(100 * sum(throttle_pkg_ms) / (count(throttle_pkg_ms) * 15000), 2) AS pct_of_time,
               sum(throttle_pkg_n) AS events, round(avg(temp_c) FILTER (throttle_pkg_ms > 1000), 1) AS avg_c_when_throttled
        FROM readings WHERE ts > {s} AND throttle_pkg_ms IS NOT NULL GROUP BY node ORDER BY hours DESC"""),
    "restarts": ("Restarts", "", "SELECT node, count(*) AS restarts, to_timestamp(max(boot)) AS latest FROM restarts WHERE boot > {s} GROUP BY node ORDER BY 2 DESC"),
    "wasted": ("Booked but not used", "Core-hours and GB-hours that jobs held and didn't use, as booked by the scheduler. BOINC left out.", """
        SELECT owner, kind, count(*) AS runs, round(sum((coalesce(cpu_book, cpu) / 1000 - cores_used) * run_s) / 3600, 1) AS core_hours_idle,
               round(100 * sum(cores_used * run_s) / sum(coalesce(cpu_book, cpu) / 1000 * run_s)) AS cores_used_pct,
               round(sum(greatest(coalesce(mem_book, mem) - peak_mb, 0) / 1024 * run_s) / 3600, 1) AS gb_hours_idle
        FROM jobs WHERE finished > {s} AND state = 'done' AND coalesce(filler, 0) = 0 AND cores_used IS NOT NULL
        GROUP BY ALL HAVING core_hours_idle > 0 ORDER BY core_hours_idle DESC LIMIT 50"""),
    "time_saved": ("Time saved for the Mac, by project", "See /docs for the formula. Two separate things, never to be added: wait_saved_h = hours you'd have waited longer; "
                   "mac_cpu_h_avoided = hours of Mac cores kept free. Projects overlap, so they don't add up to *all*. measured_pct = share of jobs with a measured Mac speed; the rest use the general speed score.", """
        SELECT project, sum(jobs) AS jobs, round(sum(wait_cluster_h), 1) AS waited_h, round(sum(wait_mac_h), 1) AS mac_would_wait_h,
               round(sum(wait_saved_h), 1) AS wait_saved_h, round(sum(mac_cpu_h_avoided), 1) AS mac_cpu_h_avoided,
               round(sum(measured_pct * jobs) / nullif(sum(jobs), 0)) AS measured_pct
        FROM mac_days WHERE day >= strftime(to_timestamp({s}), '%Y-%m-%d') GROUP BY project ORDER BY wait_saved_h DESC"""),
    "time_saved_days": ("Time saved for the Mac, by day (all projects)", "A day can save at most 24 hours of waiting.", """
        SELECT day, jobs, round(wait_cluster_h, 1) AS waited_h, round(wait_mac_h, 1) AS mac_would_wait_h, round(wait_saved_h, 1) AS wait_saved_h,
               round(mac_cpu_h_avoided, 1) AS mac_cpu_h_avoided, round(measured_pct) AS measured_pct
        FROM mac_days WHERE project = '*all*' AND day >= strftime(to_timestamp({s}), '%Y-%m-%d') ORDER BY day DESC"""),
    "speed_tests": ("Speed tests", "Rare, short, only on idle laptops at home.", """
        SELECT kind, node, peer, count(*) AS tests, round(median(value), 1) AS median, any_value(unit) AS unit, to_timestamp(max(ts)) AS latest
        FROM speed_tests WHERE ts > {s} GROUP BY ALL HAVING count(*) > 0 ORDER BY kind, median"""),
    "size": ("Size of this database", "", """
        SELECT dataset, count(*) AS files, sum(rows) AS rows, round(sum(bytes) / 1e6, 1) AS mb, to_timestamp(min(ts_min)) AS first, to_timestamp(max(ts_max)) AS last,
               count(*) FILTER (final = 1 AND nas_checked IS NULL) AS waiting_for_nas FROM files GROUP BY dataset"""),
}


def report(d: str, name: str, days: float = 30) -> dict:
    title, note, sql = REPORTS[name]
    res = query(d, sql.replace("{s}", str(int(time.time() - days * 86400))))
    return {"report": name, "title": title, "note": note, "days": days, **res}


if __name__ == "__main__":
    sys.exit(_child())
