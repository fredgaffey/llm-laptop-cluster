"""Measurements: the collector against a fake /proc and /sys, the database (no loss, no doubles,
over resends, crashes and kills), read-only SQL, time saved for the Mac, backup and restore."""
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from unittest import mock

import pytest

from lb import collect, macsave, metricsapi, metricsbackup, sched
from lb import metricsdb as M

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def has_duckdb():
    try:
        import duckdb
        c = duckdb.connect()
        c.execute(f"SET extension_directory='{os.environ['LB_DUCKDB_EXT']}'")
        c.execute("LOAD sqlite")
        return True
    except Exception:
        return False


needs_duckdb = pytest.mark.skipif(not has_duckdb(), reason="needs duckdb and LB_DUCKDB_EXT (its sqlite extension)")


# ------------------------------------------------------------------ collector
def put(root, files):
    for k, v in files.items():
        p = root / k
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(v))


def laptop(root, busy=0, energy=1000, ms=0, wrote=0, rx=0):
    dev = "sys/devices/system/cpu/"
    put(root, {"proc/stat": f"cpu  {busy * 2} 0 0 {200 - busy * 2} 0 0 0 0 0 0\ncpu0 {busy} 0 0 {100 - busy} 0 0 0 0 0 0\n"
                            f"cpu1 {busy} 0 0 {100 - busy} 0 0 0 0 0 0\nprocs_running 3\n",
               "proc/loadavg": "1.50 1 1 1/1 1", "proc/meminfo": "MemTotal: 2048000 kB\nMemAvailable: 1024000 kB\nCached: 1024 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
               "proc/vmstat": "pswpin 0\npswpout 0\n", "proc/pressure/cpu": f"some avg10=0 avg60=0 avg300=0 total={busy * 1000}\n",
               "proc/diskstats": f"259 0 nvme0n1 10 0 2048 5 20 0 {wrote * 2048} 40 0 50 60\n 259 1 nvme0n1p1 9 0 9 9 9 0 999999 9 0 9 9\n",
               "proc/net/dev": f"h\nh\n lo: 9 0 0 0 0 0 0 0 9 0 0 0 0 0 0 0\n wlo1: {rx} 0 0 0 0 0 0 0 5 0 0 0 0 0 0 0\n tailscale0: 7 0 0 0 0 0 0 0 7 0 0 0 0 0 0 0\n",
               "proc/net/route": "Iface Destination Gateway Flags\nwlo1 00000000 0114000A 0003\n",
               dev + "cpu0/cpufreq/scaling_cur_freq": 3000000, dev + "cpu1/cpufreq/scaling_cur_freq": 1000000,
               dev + "cpu0/thermal_throttle/package_throttle_total_time_ms": ms, dev + "cpu0/thermal_throttle/package_throttle_count": 5,
               "sys/class/thermal/thermal_zone0/type": "x86_pkg_temp", "sys/class/thermal/thermal_zone0/temp": 71000,
               "sys/class/thermal/thermal_zone1/type": "SEN1", "sys/class/thermal/thermal_zone1/temp": 50,
               "sys/class/powercap/intel-rapl:0/name": "package-0", "sys/class/powercap/intel-rapl:0/energy_uj": energy,
               "sys/class/powercap/intel-rapl:0/max_energy_range_uj": 10_000_000,
               "sys/class/power_supply/BAT0/voltage_now": 12000000, "sys/class/power_supply/BAT0/current_now": 2000000,
               "sys/class/power_supply/BAT0/status": "Discharging", "sys/class/power_supply/BAT0/capacity": 55,
               "sys/class/power_supply/AC/type": "Mains", "sys/class/power_supply/AC/online": 0,
               "sys/block/nvme0n1/x": "", "sys/class/hwmon/hwmon0/name": "hp", "sys/class/hwmon/hwmon0/fan1_input": 0})


