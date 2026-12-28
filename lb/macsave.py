"""Time saved for Fred's Mac: what the cluster's jobs would have meant on the Mac alone.

For each finished job (no BOINC, no GPU jobs, nothing over the Mac's memory):
  1. full-speed run   F = run_s x heat_speed                        (heat_speed: 1 unless held cool)
  2. run on the Mac   M = F x k x max(1, cores used / Mac cores)
       k measured:   median time on the Mac / median time on that laptop, same kind of job, 3 or
                     more good runs on each (per --est second where jobs have one)
       k estimated:  the laptop's speed score / the Mac's (the Mac's own score is a guess until
                     its benchmark has run)
  3. Mac CPU hours avoided = M x min(cores used, Mac cores); 0 for jobs that ran on the Mac
  4. waiting: play all the jobs on one Mac, in the order they were submitted, each starting when
     its cores and memory are free. Nothing is copied there, so no transfer time.
       waiting on the cluster in a day = hours with a job submitted and not finished yet
                                         (so queueing and file transfer count against the cluster)
       waiting on the Mac              = the same, in the played-out version
       waiting saved                   = the second minus the first (it can be negative)
Hours in which several jobs wait count once: a day can't save more than 24 h. Waiting and CPU
hours measure different things and are never added. It assumes the same jobs would have been
submitted at the same times, and that the Mac would have given them all its cores.
"""
from __future__ import annotations

import heapq
import statistics
import time

MAC = "freds-macbook-pro"
MAC_CORES, MAC_MEM_MB = 10, 28 * 1024       # M5, 32 GB less 4 for macOS
MIN_RUNS = 3
ALL = "*all*"


def ratios(runs: list[dict]) -> dict[tuple[str, str], float]:
    """(kind, laptop) -> Mac time / laptop time, where both have MIN_RUNS good runs.
    runs: {kind, node, s (full-speed seconds), est}."""
    by: dict[tuple[str, str], list[float]] = {}
    sized = {}
    for r in runs:          # one unit per kind: only per est-second if every run has an estimate
        sized[r["kind"]] = sized.get(r["kind"], True) and bool(r["est"])
    for r in runs:
        by.setdefault((r["kind"], r["node"]), []).append(r["s"] / (r["est"] if sized[r["kind"]] else 1))
    med = {k: statistics.median(v) for k, v in by.items() if len(v) >= MIN_RUNS}
    return {(kind, n): med[(kind, MAC)] / m for (kind, n), m in med.items() if (kind, MAC) in med and m > 0}


def mac_run(job: dict, k: dict, speeds: dict[str, float], cores: int = MAC_CORES) -> tuple[float, str]:
    full = job["run_s"] * (job.get("heat_speed") or 1)
    if job["node"] == MAC:
        return full, "ran there"
    ratio, basis = k.get((job["kind"], job["node"])), "measured"
    if ratio is None:
        ratio, basis = speeds.get(job["node"], 1.0) / speeds.get(MAC, 1.6), "estimated"
    return full * ratio * max(1.0, (job["cores"] or 1) / cores), basis


def play(jobs: list[dict], cores: int = MAC_CORES, mem: float = MAC_MEM_MB) -> None:
    """First come, first served on one machine: sets mac_start and mac_finish."""
    free_c, free_m, t, running = float(cores), float(mem), 0.0, []
    for j in sorted(jobs, key=lambda j: j["submitted"]):
        c, m = min(max(j["cores"] or 1, 0.1), cores), min(j["mem"] or 0, mem)
        t = max(t, j["submitted"])
        while running and (running[0][0] <= t or free_c < c - 1e-9 or free_m < m):
            end, rc, rm = heapq.heappop(running)
            t, free_c, free_m = max(t, end), free_c + rc, free_m + rm
        j["mac_start"], j["mac_finish"] = t, t + j["mac_run_s"]
        free_c, free_m = free_c - c, free_m - m
        heapq.heappush(running, (j["mac_finish"], c, m))


