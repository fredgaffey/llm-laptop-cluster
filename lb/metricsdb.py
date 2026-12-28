"""lb-metrics: the cluster's measurement database, on wombat, apart from the scheduler.

    python3 -m lb.metricsdb serve --host IP          take readings in, answer questions (:7493)
    python3 -m lb.metricsdb maintain --dir DIR       hourly: files, energy, time saved (serve runs it)
    python3 -m lb.metricsdb snapshot --dir DIR       consistent copy for the nightly backup
    python3 -m lb.metricsdb check --dir DIR          every file against its checksum
    python3 -m lb.metricsdb load --dir DIR FILE      take a finished month back in (from the NAS or a backup)

Where things are, in DIR (/var/lib/lb-metrics):
    live.db      SQLite with a write-ahead log, synced on every commit: the last days of readings,
                 and all jobs, runs, leases, alerts, battery readings, heat changes and restarts
    parquet/     older readings, compressed by column, about a tenth of the size. A day's readings
                 move there after 2 days; a finished month becomes one checksummed file. Nothing is
                 thinned, and nothing here ever deletes a finished month.
    snap/        snapshots for the backup
    status.json  how far the import from sched.db has come, last good backup (lb-sched reads it)
Queries see one table per subject wherever the rows are (lb/metricsql.py). The live file list and
the live rows change in one transaction, so a crash at any point neither loses nor doubles a reading.

Why SQLite + Parquet + DuckDB: VictoriaMetrics is as small but has no SQL and can't join jobs;
TimescaleDB can, but is a Postgres server to run and feed on a laptop with 8 GB. DuckDB uses no
memory between questions. See DESIGN.md, "Measurements".
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import zlib

from lb.collect import FIELDS

PORT = 7493
SETTLE_S = 2 * 86400            # a day's readings stay in SQLite this long (late laptops, fast recent queries)
MONTH_SETTLE_S = 3 * 86400      # a month becomes one file this long after it ends
MIN_FREE = 10 << 30             # less disk than this: take nothing in (the laptops keep it)
MAX_BATCH = 1 << 20             # compressed
MAX_PLAIN = 16 << 20
SNAPSHOTS = 3                   # here; the backup machine keeps many more
ENGINE = "format parquet, compression zstd, compression_level 19, row_group_size 250000"

# Datasets that grow for good: table -> columns after (node, ts)
LOAD = ("role", "up", "cores", "cpu_used", "cpu_booked", "mem_total", "mem_used", "mem_booked", "jobs", "temp_c")
DATASETS = {"readings": tuple(FIELDS), "load": LOAD, "heat": ("cap_pct", "speed")}
JOB_COLS = ("id", "name", "kind", "grp", "state", "priority", "owner", "submitter", "origin", "submitted", "dispatched",
            "started", "finished", "run_s", "exit_code", "cpu", "mem", "gpu", "exclusive", "filler", "est_s", "timeout_s",
            "node", "attempts", "preempted", "cores_used", "peak_mb", "cpu_book", "mem_book", "heat_speed", "read_mb",
            "wrote_mb", "cache_hits", "cache_misses", "updated")        # never the command, its output or its error text
RUN_COLS = ("job", "attempt", "kind", "node", "started", "finished", "wall_s", "learned_s", "exit_code", "est_run", "est_transfer")
LEASE_COLS = ("id", "node", "owner", "reason", "state", "created", "expires", "released", "restored", "note", "decision")
MAINT_COLS = ("id", "node", "task", "due", "state", "note", "created", "updated", "done_at")

_cols = lambda names: ", ".join(names)
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS readings(node TEXT, seq INTEGER, ts INTEGER, {', '.join(k + ' DOUBLE' for k in FIELDS)},
  PRIMARY KEY(node, seq));
CREATE TABLE IF NOT EXISTS load(src INTEGER PRIMARY KEY, node TEXT, ts DOUBLE, role TEXT, {', '.join(k + ' DOUBLE' for k in LOAD[1:])});
CREATE TABLE IF NOT EXISTS heat(src INTEGER PRIMARY KEY, node TEXT, ts DOUBLE, cap_pct DOUBLE, speed DOUBLE);
CREATE TABLE IF NOT EXISTS senders(node TEXT PRIMARY KEY, last_seq INTEGER, last_ts INTEGER, last_seen DOUBLE, boot DOUBLE);
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, dataset TEXT, month TEXT, rows INTEGER, bytes INTEGER, sha256 TEXT,
  ts_min DOUBLE, ts_max DOUBLE, created DOUBLE, final INTEGER DEFAULT 0, nas_checked DOUBLE);
CREATE TABLE IF NOT EXISTS retired(path TEXT PRIMARY KEY, at DOUBLE);
CREATE TABLE IF NOT EXISTS marks(k TEXT PRIMARY KEY, v DOUBLE);
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, {', '.join(f"{c} {'TEXT' if c in ('name', 'kind', 'grp', 'state', 'owner', 'submitter', 'origin', 'node') else 'DOUBLE'}" for c in JOB_COLS[1:])});
CREATE TABLE IF NOT EXISTS runs(src INTEGER PRIMARY KEY, job TEXT, attempt INTEGER, kind TEXT, node TEXT, {', '.join(c + ' DOUBLE' for c in RUN_COLS[4:])});
CREATE TABLE IF NOT EXISTS leases(id INTEGER PRIMARY KEY, node TEXT, owner TEXT, reason TEXT, state TEXT, created DOUBLE,
  expires DOUBLE, released DOUBLE, restored DOUBLE, note TEXT, decision TEXT);
CREATE TABLE IF NOT EXISTS maintenance(id INTEGER PRIMARY KEY, node TEXT, task TEXT, due DOUBLE, state TEXT, note TEXT,
  created DOUBLE, updated DOUBLE, done_at DOUBLE);
CREATE TABLE IF NOT EXISTS alerts(key TEXT, first DOUBLE, text TEXT, level TEXT, cleared DOUBLE, PRIMARY KEY(key, first));
CREATE TABLE IF NOT EXISTS heat_changes(ts DOUBLE PRIMARY KEY, mode TEXT, until DOUBLE, by TEXT, reason TEXT, login TEXT);
CREATE TABLE IF NOT EXISTS battery(node TEXT, day TEXT, ts DOUBLE, "full" DOUBLE, design DOUBLE, cycles DOUBLE, charge_pct DOUBLE,
  charge_limit TEXT, battery_temp_c DOUBLE, PRIMARY KEY(node, day));
CREATE TABLE IF NOT EXISTS restarts(node TEXT, boot DOUBLE, PRIMARY KEY(node, boot));
CREATE TABLE IF NOT EXISTS speeds(node TEXT PRIMARY KEY, speed DOUBLE, measured INTEGER);
CREATE TABLE IF NOT EXISTS speed_tests(ts DOUBLE, node TEXT, kind TEXT, peer TEXT, value DOUBLE, unit TEXT, bytes DOUBLE);
CREATE TABLE IF NOT EXISTS job_energy(job TEXT PRIMARY KEY, node TEXT, wh DOUBLE, laptop_wh DOUBLE, covered_pct DOUBLE);
CREATE TABLE IF NOT EXISTS mac_jobs(job TEXT PRIMARY KEY, mac_run_s DOUBLE, basis TEXT, mac_cpu_h DOUBLE, mac_start DOUBLE, mac_finish DOUBLE);
CREATE TABLE IF NOT EXISTS mac_days(day TEXT, project TEXT, jobs INTEGER, wait_cluster_h DOUBLE, wait_mac_h DOUBLE,
  wait_saved_h DOUBLE, mac_cpu_h_avoided DOUBLE, measured_pct DOUBLE, PRIMARY KEY(day, project));
CREATE TABLE IF NOT EXISTS backups(machine TEXT, at DOUBLE, snapshot TEXT, files INTEGER, bytes DOUBLE, PRIMARY KEY(machine, at));
"""