def test_one_reading(tmp_path):
    laptop(tmp_path)
    c = collect.Collector(str(tmp_path), run=lambda *a: "")
    first = c.read(1000.0)
    assert first["temp_c"] == 71 and "pkg_j" not in first and "disk_write_mb" not in first      # a rate needs two readings
    laptop(tmp_path, busy=50, energy=500, ms=1200, wrote=30, rx=2_000_000)
    put(tmp_path, {"proc/stat": "cpu  100 0 0 300 0 0 0 0 0 0\ncpu0 90 0 0 110 0 0 0 0 0 0\ncpu1 10 0 0 190 0 0 0 0 0 0\nprocs_running 3\n"})
    r = c.read(1015.0)
    assert r["cpu_pct"] == 50 and r["mhz_busy"] == pytest.approx(2800, abs=1)
    assert r["pkg_j"] == 10                                     # the counter wrapped round at 10 J
    assert (r["throttle_pkg_ms"], r["disk_write_mb"], r["net_rx_mb"], r["bat_w"], r["on_ac"]) == (1200, 30, 2, -24, 0)
    assert r["mem_used_mb"] == 1000
    assert "fan_rpm" not in r and "temp_board_c" not in r       # a fan at 0 and a sensor at 0.05 C are not readings
    assert set(r) <= set(collect.FIELDS)


def test_smart_picks_the_working_drive():
    doc = lambda w: json.dumps({"nvme_smart_health_information_log": {"data_units_written": w, "percentage_used": 3, "power_on_hours": 100}})
    s = collect.parse_smart(doc(10) + "\n" + doc(2_000_000) + "\n")
    assert (s["ssd_written_gb"], s["ssd_used_pct"]) == (1024, 3)
    assert collect.parse_smart("") == {}


def test_nothing_private_is_collected():
    src = open(os.path.join(REPO, "lb/collect.py")).read()
    assert "cmdline" not in src and "environ\"" not in src and "/comm" not in src
    assert not {"ssid", "serial", "name", "ip"} & set(collect.FIELDS)
    assert not {"command", "error", "stdout_tail", "stderr_tail", "inputs"} & set(M.JOB_COLS)


class Hub:
    def __init__(self, store, up=True, drop_answer=False):
        self.store, self.up, self.drop, self.got = store, up, drop_answer, 0

    def __call__(self, url, data):
        if not self.up:
            raise OSError("away")
        res = self.store.ingest(url.rsplit("/", 1)[1], data)
        self.got += 1
        if self.drop:
            raise OSError("answer lost")
        return res


@pytest.fixture
def store(tmp_path):
    with mock.patch.object(M, "MIN_FREE", 0):
        yield M.Store(str(tmp_path / "db"))


def count(store, t="readings"):
    return store.db().execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]


def test_hub_away_spool_restart_and_lost_answers_lose_and_double_nothing(tmp_path, store):
    state, t0 = tmp_path / "state", int(time.time()) - 90000
    state.mkdir()
    hub = Hub(store, up=False)
    s = collect.Sender("http://h", "dingo", str(state), 1.0, send=hub)
    for i in range(100):
        s.add(t0 + i * 15, {"temp_c": 50 + i % 7})
        s.flush()
    assert len(list(state.iterdir())) == 2 and count(store) == 0      # full files on disk, the rest in memory
    s.spool()                                                         # stopped
    s = collect.Sender("http://h", "dingo", str(state), 1.0, send=hub)
    s.add(t0 - 5000, {"temp_c": 1})                                   # the clock went back: still stored
    hub.up, hub.drop = True, True
    for _ in range(3):
        assert not s.flush()                                          # stored, but the answer never came
    hub.drop = False
    assert s.flush() and not list(state.iterdir())
    assert count(store) == 101
    assert store.db().execute("SELECT COUNT(DISTINCT seq) FROM readings").fetchone()[0] == 101
    assert count(store, "restarts") == 1


def batch(rows, node="dingo", boot=1.0, tests=()):
    return collect.pack(node, boot, rows, tests)


def test_bad_batches(store):
    now = time.time()
    with pytest.raises(ValueError):
        store.ingest("koala", batch([[1, now, {"temp_c": 5}]]))       # not its own
    import zlib
    for junk in (b"x", zlib.compress(b"[]"), zlib.compress(b"0" * (M.MAX_PLAIN + 1)), batch([[1, now, {"temp_c": 5}]])[:-9]):
        with pytest.raises(ValueError):
            store.ingest("dingo", junk)
    r = store.ingest("dingo", batch([[1, now, {"temp_c": float("nan"), "cpu_pct": "x; DROP TABLE"}], [2, 5, {"temp_c": 5}], ["a", now, {}]]))
    assert (r["stored"], r["refused"]) == (1, 2)
    assert tuple(store.db().execute("SELECT temp_c, cpu_pct FROM readings").fetchone()) == (None, None)
    with mock.patch.object(M, "MIN_FREE", 1 << 62), pytest.raises(OSError):
        store.ingest("dingo", batch([[9, now, {}]]))