def union(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[list[float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        elif b > a:
            out.append([a, b])
    return [(a, b) for a, b in out]


def by_day(spans: list[tuple[float, float]], until: float) -> dict[str, float]:
    """Hours of a set of spans in each local day, nothing after `until`."""
    out: dict[str, float] = {}
    for a, b in union(spans):
        b = min(b, until)
        while a < b:
            d = time.localtime(a)
            midnight = time.mktime((d.tm_year, d.tm_mon, d.tm_mday + 1, 0, 0, 0, 0, 0, -1))
            e = min(b, midnight)
            day = time.strftime("%Y-%m-%d", d)
            out[day] = out.get(day, 0) + (e - a) / 3600
            a = e
    return out


def days(jobs: list[dict], now: float) -> list[tuple]:
    out = []
    for project in [ALL, *sorted({j["owner"] or "?" for j in jobs})]:
        js = [j for j in jobs if project == ALL or (j["owner"] or "?") == project]
        real = by_day([(j["submitted"], j["finished"]) for j in js], now)
        mac = by_day([(j["submitted"], j["mac_finish"]) for j in js], now)
        per: dict[str, list] = {}
        for j in js:
            per.setdefault(time.strftime("%Y-%m-%d", time.localtime(j["submitted"])), []).append(j)
        for day in sorted(set(real) | set(mac) | set(per)):
            p = per.get(day, [])
            r, m = real.get(day, 0.0), mac.get(day, 0.0)
            out.append((day, project, len(p), r, m, m - r, sum(j["mac_cpu_h"] for j in p),
                        100 * sum(j["basis"] != "estimated" for j in p) / len(p) if p else None))
    return out


def compute(rows: list[dict], runs: list[dict], speeds: dict[str, float], now: float) -> tuple[list[dict], list[tuple]]:
    k, jobs = ratios(runs), []
    for r in rows:
        j = {**r, "cores": r["cores_used"] or max(1.0, (r["cpu"] or 1000) / 1000), "mem": r["peak_mb"] or r["mem"] or 0}
        if j["mem"] > MAC_MEM_MB:
            continue            # couldn't run on the Mac at all: claims nothing
        j["mac_run_s"], j["basis"] = mac_run(j, k, speeds)
        j["mac_cpu_h"] = 0.0 if j["node"] == MAC else j["mac_run_s"] * min(j["cores"], MAC_CORES) / 3600
        jobs.append(j)
    play(jobs)
    return jobs, days(jobs, now)


def update(store, bench: str | None = None) -> dict:
    """Recompute both tables from all jobs (seconds, even for 100,000 jobs)."""
    from lb import sched
    c = store.db()
    speeds = sched.load_speeds(bench, [])
    rows = [dict(r) for r in c.execute(
        "SELECT id, kind, owner, node, submitted, started, finished, run_s, heat_speed, cores_used, cpu, peak_mb, mem FROM jobs "
        "WHERE state='done' AND COALESCE(filler, 0)=0 AND COALESCE(gpu, 0)=0 AND run_s > 0 AND finished IS NOT NULL AND node IS NOT NULL")]
    runs = [dict(r) for r in c.execute(
        "SELECT r.kind, r.node, r.learned_s AS s, j.est_s AS est FROM runs r LEFT JOIN jobs j ON j.id = r.job "
        "WHERE r.exit_code = 0 AND r.learned_s > 1 AND COALESCE(j.filler, 0) = 0")]
    jobs, table = compute(rows, runs, speeds, time.time())
    with store.tx() as t:
        t.execute("DELETE FROM mac_jobs")
        t.executemany("INSERT INTO mac_jobs VALUES (?,?,?,?,?,?)", [(j["id"], j["mac_run_s"], j["basis"], j["mac_cpu_h"], j["mac_start"], j["mac_finish"]) for j in jobs])
        t.execute("DELETE FROM mac_days")
        t.executemany("INSERT INTO mac_days VALUES (?,?,?,?,?,?,?,?)", table)
        t.execute("DELETE FROM speeds")
        t.executemany("INSERT INTO speeds VALUES (?,?,?)", [(n, s, None) for n, s in speeds.items()])
    return {"jobs": len(jobs), "skipped": len(rows) - len(jobs)}