def log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(1 << 20):
            h.update(b)
    return h.hexdigest()


def fsync(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    def __init__(self, d: str):
        self.dir = os.path.realpath(d)
        self.pq = os.path.join(self.dir, "parquet")
        os.makedirs(self.pq, exist_ok=True)
        self._local = threading.local()
        self.lock = threading.Lock()        # one writer at a time in this process
        c = self.db()
        c.executescript(SCHEMA)
        for table, want in (("readings", FIELDS), ("jobs", JOB_COLS)):      # fields added later
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            for k in want:
                if k not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {k} DOUBLE")

    def db(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = self._local.c = sqlite3.connect(os.path.join(self.dir, "live.db"), timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")        # an acknowledged batch survives a power cut
        return c

    def tx(self):
        return Tx(self)

    def mark(self, k: str, v: float | None = None) -> float:
        c = self.db()
        if v is not None:
            c.execute("INSERT OR REPLACE INTO marks VALUES (?,?)", (k, v))
            return v
        r = c.execute("SELECT v FROM marks WHERE k=?", (k,)).fetchone()
        return r[0] if r else 0.0

    # -------------------------------------------------------- readings in
    def ingest(self, node: str, data: bytes) -> dict:
        """One batch from lb-collect. Stored and synced before the answer; a batch sent again
        (the answer got lost) changes nothing, because its numbers were already seen."""
        if shutil.disk_usage(self.dir).free < MIN_FREE:
            raise OSError("disk nearly full: keep your readings, try later")
        z = zlib.decompressobj()
        try:
            plain = z.decompress(data, MAX_PLAIN)
            if z.unconsumed_tail or not z.eof:
                raise ValueError("batch too big or cut short")
            b = json.loads(plain)
            cols, rows, boot = list(b["cols"]), b["rows"], float(b["boot"])
        except (zlib.error, KeyError, TypeError, ValueError) as e:
            raise ValueError(f"bad batch: {e}")
        if b.get("node") != node:
            raise ValueError("batch from another laptop")
        keep = [(i + 2, c) for i, c in enumerate(cols) if c in FIELDS]      # a newer laptop's extra fields wait for the hub
        now, good, bad = time.time(), [], 0
        for r in rows:
            try:
                seq, ts = int(r[0]), int(r[1])
                if not now - 200 * 86400 < ts < now + 86400:
                    raise ValueError
                good.append((node, seq, ts, *(number(r[i]) for i, _ in keep)))
            except (TypeError, ValueError, IndexError, OverflowError):
                bad += 1
        with self.tx() as c:
            s = c.execute("SELECT * FROM senders WHERE node=?", (node,)).fetchone()
            last = s["last_seq"] if s else 0
            new = [g for g in good if g[1] > last]
            c.executemany(f"INSERT OR IGNORE INTO readings(node, seq, ts{''.join(', ' + k for _, k in keep)}) "
                          f"VALUES ({','.join('?' * (3 + len(keep)))})", new)
            if s is None or abs((s["boot"] or 0) - boot) > 60:
                c.execute("INSERT OR IGNORE INTO restarts VALUES (?,?)", (node, boot))
            if new:                 # sent with the readings, so stored once like them
                c.executemany("INSERT INTO speed_tests VALUES (?,?,?,?,?,?,?)", [t for x in b.get("tests") or [] if (t := speed_test(node, x))])
            if good:
                c.execute("INSERT OR REPLACE INTO senders VALUES (?,?,?,?,?)",
                          (node, max(last, max(g[1] for g in good)), max(g[2] for g in good), now, boot))
        return {"ok": True, "stored": len(new), "repeated": len(good) - len(new), "refused": bad}

    # -------------------------------------------------------- history from sched.db
    def sync(self, sched_db: str) -> dict:
        """Copy what is new in the scheduler's database, read-only and in short reads."""
        s = sqlite3.connect(f"file:{sched_db}?mode=ro", uri=True, timeout=5)
        s.row_factory = sqlite3.Row
        done = {}
        try:
            have = {r[0] for r in s.execute("SELECT name FROM sqlite_master WHERE type='table'")}

            def copy(src, dst, cols, where="1=1", args=(), rename=None, rowid=False):
                if src not in have:
                    return
                there = {r[1] for r in s.execute(f"PRAGMA table_info({src})")}
                use = [c for c in cols if c in there]
                names = (["src"] if rowid else []) + [(rename or {}).get(c, c) for c in use]
                q = f"SELECT {'rowid, ' if rowid else ''}{', '.join(use)} FROM {src} WHERE {where} ORDER BY rowid LIMIT 20000"
                rows = [tuple(r) for r in s.execute(q, args)]
                with self.tx() as c:
                    c.executemany(f"INSERT OR REPLACE INTO {dst}({', '.join(quote(n) for n in names)}) VALUES ({','.join('?' * len(names))})", rows)
                    if rowid and rows:
                        c.execute("INSERT OR REPLACE INTO marks VALUES (?,?)", (src, rows[-1][0]))
                done[dst] = done.get(dst, 0) + len(rows)
                return rows
            # growing tables, by row number, until there is nothing more
            for src, dst, cols in (("load_samples", "load", ("node", "ts", *LOAD)), ("heat_samples", "heat", ("node", "ts", "cap_pct", "speed")),
                                   ("runs", "runs", RUN_COLS)):
                while copy(src, dst, cols, "rowid > ?", (self.mark(src),), rowid=True):
                    pass
            # jobs change until they finish: everything touched since last time
            there = {x[1] for x in s.execute("PRAGMA table_info(jobs)")}
            jc = [c for c in JOB_COLS if c in there]
            while True:
                rows = [tuple(r) for r in s.execute(
                    f"SELECT {', '.join(jc)} FROM jobs "
                    "WHERE COALESCE(updated, submitted, 0) >= ? ORDER BY COALESCE(updated, submitted, 0) LIMIT 20000", (self.mark("jobs"),))]
                with self.tx() as c:
                    c.executemany(f"INSERT OR REPLACE INTO jobs({', '.join(jc)}) VALUES ({','.join('?' * len(jc))})", rows)
                    if rows:
                        up, sub = jc.index("updated"), jc.index("submitted")
                        c.execute("INSERT OR REPLACE INTO marks VALUES ('jobs', ?)", (rows[-1][up] or rows[-1][sub] or 0,))
                done["jobs"] = done.get("jobs", 0) + len(rows)
                if len(rows) < 20000:
                    break
            copy("leases", "leases", LEASE_COLS)
            copy("maint", "maintenance", MAINT_COLS)
            copy("alert_state", "alerts", ("key", "first", "text", "level", "cleared"))
            copy("heat_log", "heat_changes", ("ts", "mode", "until", "by", "reason", "login"))
            copy("battery_health", "battery", ("node", "day", "ts", "full", "design", "cycles", "charge_pct", "charge_limit", "battery_temp_c"))
        finally:
            s.close()
        self.status()
        return done

    def status(self) -> dict:
        """For lb-sched: load_samples up to load_copied_to are safe here and may be deleted there."""
        c = self.db()
        b = c.execute("SELECT MAX(at) FROM backups").fetchone()[0]
        first = self.mark("started") or self.mark("started", time.time())
        edge = c.execute("SELECT MAX(ts) FROM load").fetchone()[0]
        edge = max(edge or 0, c.execute("SELECT MAX(ts_max) FROM files WHERE dataset='load'").fetchone()[0] or 0)
        d = {"load_copied_to": edge, "last_backup": b, "since": first, "at": time.time()}
        tmp = os.path.join(self.dir, "status.json.tmp")
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, tmp[:-4])
        return d

    # -------------------------------------------------------- old rows -> files
    def write_file(self, name: str, select: str, dataset: str, month: str, live: bool = True) -> dict | None:
        """Write rows to parquet/<name>, sync it, read it back and compare. Not listed yet."""
        from lb.metricsql import child
        path = os.path.join(self.pq, name)
        # In a process of its own, always. DuckDB brings its own copy of SQLite, and two copies
        # in one process undo each other's file locks: closing one then deletes the other's log.
        res = child({"write": path + ".tmp", "select": select, "dir": self.dir, "live": live, "engine": ENGINE}, 1800)
        if "error" in res:
            raise OSError(f"{name}: {res['error']}")
        a, b = res["wrote"], res["read"]
        if a != b:
            os.unlink(path + ".tmp")
            raise OSError(f"{name}: what was read back differs from what was written")
        if not a[0]:
            os.unlink(path + ".tmp")
            return None
        os.replace(path + ".tmp", path)
        fsync(self.pq)
        return {"path": name, "dataset": dataset, "month": month, "rows": a[0], "bytes": os.path.getsize(path),
                "sha256": sha256(path), "ts_min": a[2], "ts_max": a[3], "created": time.time(), "final": 0, "nas_checked": None}

    @staticmethod
    def list_file(c, f: dict) -> None:
        c.execute(f"INSERT INTO files({', '.join(f)}) VALUES ({','.join('?' * len(f))})", list(f.values()))

    def free_name(self, stem: str) -> str:
        """Never write over a listed file: late readings of a finished month get their own."""
        used = {r[0] for r in self.db().execute("SELECT path FROM files UNION SELECT path FROM retired")}
        i = 1
        while (n := f"{stem}{'' if i == 1 else f'.p{i}'}.parquet") in used:
            i += 1
        return n

    def export(self, now: float | None = None) -> list[str]:
        """Move every full day older than SETTLE_S out of SQLite, then join finished months."""
        now, out = now or time.time(), []
        c = self.db()
        for ds, cols in DATASETS.items():
            edge = int((now - SETTLE_S) // 86400) * 86400
            for (day,) in c.execute(f"SELECT DISTINCT CAST(ts / 86400 AS INT) FROM {ds} WHERE ts < ? ORDER BY 1", (edge,)).fetchall():
                month, a, b = time.strftime("%Y-%m", time.gmtime(day * 86400)), day * 86400, (day + 1) * 86400
                types = lambda k: k if k == "role" else f"{k}::FLOAT AS {k}"
                key = "seq" if ds == "readings" else "src"
                top = c.execute(f"SELECT MAX({key}) FROM {ds} WHERE ts >= ? AND ts < ?", (a, b)).fetchone()[0]
                sel = (f"SELECT node, ts::{'INTEGER' if ds == 'readings' else 'DOUBLE'} AS ts, {', '.join(map(types, cols))} FROM live.{ds} "
                       f"WHERE ts >= {a} AND ts < {b} AND {key} <= {top} ORDER BY node, ts")
                f = self.write_file(self.free_name(f"{ds}-{time.strftime('%Y-%m-%d', time.gmtime(a))}"), sel, ds, month)
                with self.tx() as t:
                    n = t.execute(f"DELETE FROM {ds} WHERE ts >= ? AND ts < ? AND {key} <= ?", (a, b, top)).rowcount
                    if n != f["rows"]:          # something changed under us: roll back, try again next hour
                        raise OSError(f"{f['path']}: {f['rows']} rows written, {n} to remove")
                    self.list_file(t, f)
                out.append(f["path"])
            out += self.join_months(ds, now)
        for r in c.execute("SELECT path FROM retired WHERE at < ?", (now - 86400,)).fetchall():     # no query still reads it
            p = os.path.join(self.pq, r[0])
            if os.path.exists(p):
                os.unlink(p)
            c.execute("DELETE FROM retired WHERE path=?", (r[0],))
        for p in glob.glob(self.pq + "/*.tmp"):
            os.unlink(p)
        return out

    def join_months(self, ds: str, now: float) -> list[str]:
        out, c = [], self.db()
        for (month,) in c.execute("SELECT DISTINCT month FROM files WHERE dataset=? AND final=0 ORDER BY 1", (ds,)).fetchall():
            y, m = map(int, month.split("-"))
            import calendar
            end = calendar.timegm((y + m // 12, m % 12 + 1, 1, 0, 0, 0))
            if now < end + SETTLE_S + MONTH_SETTLE_S:
                continue
            parts = [r["path"] for r in c.execute("SELECT path FROM files WHERE dataset=? AND month=? AND final=0", (ds, month))]
            src = ", ".join(f"'{self.pq}/{p}'" for p in parts)
            f = self.write_file(self.free_name(f"{ds}-{month}"), f"SELECT * FROM read_parquet([{src}], union_by_name=true) ORDER BY node, ts",
                                ds, month, live=False)
            f["final"] = 1
            with self.tx() as t:
                if f["rows"] != t.execute(f"SELECT SUM(rows) FROM files WHERE path IN ({','.join('?' * len(parts))})", parts).fetchone()[0]:
                    raise OSError(f"{f['path']}: rows don't add up")
                for p in parts:
                    t.execute("DELETE FROM files WHERE path=?", (p,))
                    t.execute("INSERT INTO retired VALUES (?,?)", (p, now))
                self.list_file(t, f)
            out.append(f["path"])
        return out

    # -------------------------------------------------------- checks, old months, NAS
    def check(self) -> list[str]:
        bad = []
        for r in self.db().execute("SELECT * FROM files").fetchall():
            p = os.path.join(self.pq, r["path"])
            if not os.path.exists(p):
                bad.append(f"{r['path']}: missing")
            elif sha256(p) != r["sha256"]:
                bad.append(f"{r['path']}: damaged")
        return bad

    def load_file(self, path: str) -> dict:
        """Take a finished file back in, from a backup or the NAS: a missing or damaged listed
        one (its checksum must match), or one this database doesn't know (it must read cleanly)."""
        name = os.path.basename(path)
        m = re.fullmatch(rf"({'|'.join(DATASETS)})-(\d{{4}}-\d\d)(-\d\d)?(\.p\d+)?\.parquet", name)
        if not m:
            raise ValueError("not one of our files")
        digest, dst = sha256(path), os.path.join(self.pq, name)
        old = self.db().execute("SELECT * FROM files WHERE path=?", (name,)).fetchone()
        if old and old["sha256"] != digest:
            raise ValueError(f"{name}: checksum differs from the one recorded when it was written")
        import duckdb
        n, a, b = duckdb.connect().execute(f"SELECT count(*), min(ts), max(ts) FROM read_parquet(?)", (path,)).fetchone()
        if not old and self.db().execute("SELECT 1 FROM files WHERE dataset=? AND month=? AND ts_min <= ? AND ts_max >= ?",
                                         (m[1], m[2], b, a)).fetchone():
            raise ValueError(f"{name}: readings from that time are here already")
        if os.path.realpath(path) != dst:
            shutil.copyfile(path, dst + ".tmp")
            fsync(dst + ".tmp")
            if sha256(dst + ".tmp") != digest:
                raise OSError("copy went wrong")
            os.replace(dst + ".tmp", dst)
        if not old:
            with self.tx() as t:
                self.list_file(t, {"path": name, "dataset": m[1], "month": m[2], "rows": n, "bytes": os.path.getsize(dst),
                                   "sha256": digest, "ts_min": a, "ts_max": b, "created": time.time(), "final": 1, "nas_checked": None})
        return {"path": name, "rows": n}

    def to_nas(self, put, get) -> list[str]:
        """Copy finished months to the NAS and read each back. put(name, path) and get(name, path)
        are the file gateway's (branch `files`, not live yet). The local file stays either way."""
        done = []
        for r in self.db().execute("SELECT * FROM files WHERE final=1 AND nas_checked IS NULL").fetchall():
            back = os.path.join(self.dir, "nas-check.tmp")
            try:
                put(r["path"], os.path.join(self.pq, r["path"]))
                get(r["path"], back)
                if sha256(back) != r["sha256"]:
                    raise OSError("read back differently")
                self.db().execute("UPDATE files SET nas_checked=? WHERE path=?", (time.time(), r["path"]))
                done.append(r["path"])
            except OSError as e:
                log("NAS copy", r["path"], e)
            finally:
                if os.path.exists(back):
                    os.unlink(back)
        return done

    # -------------------------------------------------------- backup
    def snapshot(self) -> str:
        """snap/<stamp>/: a consistent live.db and a list of every file with checksums. Not
        compressed: the backup sends only the blocks that changed, compressed on the way."""
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        base = os.path.join(self.dir, "snap")
        tmp, dst = f"{base}/.{stamp}", f"{base}/{stamp}"
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        copy = sqlite3.connect(f"{tmp}/live.db")
        with copy:
            self.db().backup(copy, pages=2000, sleep=0.01)
        copy.execute("PRAGMA journal_mode=DELETE")
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise OSError("snapshot failed its check")
        files = [dict(zip(("path", "rows", "bytes", "sha256"), r)) for r in copy.execute("SELECT path, rows, bytes, sha256 FROM files ORDER BY path")]
        copy.close()
        with open(f"{tmp}/manifest.json", "w") as f:
            json.dump({"made": time.time(), "live_sha256": sha256(f"{tmp}/live.db"), "files": files}, f, indent=1)
        fsync(f"{tmp}/live.db")
        fsync(f"{tmp}/manifest.json")
        os.rename(tmp, dst)
        for old in sorted(glob.glob(f"{base}/[0-9]*"))[:-SNAPSHOTS]:
            shutil.rmtree(old)
        return dst


class Tx:
    def __init__(self, store: Store):
        self.s = store

    def __enter__(self) -> sqlite3.Connection:
        self.s.lock.acquire()
        self.c = self.s.db()
        try:
            self.c.execute("BEGIN IMMEDIATE")
        except BaseException:
            self.s.lock.release()
            raise
        return self.c

    def __exit__(self, kind, *_):
        try:
            self.c.execute("COMMIT" if kind is None else "ROLLBACK")
        finally:
            self.s.lock.release()


def number(v):
    return v if type(v) in (int, float) and math.isfinite(v) and abs(v) < 1e15 else None


TEST_KINDS = ("net", "internet", "disk_write", "disk_read")


def speed_test(node: str, x) -> tuple | None:
    try:
        ts, kind, peer, value, nbytes = x
        if kind in TEST_KINDS and number(ts) and number(value) is not None and re.fullmatch(r"[\w.-]{0,40}", peer):
            return (ts, node, kind, peer, value, "MB/s", number(nbytes))
    except (TypeError, ValueError):
        pass
    return None


def quote(name: str) -> str:
    return f'"{name}"'


def maintain(d: str, bench: str | None = None) -> dict:
    """Hourly, in its own process (DuckDB's memory goes back to the laptop afterwards)."""
    from lb import macsave, metricsql
    s, out = Store(d), {}
    for name, step in (("files", s.export), ("energy", lambda: metricsql.job_energy(s)), ("mac", lambda: macsave.update(s, bench))):
        try:
            out[name] = step()
        except Exception as e:
            log("maintain", name, repr(e))
            out[name] = f"failed: {e}"
    s.status()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-metrics", description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["serve", "maintain", "snapshot", "check", "load", "sync"])
    ap.add_argument("file", nargs="?")
    ap.add_argument("--dir", default="/var/lib/lb-metrics")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--sched-db", default="/var/lib/lb-sched/sched.db")
    ap.add_argument("--bench", default="/opt/lb/bench")
    a = ap.parse_args(argv)
    if a.cmd == "serve":
        from lb import metricsapi
        return metricsapi.serve(a)
    if a.cmd == "maintain":
        print(json.dumps(maintain(a.dir, a.bench)))
        return 0
    s = Store(a.dir)
    if a.cmd == "check":
        bad = s.check()
        print("\n".join(bad) or "every file matches its checksum")
        return 1 if bad else 0
    print({"snapshot": s.snapshot, "load": lambda: s.load_file(a.file), "sync": lambda: s.sync(a.sched_db)}[a.cmd]())
    return 0


if __name__ == "__main__":
    sys.exit(main())