SERVER = """
import sys, time
from lb import metricsdb as M
M.MIN_FREE = 0
s = M.Store(sys.argv[1])
i = 0
while True:
    i += 1
    from lb import collect
    s.ingest("dingo", collect.pack("dingo", 1.0, [[i * 10 + k, time.time(), {"temp_c": 50}] for k in range(10)]))
    print(i, flush=True)
"""


def test_killed_in_the_middle_keeps_every_acknowledged_batch(tmp_path):
    for round_ in range(3):
        d = str(tmp_path / f"db{round_}")
        p = subprocess.Popen([sys.executable, "-c", SERVER, d], stdout=subprocess.PIPE, text=True, cwd=REPO)
        acked = 0
        while acked < 20 + round_ * 13:
            acked = int(p.stdout.readline())
        p.send_signal(signal.SIGKILL)
        acked = max([acked] + [int(x) for x in p.stdout.read().split()])
        p.wait()
        # a power cut can also leave a half-written last page in the log
        with open(d + "/live.db-wal", "ab") as f:
            f.write(os.urandom(5000))
        c = sqlite3.connect(d + "/live.db")
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        n = c.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
        assert n % 10 == 0 and n >= acked * 10
        c.close()


# ------------------------------------------------------------------ files
DAY = 86400


def fill(store, start, days, per_day=20, node="dingo", first=1):
    rows = [[first + i, start + i * DAY // per_day, {"temp_c": 40 + i % 9, "disk_write_mb": i % 5 / 10}] for i in range(days * per_day)]
    store.ingest(node, batch(rows, node))
    return len(rows)


def total(store):
    from lb import metricsql
    return metricsql.query(store.dir, "SELECT count(*), round(sum(temp_c)), count(DISTINCT ts) FROM readings")["rows"][0]


@needs_duckdb
def test_days_move_to_files_then_months_join_and_nothing_changes(store):
    now = time.time()
    start = int(now // DAY - 75) * DAY
    n = fill(store, start, 70)
    before = total(store)
    assert before[0] == n
    made = store.export(now)
    assert count(store) == 0 and total(store) == before
    final = [r["path"] for r in store.db().execute("SELECT path FROM files WHERE final=1")]
    assert final and all(len(p) == len("readings-2026-12.parquet") for p in final) and len(made) > 70
    assert store.check() == [] and store.export(now) == []
    # DuckDB must never open the live database in this process: its SQLite would drop our locks
    assert os.path.exists(store.dir + "/live.db-wal")
    assert "attach(" not in open(os.path.join(REPO, "lb/metricsdb.py")).read()
    # a laptop that was away for weeks: its readings for a finished month get a file of their own
    late = fill(store, start, 2, node="koala")
    store.export(now)
    assert total(store)[0] == n + late and any(".p2" in r[0] for r in store.db().execute("SELECT path FROM files"))
    # superseded day files go a day later, finished months never
    store.export(now + 2 * DAY)
    assert total(store)[0] == n + late and store.check() == []
    assert all(os.path.exists(f"{store.pq}/{p}") for p in final)


@needs_duckdb
def test_crash_between_writing_a_file_and_listing_it(store):
    now = time.time()
    n = fill(store, int(now // DAY - 6) * DAY, 3)
    with mock.patch.object(M.Store, "list_file", side_effect=RuntimeError("power cut")), pytest.raises(RuntimeError):
        store.export(now)
    assert os.listdir(store.pq) and count(store) == n and total(store)[0] == n      # file there, not listed, rows still live
    store.export(now)
    assert count(store) == 0 and total(store)[0] == n and store.check() == []


@needs_duckdb
def test_load_an_old_month_again_and_nas_copies_are_read_back(store, tmp_path):
    now = time.time()
    n = fill(store, int(now // DAY - 75) * DAY, 30)
    store.export(now)
    f = store.db().execute("SELECT * FROM files WHERE final=1").fetchone()
    nas = tmp_path / "nas"
    nas.mkdir()
    get = lambda name, to: shutil.copyfile(nas / name, to)
    broken = lambda name, src: (nas / name).write_bytes(b"half")
    assert store.to_nas(broken, get) == []
    assert store.db().execute("SELECT COUNT(*) FROM files WHERE nas_checked IS NOT NULL").fetchone()[0] == 0
    assert f["path"] in store.to_nas(lambda name, src: shutil.copyfile(src, nas / name), get)
    assert store.check() == []                                                       # the local files stay
    os.unlink(f"{store.pq}/{f['path']}")
    assert store.check() == [f"{f['path']}: missing"]
    store.load_file(str(nas / f["path"]))
    assert store.check() == [] and total(store)[0] == n
    (nas / f["path"]).write_bytes(b"other")
    with pytest.raises(ValueError):
        store.load_file(str(nas / f["path"]))
    # into an empty database: accepted once, not twice under another name
    fresh = M.Store(str(tmp_path / "fresh"))
    good = shutil.copyfile(f"{store.pq}/{f['path']}", tmp_path / f["path"])
    assert fresh.load_file(str(good))["rows"] == f["rows"] == total(fresh)[0]
    with pytest.raises(ValueError):
        fresh.load_file(shutil.copyfile(good, str(good).replace(".parquet", ".p2.parquet")))


# ------------------------------------------------------------------ SQL
@needs_duckdb
@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('/etc/passwd')", "SELECT * FROM read_text('/etc/passwd')", "SELECT * FROM glob('/etc/*')",
    "COPY (SELECT 1) TO '{d}/parquet/x.csv'", "ATTACH '/tmp/x.db'", "INSTALL httpfs", "SET enable_external_access=true",
    "DELETE FROM live.readings", "DROP VIEW readings", "CREATE TABLE t(i INT)", "SELECT 1; SELECT 2", "PRAGMA database_list",
    "SELECT * FROM read_parquet('https://example.com/x.parquet')", "SELECT * FROM sqlite_scan('/etc/x.db', 't')", "", "EXPORT DATABASE '/tmp/x'",
    "SELECT * FROM read_text('{d}/status.json')", "CALL pragma_version()"])
def test_sql_reads_the_database_and_nothing_else(store, sql):
    from lb import metricsql
    fill(store, int(time.time()) - 1000, 1, 5)
    store.status()
    with pytest.raises(ValueError):
        metricsql.query(store.dir, sql.replace("{d}", store.dir))
    assert count(store) == 5 and os.listdir(store.pq) == []


@needs_duckdb
def test_sql_limits(store):
    from lb import metricsql
    with pytest.raises(TimeoutError):
        metricsql.query(store.dir, "SELECT count(*) FROM range(100000000) a, range(100000) b WHERE a.range % 7 = b.range % 5", timeout=2)
    with pytest.raises((ValueError, MemoryError)):
        metricsql.query(store.dir, "SELECT list(range) FROM range(400000000)", memory="50MB")
    r = metricsql.query(store.dir, "SELECT range, 1.5::FLOAT f, 'nan'::DOUBLE n FROM range(50)", rows=10)
    assert len(r["rows"]) == 10 and r["truncated"] and r["rows"][3] == [3, 1.5, None]
    assert metricsql.as_csv(r).splitlines()[:2] == ["range,f,n", "0,1.5,"]


@needs_duckdb
def test_every_report_runs_on_an_empty_database_and_on_data(store):
    from lb import metricsql
    for days in range(2):
        for name in metricsql.REPORTS:
            assert "rows" in metricsql.report(store.dir, name)
        fill(store, int(time.time()) - 80000, 1, 200)


@needs_duckdb
def test_energy_of_a_job_is_its_share_of_the_cpu(store):
    from lb import metricsql
    now = time.time()
    t0 = int(now) - 4000
    c = store.db()
    c.execute("INSERT INTO load(src, node, ts, cores) VALUES (1, 'dingo', ?, 10)", (now,))
    store.ingest("dingo", batch([[i, t0 + i * 15, {"cpu_pct": 50, "pkg_j": 300}] for i in range(1, 121)]))       # 20 W, 5 of 10 cores
    for jid, cores, end in (("a", 2.0, 1800), ("b", 1.0, 4000)):        # b's laptop reported for under half of its run
        c.execute("INSERT INTO jobs(id, state, node, started, finished, run_s, cores_used) VALUES (?, 'done', 'dingo', ?, ?, ?, ?)",
                  (jid, t0, t0 + end, end, cores))
    metricsql.job_energy(store, now + 1000)
    rows = [tuple(r) for r in c.execute("SELECT job, wh, laptop_wh FROM job_energy")]
    assert len(rows) == 1 and rows[0] == ("a", pytest.approx(4.0), pytest.approx(10.0))


# ------------------------------------------------------------------ history from sched.db
def sched_db(path):
    with mock.patch.object(sched, "load_speeds", return_value={}):
        return sched.Scheduler(str(path), None)


def test_history_is_copied_once_and_follows_changes(tmp_path, store):
    s = sched_db(tmp_path / "sched.db")
    c, now = s.db(), time.time()
    c.execute("INSERT INTO jobs(id, kind, state, submitted, updated, command, stderr_tail) VALUES ('j1','k','running',?,?,'secret','secret')", (now, now))
    c.executemany("INSERT INTO load_samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [(now + i, "dingo", "compute", 1, 12, 1, 1, 1, 1, 1, 1, 60) for i in range(50)])
    c.execute("INSERT INTO runs VALUES ('j1',1,'k','dingo',1,2,1,1,0,1,0)")
    c.execute("INSERT INTO alert_state VALUES ('emu:hot','hot','warning',5,5,NULL)")
    for _ in range(2):
        store.sync(str(tmp_path / "sched.db"))
    assert [count(store, t) for t in ("jobs", "load", "runs", "alerts")] == [1, 50, 1, 1]
    assert "secret" not in "\n".join(store.db().iterdump())
    c.execute("UPDATE jobs SET state='done', wrote_mb=7, updated=? WHERE id='j1'", (now + 5,))
    c.execute("INSERT OR REPLACE INTO alert_state VALUES ('emu:hot','hot again','warning',9,9,NULL)")
    store.sync(str(tmp_path / "sched.db"))
    assert tuple(store.db().execute("SELECT state, wrote_mb FROM jobs").fetchone()) == ("done", 7)
    assert count(store, "alerts") == 2              # the scheduler keeps the last one; here both stay
    assert store.status()["load_copied_to"] == pytest.approx(now + 49)


def test_scheduler_deletes_only_what_was_copied(tmp_path):
    s = sched_db(tmp_path / "sched.db")
    now = 3600.0 * 500000
    old = [now - 200 * DAY, now - 100 * DAY, now - 1 * DAY]
    s.db().executemany("INSERT INTO load_samples(ts, node) VALUES (?, 'x')", [(t,) for t in old])
    left = lambda: s.db().execute("SELECT COUNT(*) FROM load_samples WHERE node='x'").fetchone()[0]
    status = tmp_path / "status.json"
    with mock.patch.object(s, "dash_data", return_value={"nodes": []}), mock.patch.object(sched, "METRICS_STATUS", str(status)):
        s.load_tick(now)
        assert left() == 3                          # no measurement database: nothing goes
        status.write_text(json.dumps({"load_copied_to": now - 150 * DAY}))
        s.load_tick(now)
        assert left() == 2
        status.write_text(json.dumps({"load_copied_to": now}))
        s.load_tick(now)
        assert left() == 1


def test_alert_after_three_days_without_a_backup(tmp_path):
    s = sched_db(tmp_path / "sched.db")
    now, status = time.time(), tmp_path / "status.json"
    kinds = lambda: {a["kind"] for a in s.alerts(now)}
    with mock.patch.object(sched, "METRICS_STATUS", str(status)):
        assert kinds() == set()
        status.write_text(json.dumps({"at": now, "since": now - 2 * DAY, "last_backup": None}))
        assert kinds() == set()
        status.write_text(json.dumps({"at": now, "since": 0, "last_backup": now - 4 * DAY}))
        assert kinds() == {"metrics-backup"}
        status.write_text(json.dumps({"at": now - DAY, "last_backup": now}))
        assert kinds() == {"metrics"}


def test_job_disk_and_cache_lines():
    text = "x\nlb: cache hit deps@1\nlb: cache miss model@2\nlb: cache hit b\nlb: disk read 12 MB, wrote 3400 MB\n"
    assert sched.DISK_RE.findall(text) == [("12", "3400")] and sched.CACHE_RE.findall(text) == ["hit", "miss", "hit"]


# ------------------------------------------------------------------ time saved
def job(id, sub, run, cores=1.0, node="dingo", start=None, **k):
    start = sub if start is None else start
    return {"id": id, "kind": "k", "owner": "p", "node": node, "submitted": sub, "started": start, "finished": start + run, "run_s": run,
            "heat_speed": None, "cores": cores, "cores_used": cores, "cpu": 1000, "peak_mb": 100, "mem": 1024, **k}


def test_mac_ratio_is_measured_only_with_enough_runs():
    runs = [{"kind": "k", "node": n, "s": s, "est": None} for n, s in [("dingo", 100)] * 3 + [(macsave.MAC, 50)] * 3]
    assert macsave.ratios(runs) == {("k", "dingo"): 0.5, ("k", macsave.MAC): 1.0}
    assert macsave.ratios(runs[:-1]) == {}
    sized = [{"kind": "k", "node": n, "s": s * e, "est": e} for n, s in [("dingo", 2), (macsave.MAC, 1)] for e in (10, 20, 90)]
    assert macsave.ratios(sized)[("k", "dingo")] == 0.5
    speeds = {"dingo": 1.0, macsave.MAC: 2.0}
    assert macsave.mac_run(job("a", 0, 100), {("k", "dingo"): 0.8}, speeds) == (80, "measured")
    assert macsave.mac_run(job("a", 0, 100), {}, speeds) == (50, "estimated")
    assert macsave.mac_run(job("a", 0, 100, cores=20), {}, speeds)[0] == 100          # only 10 cores there
    assert macsave.mac_run(job("a", 0, 100, heat_speed=0.5), {}, speeds)[0] == 25
    assert macsave.mac_run(job("a", 0, 100, node=macsave.MAC), {}, speeds) == (100, "ran there")


def test_waiting_saved_counts_overlap_once_and_queueing_against_the_cluster():
    noon = time.mktime((2026, 12, 20, 12, 0, 0, 0, 0, -1))
    speeds = {"dingo": 1.0, macsave.MAC: 1.0}
    # four 10-core hours at once: an hour on four laptops, four hours one after another on the Mac
    jobs, table = macsave.compute([job(str(i), noon, 3600, cores=10) for i in range(4)], [], speeds, noon + DAY)
    assert [j["mac_finish"] - noon for j in jobs] == [3600, 7200, 10800, 14400]
    day = {r[1]: r for r in table}[macsave.ALL]
    assert day[2:7] == (4, pytest.approx(1), pytest.approx(4), pytest.approx(3), pytest.approx(40))
    # one that queued and copied files for an hour first: the Mac would have been quicker
    _, table = macsave.compute([job("q", noon, 3600, start=noon + 3600)], [], speeds, noon + DAY)
    assert table[0][5] == pytest.approx(-1)
    # too big for the Mac: claims nothing
    assert macsave.compute([job("m", noon, 10, peak_mb=60000)], [], speeds, noon + DAY) == ([], [])


def test_mac_memory_and_midnight():
    a, b = [{**job(x, 0, 100), "mac_run_s": 100, "cores": 1, "mem": 20 * 1024} for x in "ab"]
    macsave.play([a, b])
    assert (a["mac_start"], b["mac_start"]) == (0, 100)
    late = time.mktime((2026, 12, 20, 23, 0, 0, 0, 0, -1))
    d = macsave.by_day([(late, late + 7200), (late + 60, late + 90)], late + DAY)
    assert d == {"2026-12-20": pytest.approx(1), "2026-12-21": pytest.approx(1)}


# ------------------------------------------------------------------ backup
@pytest.mark.skipif(not shutil.which("rsync"), reason="needs rsync")
def test_backup_sends_changes_checks_them_and_restores(tmp_path, store):
    (store_dir := store.dir)
    pq = lambda name, data: (open(f"{store.pq}/{name}", "wb").write(data), store.db().execute(
        "INSERT INTO files(path, dataset, month, rows, bytes, sha256, final) VALUES (?, 'load', '2026-11', 1, ?, ?, 1)",
        (name, len(data), M.sha256(f"{store.pq}/{name}"))))
    pq("load-2026-11.parquet", os.urandom(50000))
    fill(store, int(time.time()) - 5000, 1, 50)
    sent = []
    b = metricsbackup.Backup(str(tmp_path / "bk"), store_dir, run=lambda cmd: (sent.append(cmd[-2]), metricsbackup.run(cmd))[1])
    with pytest.raises((OSError, subprocess.CalledProcessError)):
        b.pull()                                                # no snapshot yet
    first = os.path.basename(store.snapshot())
    assert b.pull()["new"] and b.stamps() == [first]
    assert not b.pull()["new"]
    time.sleep(1.1)
    store.ingest("koala", batch([[1, time.time(), {"temp_c": 61}]], "koala"))
    pq("load-2026-12.parquet", os.urandom(1000))
    second = os.path.basename(store.snapshot())
    sent.clear()
    assert b.pull()["files"] == 3
    assert [s.rsplit("/", 1)[1] for s in sent if s.endswith(".parquet")] == ["load-2026-12.parquet"]       # the old one wasn't sent again
    out = tmp_path / "restored"
    b.restore(str(out))
    r = M.Store(str(out))
    assert r.check() == [] and count(r) == 51
    b.restore(str(tmp_path / "older"), first)
    assert count(M.Store(str(tmp_path / "older"))) == 50
    # damage is noticed, on the way in and on the way out
    with open(f"{b.dest}/parquet/load-2026-11.parquet", "r+b") as f:
        f.write(b"zzzz")
    with pytest.raises(OSError):
        b.restore(str(tmp_path / "bad"), second)
    time.sleep(1.1)
    store.snapshot()
    b.pull()                                                    # the next pull repairs it
    b.restore(str(tmp_path / "good"))


def test_backup_generations(tmp_path):
    b = metricsbackup.Backup(str(tmp_path), "x")
    stamps = [time.strftime("%Y%m%d-000000", time.gmtime(1.79e9 + d * DAY)) for d in range(100)]
    for s in stamps:
        (tmp_path / s).mkdir()
        (tmp_path / s / "manifest.json").write_text(json.dumps({"files": [{"path": f"d-{s[:6]}.parquet"}]}))
        (tmp_path / "parquet" / f"d-{s[:6]}.parquet").write_text("")
    (tmp_path / "parquet" / "superseded.parquet").write_text("")
    b.prune()
    kept = b.stamps()
    assert kept[-14:] == stamps[-14:] and len({s[:6] for s in kept}) == len({s[:6] for s in stamps}) and len(kept) < 20
    assert not (tmp_path / "parquet" / "superseded.parquet").exists()


# ------------------------------------------------------------------ API and speed tests
@pytest.fixture
def api(store):
    a = metricsapi.Api(("127.0.0.1", 0), store, {"dingo": "127.0.0.1"}, ["dingo", "koala"])
    threading.Thread(target=a.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{a.server_address[1]}"
    a.shutdown()
    a.server_close()


def call(url, data=None):
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30) as r:
        return r.read().decode()


def test_api_takes_readings_only_from_the_laptop_itself(api, store):
    assert json.loads(call(api + "/ingest/dingo", batch([[1, time.time(), {"temp_c": 50}]])))["stored"] == 1
    with pytest.raises(urllib.error.HTTPError) as e:
        call(api + "/ingest/koala", batch([[1, time.time(), {}]], "koala"))
    assert e.value.code == 403
    call(api + "/backup-ok", json.dumps({"snapshot": "s", "files": 2, "bytes": 9}).encode())
    assert store.status()["last_backup"]
    assert "readings: one row" in call(api + "/docs") and "time_saved" in call(api + "/q") and "<title>" in call(api + "/")


@needs_duckdb
def test_api_answers_and_the_mcp_tools_use_it(api, store):
    from lb import clusterview as cv
    fill(store, int(time.time()) - 1000, 1, 5)
    assert json.loads(call(api + "/sql", b"SELECT count(*) AS n FROM readings"))["rows"] == [[5]]
    assert call(api + "/sql?format=csv&q=SELECT+1+AS+a").split() == ["a", "1"]
    assert json.loads(call(api + "/q/overview?days=1"))["rows"][0][0] == "dingo"
    with pytest.raises(urllib.error.HTTPError) as e:
        call(api + "/sql", b"DROP TABLE readings")
    assert e.value.code == 400
    fake = mock.Mock(nomad=mock.Mock(addr="http://127.0.0.1:4646"))
    real = urllib.request.Request
    with mock.patch("urllib.request.Request", lambda u, **k: real(u.replace("http://127.0.0.1:7493", api), **k)):
        assert cv.call_tool(fake, "measurements_sql", {"sql": "SELECT 7 AS x"})["rows"] == [[7]]
        assert "error" in cv.call_tool(fake, "measurements_sql", {"sql": "DROP TABLE x"})
        assert cv.call_tool(fake, "measurements_report", {"name": "overview", "days": 1})["title"]


def quiet(store, node, now, cpu=2):
    store.ingest(node, batch([[int(now) * 10 + i, now - 200 + i * 15, {"cpu_pct": cpu, "net_rx_mb": 0.1, "net_tx_mb": 0.1}] for i in range(13)], node))


def test_speed_tests_are_rare_and_only_when_both_ends_are_quiet(store):
    now, homes = time.time(), ["dingo", "koala"]
    assert metricsapi.next_test(store, "deb", homes, now) is None            # not a home laptop: never
    quiet(store, "dingo", now)
    quiet(store, "koala", now, cpu=80)
    got = metricsapi.next_test(store, "dingo", homes, now)
    assert got and got["kind"] != "net"
    assert metricsapi.next_test(store, "dingo", homes, now + 60) is None     # one at a time
    quiet(store, "dingo", now + 2000)
    store.db().execute("INSERT INTO jobs(id, state, node) VALUES ('j', 'running', 'dingo')")
    assert metricsapi.next_test(store, "dingo", homes, now + 2000) is None   # a job is running
    store.db().execute("DELETE FROM jobs")
    store.db().executemany("INSERT INTO speed_tests VALUES (?,?,?,?,?,?,?)", [
        (now, "dingo", "disk_write", "", 1, "MB/s", 1), (now, "dingo", "internet", "", 1, "MB/s", 1)])
    assert metricsapi.next_test(store, "dingo", homes, now + 2000) is None   # all done this week; koala is busy
    quiet(store, "koala", now + 2000)
    store.db().execute("DELETE FROM readings WHERE node='koala' AND cpu_pct=80")
    assert metricsapi.next_test(store, "dingo", homes, now + 2000) == {"kind": "net", "peer": "koala"}


def test_no_speed_test_on_a_hotspot_or_a_busy_laptop(tmp_path):
    laptop(tmp_path)
    c = collect.Collector(str(tmp_path), run=lambda *a: "")
    idle = {"on_ac": 1, "cpu_pct": 3, "net_rx_mb": 0, "net_tx_mb": 0}
    with mock.patch.dict(os.environ, LB_HOME_ROUTER="10.0.20.1"):
        assert collect.test_allowed(c, idle)
        assert not collect.test_allowed(c, {**idle, "cpu_pct": 60}) and not collect.test_allowed(c, {**idle, "on_ac": 0})
        put(tmp_path, {"proc/net/route": "Iface Destination Gateway Flags\nwlo1 00000000 010A14AC 0003\n"})      # 172.20.10.1, an iPhone
        assert not collect.test_allowed(c, idle)
    with mock.patch.dict(os.environ, LB_HOME_ROUTER=""):
        assert not collect.test_allowed(c, idle)


def test_speed_test_between_two_ends_and_its_result_arrives_once(store, tmp_path):
    with mock.patch.dict(os.environ, LB_PEERS="koala=127.0.0.1"), mock.patch.object(collect, "TEST_PORT", 17494):
        threading.Thread(target=collect.answer_tests, args=("127.0.0.1",), daemon=True).start()
        time.sleep(0.2)
        res = collect.run_test({"kind": "net", "peer": "koala"}, str(tmp_path))
        assert res[0][1:3] == ["net", "koala"] and res[0][4] >= collect.NET_BYTES
        assert collect.run_test({"kind": "net", "peer": "stranger"}, str(tmp_path)) == []
    data = batch([[1, time.time(), {}]], tests=res + [[1, "evil", "x", 1, 1], ["x"]])
    store.ingest("dingo", data)
    store.ingest("dingo", data)
    assert [tuple(r)[1:4] for r in store.db().execute("SELECT * FROM speed_tests")] == [("dingo", "net", "koala")]
