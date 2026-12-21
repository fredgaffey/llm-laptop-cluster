"""lb-sched: the hub's job queue and earliest-finish-time placement.

Agents enqueue jobs here; they never pick machines. Every few seconds the
scheduler walks the queue (highest priority, then oldest) and, for each job,
estimates on every eligible laptop

    finish = wait + transfer + run

  wait      until enough CPU/RAM is free there (from jobs already running)
  transfer  bytes the job needs that the laptop doesn't have / bandwidth
  run       learned per (kind, laptop); else scaled from other laptops by
            benchmark speed; else the job's --est hint; else a default

and pins the job to the laptop with the earliest finish (a Nomad constraint on
the node name). If that laptop is busy the job waits for it (it is still the
fastest way to finish) and holds a reservation; smaller jobs may use the gap
only if they finish before the reservation starts (EASY backfilling). Nomad
still runs, restarts and isolates the work.

This file has two halves: the pure model (estimates and the planning pass,
unit-tested) and the service (SQLite queue, Nomad polling, HTTP API).
"""
from __future__ import annotations

import dataclasses
import glob
import json
import os
import re
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_RUN_S = 600.0          # a job with no hint and no history
DEFAULT_BW = 30e6              # bytes/s to a laptop on Wi-Fi (learned later)
EWMA = 0.3                     # weight of the newest run in the history average
CPU_PER_CORE = 1000            # a job's Nomad "cpu" MHz that counts as one core
OVERRUN_S = 60.0               # a running job past its estimate: assume it ends this much later


# ------------------------------------------------------------------ model
@dataclasses.dataclass
class Node:
    name: str
    cpu_free: int              # Nomad CPU shares (MHz) free now
    mem_free: int              # MB free now
    cpu_total: int
    mem_total: int
    cores: int = 0             # real cores (Nomad TotalCpuCores); 0 = cpu_total / CPU_PER_CORE
    speed: float = 1.0         # benchmark speed, fleet median = 1.0
    bw: float = DEFAULT_BW     # bytes/s into this laptop
    accepts: str = "any"       # battery rule (Nomad meta.accepts)
    gpu: bool = False
    idle_frac: float = 1.0     # share of the CPU not used by anything (incl. non-Nomad)
    # (end_time, cpu, mem) of what is running or pinned here, for the wait estimate
    running: list[tuple[float, int, int]] = dataclasses.field(default_factory=list)
    cached: set[str] = dataclasses.field(default_factory=set)   # dependency keys held here
    # (start, end, cpu, mem) of queued jobs booked to start here later
    held: list[tuple[float, float, int, int]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Job:
    id: str
    kind: str
    cpu: int = 1000
    mem: int = 1024
    gpu: bool = False
    priority: int = 0
    submitted: float = 0.0
    est_s: float | None = None             # hint: seconds on a speed-1.0 laptop
    origin: str = ""
    battery_ok: bool = False
    inputs: dict[str, int] = dataclasses.field(default_factory=dict)   # path -> bytes
    input_nodes: dict[str, set[str]] = dataclasses.field(default_factory=dict)  # path -> nodes with it
    needs: dict[str, int] = dataclasses.field(default_factory=dict)    # cache key -> bytes
    avoid: set[str] = dataclasses.field(default_factory=set)   # laptops it already failed on


def eligible(job: Job, node: Node) -> bool:
    if job.cpu > node.cpu_total or job.mem > node.mem_total:
        return False
    if job.gpu and not node.gpu:
        return False
    if node.name in job.avoid:
        return False
    if node.accepts not in ("any", job.origin) and not job.battery_ok:
        return False
    return True


def missing_bytes(job: Job, node: Node) -> int:
    b = sum(size for path, size in job.inputs.items()
            if node.name not in job.input_nodes.get(path, set()))
    b += sum(size for key, size in job.needs.items() if key not in node.cached)
    return b


def transfer_s(job: Job, node: Node) -> float:
    return missing_bytes(job, node) / max(node.bw, 1.0)


class History:
    """Run times per (kind, node), as an EWMA of seconds, plus run counts."""

    def __init__(self, rows: dict[tuple[str, str], float] | None = None):
        self.rows = dict(rows or {})

    def add(self, kind: str, node: str, run_s: float) -> None:
        old = self.rows.get((kind, node))
        self.rows[(kind, node)] = run_s if old is None else (1 - EWMA) * old + EWMA * run_s

    def get(self, kind: str, node: str) -> float | None:
        return self.rows.get((kind, node))

    def others(self, kind: str) -> list[tuple[str, float]]:
        return [(n, s) for (k, n), s in self.rows.items() if k == kind]


def run_s(job: Job, node: Node, hist: History, speeds: dict[str, float]) -> float:
    """Estimated seconds for job on node, before slowdown from other load."""
    own = hist.get(job.kind, node.name)
    if own is not None:
        base = own
    else:
        seen = hist.others(job.kind)
        if seen:
            # normalise each seen run to speed 1.0, average, then scale to this node
            norm = [s * speeds.get(n, 1.0) for n, s in seen]
            base = sum(norm) / len(norm) / node.speed
        elif job.est_s is not None:
            base = job.est_s / node.speed
        else:
            base = DEFAULT_RUN_S / node.speed
    # Work Nomad can't see (an SSH job, another agent) slows this one down.
    # Nomad's cpu MHz differ a lot per laptop (emu: 6 cores = 14250 MHz), so
    # count real cores on the node side.
    cores = max(job.cpu / CPU_PER_CORE, 1.0)
    total_cores = max(node.cores or node.cpu_total / CPU_PER_CORE, 1.0)
    idle_cores = node.idle_frac * total_cores
    share = max(min(idle_cores / cores, 1.0), 0.25)
    return base / share


def free_at(node: Node, t: float) -> tuple[int, int]:
    """CPU and RAM free on node at time t: what is free now, plus what running
    jobs release by t, minus held (booked) jobs running at t."""
    cpu, mem = node.cpu_free, node.mem_free
    for end, c, m in node.running:
        if end <= t:
            cpu += c
            mem += m
    for start, end, c, m in node.held:
        if start <= t < end:
            cpu -= c
            mem -= m
    return cpu, mem


def wait_s(job: Job, node: Node, now: float, dur: float) -> float:
    """Seconds until job can start on node and run `dur` seconds without
    colliding with a booked job: the earliest t at which it fits, checked at t
    and at every booking that starts during [t, t + dur)."""
    times = sorted({now, *(e for e, _, _ in node.running if e > now),
                    *(e for _, e, _, _ in node.held if e > now)})
    for t in times:
        checks = [t] + [s for s, _, _, _ in node.held if t < s < t + dur]
        if all(job.cpu <= c and job.mem <= m for c, m in (free_at(node, x) for x in checks)):
            return t - now
    return float("inf")


@dataclasses.dataclass
class Estimate:
    node: str
    wait: float
    transfer: float
    run: float

    @property
    def finish(self) -> float:
        return self.wait + self.transfer + self.run


def estimates(job: Job, nodes: list[Node], hist: History, now: float,
              speeds: dict[str, float] | None = None) -> list[Estimate]:
    # speeds of every laptop, including ones that are down now: history from a
    # laptop not in `nodes` must still be normalised by its own speed.
    speeds = {**(speeds or {}), **{n.name: n.speed for n in nodes}}
    out = []
    for n in nodes:
        if eligible(job, n):
            tr, rn = transfer_s(job, n), run_s(job, n, hist, speeds)
            out.append(Estimate(n.name, wait_s(job, n, now, tr + rn), tr, rn))
    out.sort(key=lambda e: (e.finish, e.node))
    return out


@dataclasses.dataclass
class Decision:
    job: str
    node: str | None           # None: wait (held for `held_for`, or nowhere fits)
    est: Estimate | None
    held_for: str | None = None
    options: list[Estimate] = dataclasses.field(default_factory=list)   # every eligible laptop


def plan(queue: list[Job], nodes: list[Node], hist: History, now: float,
         speeds: dict[str, float] | None = None) -> list[Decision]:
    """One scheduling pass. Returns a decision per queued job, highest priority
    first, then oldest.

    Each job goes to the laptop where it would finish earliest. If that laptop
    is free now, the job is dispatched; if not, the job waits for it and is
    booked there, so later (lower-priority) jobs only use that laptop if they
    finish before the booking starts or fit beside it (backfill).
    """
    # Work on copies. A running job already past its estimated end still holds
    # its CPU/RAM: assume it ends a little later, not "now" (which would count
    # its resources as free twice).
    nodes = [dataclasses.replace(
        n, running=[(max(e, now + OVERRUN_S) if e <= now else e, c, m) for e, c, m in n.running],
        held=list(n.held), cached=set(n.cached)) for n in nodes]
    by_name = {n.name: n for n in nodes}
    out = []
    for job in sorted(queue, key=lambda j: (-j.priority, j.submitted, j.id)):
        ests = estimates(job, nodes, hist, now, speeds)
        if not ests or ests[0].finish == float("inf"):
            out.append(Decision(job.id, None, ests[0] if ests else None, options=ests))
            continue
        best = ests[0]
        n = by_name[best.node]
        dur = best.transfer + best.run
        if best.wait == 0.0:
            n.cpu_free -= job.cpu
            n.mem_free -= job.mem
            n.running.append((now + dur, job.cpu, job.mem))
            n.cached |= set(job.needs)
            out.append(Decision(job.id, best.node, best, options=ests))
        else:
            start = now + best.wait
            n.held.append((start, start + dur, job.cpu, job.mem))
            out.append(Decision(job.id, None, best, held_for=best.node, options=ests))
    return out


# ------------------------------------------------------------- speed table
def load_speeds(bench_dir: str | None = None) -> dict[str, float]:
    """Speed per laptop from bench/results-*/, fleet median = 1.0.

    Each laptop's newest finished run counts (a results folder may hold only
    the laptop just added); a run without "done 1" is used only if that laptop
    has nothing finished.

    Uses the sustained all-core rate per core (the last half of the 30 s
    windows, after any thermal throttling) blended with single-core: most agent
    jobs use one to a few cores, so per-core speed is what decides how fast one
    runs.
    """
    dirs = sorted(glob.glob(os.path.join(bench_dir or os.path.join(REPO, "bench"), "results-*")))
    raw: dict[str, tuple[bool, float]] = {}
    for d in dirs:                        # oldest first: newer runs override
        for f in sorted(glob.glob(os.path.join(d, "*.txt"))):
            kv, windows, done = {}, [], False
            for line in open(f):
                parts = line.split()
                if not parts:
                    continue
                if parts[0].startswith("all_w"):
                    m = re.search(r"gbs=([\d.]+)", line)
                    if m:
                        windows.append(float(m.group(1)))
                elif parts[0] == "done":
                    done = True
                elif len(parts) >= 2:
                    kv[parts[0]] = parts[1]
            try:
                one = float(kv["cpu1_gbs"])
                n = int(kv["nproc"])
            except (KeyError, ValueError):
                continue
            tail = windows[len(windows) // 2:] or windows
            per_core = (sum(tail) / len(tail) / n) if tail else one
            host = kv.get("host", os.path.basename(f)[:-4])
            if done or not raw.get(host, (False, 0))[0]:
                raw[host] = (done, (one * per_core) ** 0.5)
    if not raw:
        return {}
    vals = sorted(v for _, v in raw.values())
    median = vals[len(vals) // 2]
    return {k: round(v / median, 3) for k, (_, v) in raw.items()}


# =================================================================== service
# Everything below talks to Nomad and SQLite. The model above stays pure.
import argparse                 # noqa: E402
import datetime as _dt          # noqa: E402
import hashlib                  # noqa: E402
import http.server              # noqa: E402
import secrets                  # noqa: E402
import sqlite3                  # noqa: E402
import sys                      # noqa: E402
import threading                # noqa: E402
import urllib.error             # noqa: E402
import urllib.parse             # noqa: E402
import urllib.request           # noqa: E402

PORT = 7490
LOOP_S = 5.0
FOREIGN_END_S = 600.0          # a Nomad job we didn't place: assume it ends in this long
PENDING_TIMEOUT_S = 180.0      # sent to Nomad but not placed by then: take it back, try elsewhere
MAX_ATTEMPTS = 2               # first try + one retry on a different laptop
TAIL_BYTES = 4000
NOMAD_PREFIX = "lbs-"          # every Nomad job this service creates; it only ever purges these
ACTIVE = ("queued", "dispatched", "running")
FINAL = ("done", "failed", "cancelled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, name TEXT, kind TEXT, state TEXT, priority INT, submitted REAL,
  cpu INT, mem INT, gpu INT, est_s REAL, origin TEXT, battery_ok INT, submitter TEXT,
  command TEXT, inputs TEXT, input_nodes TEXT, needs TEXT,
  node TEXT, nomad_id TEXT, alloc_id TEXT, attempts INT DEFAULT 0, tried TEXT DEFAULT '[]',
  dispatched REAL, started REAL, finished REAL, run_s REAL, exit_code INT,
  estimate TEXT, estimates TEXT, held_for TEXT, error TEXT,
  stdout_tail TEXT, stderr_tail TEXT, updated REAL);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE TABLE IF NOT EXISTS history(
  kind TEXT, node TEXT, run_s REAL, n INT, updated REAL, PRIMARY KEY(kind, node));
CREATE TABLE IF NOT EXISTS runs(
  job TEXT, attempt INT, kind TEXT, node TEXT, started REAL, finished REAL, wall_s REAL,
  learned_s REAL, exit_code INT, est_run REAL, est_transfer REAL);
CREATE TABLE IF NOT EXISTS cache(
  node TEXT, key TEXT, bytes INT, updated REAL, PRIMARY KEY(node, key));
"""


def log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def nomad_time(s: str | None) -> float | None:
    """Nomad's RFC 3339 with nanoseconds -> epoch seconds (py3.10-safe)."""
    if not s or s.startswith("0001-"):
        return None
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", s)
    if not m:
        return None
    frac = float(m.group(2) or 0)
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    return _dt.datetime.fromisoformat(m.group(1) + tz).timestamp() + frac


def learned_run(wall: float, est_transfer: float) -> float:
    """Compute time to learn from a finished run: wall time minus the estimated
    transfer (the job fetched its own missing data), never under half the wall
    time, so a wrong transfer guess can't teach a near-zero run time."""
    return max(wall - est_transfer, wall / 2)


def node_from_nomad(n: dict, detail: dict, allocs: list[dict], stats: dict | None,
                    now: float, ours: dict[str, float], speed: float,
                    cached: set[str]) -> Node:
    """Build a model Node from Nomad's view of one client.

    allocs: this node's allocations that hold resources (pending/running).
    ours: Nomad job id -> estimated end time, for jobs this service placed.
    stats: /v1/client/stats, for load Nomad can't see (SSH jobs, other agents).
    """
    res, rsv = n.get("NodeResources") or {}, n.get("ReservedResources") or {}
    cores = int((res.get("Cpu") or {}).get("TotalCpuCores") or 0)
    cpu_raw = int((res.get("Cpu") or {}).get("CpuShares") or 0)
    cpu_total = cpu_raw - int((rsv.get("Cpu") or {}).get("CpuShares") or 0)
    mem_total = int((res.get("Memory") or {}).get("MemoryMB") or 0) - int((rsv.get("Memory") or {}).get("MemoryMB") or 0)
    gpu = any((d.get("Type") == "gpu") for d in (res.get("Devices") or []))
    running, cpu_used, mem_used = [], 0, 0
    for a in allocs:
        c = m = 0
        for t in ((a.get("AllocatedResources") or {}).get("Tasks") or {}).values():
            c += int((t.get("Cpu") or {}).get("CpuShares") or 0)
            m += int((t.get("Memory") or {}).get("MemoryMB") or 0)
        cpu_used += c
        mem_used += m
        running.append((ours.get(a.get("JobID"), now + FOREIGN_END_S), c, m))
    idle = 1.0
    if stats and stats.get("CPU") and cores:
        idle_pct = sum(c.get("Idle", 100) for c in stats["CPU"]) / len(stats["CPU"])
        busy_cores = cores * (1 - idle_pct / 100)
        nomad_cores = cpu_used / (cpu_raw / cores) if cpu_raw else 0
        outside = max(0.0, busy_cores - nomad_cores)
        idle = max(0.0, min(1.0, 1 - outside / cores))
    return Node(name=n["Name"], cpu_free=cpu_total - cpu_used, mem_free=mem_total - mem_used,
                cpu_total=cpu_total, mem_total=mem_total, cores=cores, speed=speed,
                accepts=((detail or {}).get("Meta") or {}).get("accepts", "any"), gpu=gpu,
                idle_frac=round(idle, 3), running=running, cached=set(cached))


def job_from_row(r) -> Job:
    return Job(id=r["id"], kind=r["kind"], cpu=r["cpu"], mem=r["mem"], gpu=bool(r["gpu"]),
               priority=r["priority"], submitted=r["submitted"], est_s=r["est_s"],
               origin=r["origin"] or "", battery_ok=bool(r["battery_ok"]),
               inputs=json.loads(r["inputs"] or "{}"),
               input_nodes={k: set(v) for k, v in json.loads(r["input_nodes"] or "{}").items()},
               needs=json.loads(r["needs"] or "{}"))


def est_dict(e: Estimate | None) -> dict | None:
    if e is None:
        return None
    return {"node": e.node, "wait": round(e.wait, 1), "transfer": round(e.transfer, 1),
            "run": round(e.run, 1), "finish": round(e.finish, 1)}


def nomad_job(row, node: str, nomad_id: str) -> dict:
    """The Nomad batch job for one attempt: lb.submit's job, pinned to `node`.
    Nomad doesn't restart or reschedule it: a failure comes back here, and the
    retry goes to a different laptop."""
    from lb.submit import build_job
    inputs = list(json.loads(row["inputs"] or "{}"))
    job = build_job(name=row["name"], command=json.loads(row["command"]), origin=row["origin"] or "",
                    cpu=row["cpu"], mem=row["mem"], gpu=bool(row["gpu"]), inputs=inputs,
                    battery_ok=bool(row["battery_ok"]), job_id=nomad_id)
    j = job["Job"]
    j["Constraints"].append({"LTarget": "${node.unique.name}", "Operand": "=", "RTarget": node})
    j["Affinities"] = []
    j["Meta"].update({"lb_sched_id": row["id"], "lb_kind": row["kind"]})
    tg = j["TaskGroups"][0]
    tg["RestartPolicy"] = {"Attempts": 0, "Mode": "fail"}
    tg["ReschedulePolicy"] = {"Attempts": 0, "Unlimited": False}
    return job


class Scheduler:
    def __init__(self, db_path: str, nomad, bench_dir: str | None = None):
        self.db_path = db_path
        self.nomad = nomad
        self.speeds = load_speeds(bench_dir)
        self._local = threading.local()
        self.lock = threading.Lock()        # guards the snapshot below
        self.nodes: list[Node] = []
        self.node_info: dict[str, dict] = {}   # name -> {"id", "detail", "detail_at"}
        self.stats: dict[str, tuple[float, dict | None]] = {}
        with self.db() as c:
            c.executescript(SCHEMA)

    # ---------------------------------------------------------------- db
    def db(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=10000")
            self._local.c = c
        return c

    def update(self, job_id: str, where_states: tuple, **cols) -> bool:
        """Change a job only if it is still in one of where_states (the HTTP
        threads and the loop never overwrite each other's decisions)."""
        cols["updated"] = time.time()
        sets = ", ".join(f"{k}=?" for k in cols)
        q = f"UPDATE jobs SET {sets} WHERE id=? AND state IN ({','.join('?' * len(where_states))})"
        return self.db().execute(q, [*cols.values(), job_id, *where_states]).rowcount == 1

    def history(self) -> History:
        return History({(r["kind"], r["node"]): r["run_s"]
                        for r in self.db().execute("SELECT kind, node, run_s FROM history")})

    def learn(self, kind: str, node: str, run: float) -> None:
        c = self.db()
        r = c.execute("SELECT run_s, n FROM history WHERE kind=? AND node=?", (kind, node)).fetchone()
        h = History({(kind, node): r["run_s"]} if r else {})
        h.add(kind, node, run)
        c.execute("INSERT OR REPLACE INTO history VALUES (?,?,?,?,?)",
                  (kind, node, h.get(kind, node), (r["n"] if r else 0) + 1, time.time()))

    def cached(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for r in self.db().execute("SELECT node, key FROM cache"):
            out.setdefault(r["node"], set()).add(r["key"])
        return out

    # ---------------------------------------------------------------- jobs
    def enqueue(self, spec: dict, submitter: str) -> dict:
        cmd = spec.get("command")
        if isinstance(cmd, str):
            cmd = ["bash", "-c", cmd]
        if not (isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd)):
            raise ValueError("command: a non-empty list of strings")
        name = re.sub(r"[^a-z0-9-]", "-", str(spec.get("name") or os.path.basename(cmd[0])).lower())[:40] or "job"
        kind = str(spec.get("kind") or name)[:80]

        def num(key, default, lo, hi, cast=int):
            v = spec.get(key, default)
            if v is None:
                return None
            v = cast(v)
            if not lo <= v <= hi:
                raise ValueError(f"{key}: must be {lo}..{hi}")
            return v

        def sizes(key):
            d = spec.get(key) or {}
            if not isinstance(d, dict):
                raise ValueError(f"{key}: an object of name -> bytes")
            return {str(k): int(v) for k, v in d.items()}

        job_id = f"{name[:24].strip('-') or 'job'}-{secrets.token_hex(3)}"
        row = dict(id=job_id, name=name, kind=kind, state="queued",
                   priority=num("priority", 0, -100, 100), submitted=time.time(),
                   cpu=num("cpu", 1000, 100, 200000), mem=num("mem", 1024, 32, 1000000),
                   gpu=int(bool(spec.get("gpu"))), est_s=num("est_s", None, 0.1, 30 * 86400, float),
                   origin=str(spec.get("origin") or "")[:64], battery_ok=int(bool(spec.get("battery_ok"))),
                   submitter=submitter, command=json.dumps(cmd), inputs=json.dumps(sizes("inputs")),
                   input_nodes=json.dumps({str(k): sorted(map(str, v)) for k, v in (spec.get("input_nodes") or {}).items()}),
                   needs=json.dumps(sizes("needs")), updated=time.time())
        self.db().execute(f"INSERT INTO jobs ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                          list(row.values()))
        log("queued", job_id, "kind", kind, "prio", row["priority"], "by", submitter)
        with self.lock:
            nodes = list(self.nodes)
        ests = estimates(job_from_row(row), nodes, self.history(), time.time(), self.speeds) if nodes else []
        return {"id": job_id, "state": "queued", "estimates": [est_dict(e) for e in ests]}

    def cancel(self, job_id: str) -> dict | None:
        r = self.db().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if r is None:
            return None
        if r["state"] in FINAL:
            return {"id": job_id, "state": r["state"]}
        if self.update(job_id, ACTIVE, state="cancelled", finished=time.time()) and r["nomad_id"]:
            self.purge(r["nomad_id"])
        log("cancelled", job_id)
        return {"id": job_id, "state": "cancelled"}

    def purge(self, nomad_id: str) -> None:
        if not nomad_id.startswith(NOMAD_PREFIX):   # never touch other people's jobs
            return
        try:
            self.nomad.purge(nomad_id)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                log("purge", nomad_id, "failed:", e)
        except Exception as e:
            log("purge", nomad_id, "failed:", e)

    # ---------------------------------------------------------------- loop
    def step(self) -> None:
        now = time.time()
        self.track(now)
        nodes = self.snapshot(now)
        with self.lock:
            self.nodes = nodes
        rows = {r["id"]: r for r in self.db().execute("SELECT * FROM jobs WHERE state='queued'")}
        if not rows or not nodes:
            return
        queue = []
        for r in rows.values():
            j = job_from_row(r)
            tried = set(json.loads(r["tried"] or "[]"))
            # Avoid laptops it failed on, unless that leaves nowhere at all.
            if any(eligible(j, n) for n in nodes if n.name not in tried):
                j.avoid = tried
            queue.append(j)
        for d in plan(queue, nodes, self.history(), now, self.speeds):
            r = rows[d.job]
            opts = json.dumps([est_dict(e) for e in d.options])
            if d.node:
                self.dispatch(r, d, opts)
            else:
                self.update(d.job, ("queued",), estimate=json.dumps(est_dict(d.est)),
                            estimates=opts, held_for=d.held_for)

    def dispatch(self, r, d: Decision, opts: str) -> None:
        attempt = (r["attempts"] or 0) + 1
        nomad_id = f"{NOMAD_PREFIX}{r['id']}-{attempt}"
        try:
            res = self.nomad.submit(nomad_job(r, d.node, nomad_id))
        except Exception as e:
            log("dispatch", r["id"], "to", d.node, "failed:", e)
            return
        ok = self.update(r["id"], ("queued",), state="dispatched", node=d.node, nomad_id=nomad_id,
                         alloc_id=None, attempts=attempt, dispatched=time.time(), held_for=None,
                         estimate=json.dumps(est_dict(d.est)), estimates=opts)
        if not ok:      # cancelled while we were sending it
            self.purge(nomad_id)
            return
        log("dispatched", r["id"], "->", d.node, "eval", (res or {}).get("EvalID", "?")[:8],
            "est", est_dict(d.est))

    def snapshot(self, now: float) -> list[Node]:
        nomad = self.nomad
        raw = nomad._req("GET", "/v1/nodes?resources=true")
        allocs = nomad._req("GET", "/v1/allocations?resources=true&namespace=*") or []
        ours: dict[str, float] = {}
        mine_unplaced: dict[str, list[tuple[float, int, int]]] = {}
        alloc_jobs = {a["JobID"] for a in allocs}
        for r in self.db().execute("SELECT * FROM jobs WHERE state IN ('dispatched','running')"):
            est = json.loads(r["estimate"] or "null") or {}
            start = r["started"] or r["dispatched"] or now
            end = start + float(est.get("transfer", 0)) + float(est.get("run", DEFAULT_RUN_S))
            ours[r["nomad_id"]] = end
            if r["nomad_id"] not in alloc_jobs:     # sent, but Nomad hasn't made an alloc yet
                mine_unplaced.setdefault(r["node"], []).append((end, r["cpu"], r["mem"]))
        live = [a for a in allocs if a.get("DesiredStatus") == "run"
                and a.get("ClientStatus") in ("pending", "running")]
        cached = self.cached()
        out = []
        for n in raw:
            if n.get("Status") != "ready" or n.get("SchedulingEligibility") != "eligible" or n.get("Drain"):
                continue
            name = n["Name"]
            info = self.node_info.setdefault(name, {})
            if info.get("id") != n["ID"] or now - info.get("detail_at", 0) > 30:
                try:
                    info.update(id=n["ID"], detail=nomad._req("GET", f"/v1/node/{n['ID']}"), detail_at=now)
                except Exception as e:
                    log("node", name, e)
            st_at, st = self.stats.get(name, (0.0, None))
            if now - st_at > 15:
                try:
                    st = nomad._req("GET", f"/v1/client/stats?node_id={n['ID']}", timeout=5)
                except Exception:
                    st = None
                self.stats[name] = (now, st)
            node = node_from_nomad(n, info.get("detail") or {}, [a for a in live if a.get("NodeID") == n["ID"]],
                                   st, now, ours, self.speeds.get(name, 1.0), cached.get(name, set()))
            for end, c, m in mine_unplaced.get(name, []):
                node.cpu_free -= c
                node.mem_free -= m
                node.running.append((end, c, m))
            out.append(node)
        return out

    def logs(self, alloc_id: str, kind: str) -> str:
        try:
            b = self.nomad.raw("GET", f"/v1/client/fs/logs/{alloc_id}?task=main&type={kind}"
                               f"&origin=end&offset={TAIL_BYTES}&plain=true", timeout=10)
            return b.decode("utf-8", "replace")[-TAIL_BYTES:]
        except Exception as e:
            return f"(logs unavailable: {e})"

    def track(self, now: float) -> None:
        for r in self.db().execute("SELECT * FROM jobs WHERE state IN ('dispatched','running')").fetchall():
            try:
                allocs = self.nomad._req("GET", f"/v1/job/{urllib.parse.quote(r['nomad_id'], safe='')}/allocations")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    allocs = None
                else:
                    log("track", r["id"], e)
                    continue
            except Exception as e:
                log("track", r["id"], e)
                continue
            if allocs is None or (not allocs and r["state"] == "running"):
                self.finish(r, ok=False, error="Nomad job disappeared (purged by someone else?)", now=now)
                continue
            if not allocs:
                if now - (r["dispatched"] or now) > PENDING_TIMEOUT_S:
                    # Nomad couldn't place it there (resources taken meanwhile?): take it back.
                    self.purge(r["nomad_id"])
                    tried = sorted(set(json.loads(r["tried"] or "[]")) | {r["node"]})
                    self.update(r["id"], ("dispatched",), state="queued", attempts=(r["attempts"] or 1) - 1,
                                tried=json.dumps(tried), node=None, nomad_id=None)
                    log("unplaced", r["id"], "on", r["node"], "- requeued")
                continue
            a = max(allocs, key=lambda x: x.get("CreateIndex", 0))
            task = (a.get("TaskStates") or {}).get("main") or {}
            started = nomad_time(task.get("StartedAt"))
            cs = a.get("ClientStatus")
            if cs in ("pending", "running"):
                if r["state"] == "dispatched" and (started or cs == "running"):
                    self.update(r["id"], ("dispatched",), state="running", alloc_id=a["ID"],
                                started=started or now)
                elif not r["alloc_id"]:
                    self.update(r["id"], ACTIVE, alloc_id=a["ID"])
                continue
            if cs not in ("complete", "failed", "lost"):
                continue
            finished = nomad_time(task.get("FinishedAt")) or now
            code = None
            for ev in task.get("Events") or []:
                if ev.get("Type") == "Terminated":
                    code = int((ev.get("Details") or {}).get("exit_code", ev.get("ExitCode", 0)) or 0)
            ok = cs == "complete" and (code in (None, 0))
            self.finish(r, ok=ok, alloc=a, started=started, finished=finished, code=code, now=now,
                        error=None if ok else f"{cs}, exit {code}")

    def finish(self, r, ok: bool, now: float, alloc: dict | None = None, started: float | None = None,
               finished: float | None = None, code: int | None = None, error: str | None = None) -> None:
        out = err = None
        if alloc:
            out, err = self.logs(alloc["ID"], "stdout"), self.logs(alloc["ID"], "stderr")
        self.purge(r["nomad_id"])
        est = json.loads(r["estimate"] or "null") or {}
        wall = (finished - started) if (started and finished) else None
        if wall is not None:
            learned = learned_run(wall, float(est.get("transfer", 0)))
            self.db().execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (r["id"], r["attempts"], r["kind"], r["node"], started, finished, wall,
                               learned if ok else None, code, est.get("run"), est.get("transfer")))
            if ok:
                self.learn(r["kind"], r["node"], learned)
        if ok:
            for key, size in json.loads(r["needs"] or "{}").items():
                self.db().execute("INSERT OR REPLACE INTO cache VALUES (?,?,?,?)", (r["node"], key, size, now))
            self.update(r["id"], ("dispatched", "running"), state="done", exit_code=code or 0,
                        started=started, finished=finished, run_s=wall, stdout_tail=out, stderr_tail=err,
                        alloc_id=alloc["ID"] if alloc else r["alloc_id"])
            log("done", r["id"], "on", r["node"], f"{wall:.1f}s" if wall is not None else "", "est", est.get("run"))
            return
        tried = sorted(set(json.loads(r["tried"] or "[]")) | {r["node"]})
        if (r["attempts"] or 0) < MAX_ATTEMPTS:
            self.update(r["id"], ("dispatched", "running"), state="queued", tried=json.dumps(tried),
                        node=None, nomad_id=None, alloc_id=None, started=None, error=error,
                        stdout_tail=out, stderr_tail=err)
            log("failed", r["id"], "on", r["node"], error, "- retrying elsewhere")
        else:
            self.update(r["id"], ("dispatched", "running"), state="failed", tried=json.dumps(tried),
                        exit_code=code, started=started, finished=finished or now, run_s=wall,
                        error=f"{error}: {(err or '')[-500:]}", stdout_tail=out, stderr_tail=err)
            log("failed", r["id"], "on", r["node"], error, "- giving up")

    def run_forever(self) -> None:
        while True:
            t = time.time()
            try:
                self.step()
            except Exception as e:      # Nomad restarting, network blip: keep going
                log("step failed:", repr(e))
            time.sleep(max(0.5, LOOP_S - (time.time() - t)))

    # ---------------------------------------------------------------- views
    def job_view(self, r, full: bool = False) -> dict:
        d = dict(r)
        for k in ("command", "inputs", "input_nodes", "needs", "tried", "estimate", "estimates"):
            d[k] = json.loads(d[k]) if d.get(k) else None
        d["gpu"], d["battery_ok"] = bool(d["gpu"]), bool(d["battery_ok"])
        if not full:
            for k in ("stdout_tail", "stderr_tail", "estimates", "input_nodes", "inputs"):
                d.pop(k, None)
        elif d.get("alloc_id"):
            base = f"{self.nomad.addr}/v1/client/fs/logs/{d['alloc_id']}?task=main&plain=true&type="
            d["logs"] = {"stdout": base + "stdout", "stderr": base + "stderr",
                         "note": "live while running (send X-Nomad-Token); tails kept here once finished"}
        return d

    def nodes_view(self) -> list[dict]:
        with self.lock:
            nodes = list(self.nodes)
        mine: dict[str, list[str]] = {}
        held: dict[str, list[str]] = {}
        for r in self.db().execute("SELECT id, node, held_for, state FROM jobs WHERE state IN ('queued','dispatched','running')"):
            if r["node"] and r["state"] != "queued":
                mine.setdefault(r["node"], []).append(r["id"])
            if r["held_for"] and r["state"] == "queued":
                held.setdefault(r["held_for"], []).append(r["id"])
        return [{"name": n.name, "cores": n.cores, "cpu_free": n.cpu_free, "cpu_total": n.cpu_total,
                 "mem_free": n.mem_free, "mem_total": n.mem_total, "speed": n.speed,
                 "idle_frac": n.idle_frac, "accepts": n.accepts, "gpu": n.gpu,
                 "nomad_allocs": len(n.running), "jobs": mine.get(n.name, []),
                 "waiting_for_it": held.get(n.name, []), "cached": sorted(n.cached)} for n in nodes]


# ---------------------------------------------------------------- HTTP API
class Api(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, sched: Scheduler):
        super().__init__(addr, Handler)
        self.sched = sched
        self.tokens: dict[str, tuple[float, str]] = {}   # sha256(token) -> (expiry, name)
        self.tokens_lock = threading.Lock()

    def check_token(self, token: str) -> str | None:
        """Any valid Nomad ACL token may use the queue (the same tokens that
        may submit to Nomad). Checked with Nomad, cached for a minute by hash."""
        if not token or len(token) > 200:
            return None
        h = hashlib.sha256(token.encode()).hexdigest()
        with self.tokens_lock:
            hit = self.tokens.get(h)
        if hit and hit[0] > time.time():
            return hit[1]
        req = urllib.request.Request(self.sched.nomad.addr + "/v1/acl/token/self")
        req.add_header("X-Nomad-Token", token)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                info = json.loads(r.read())
        except Exception:
            return None
        name = info.get("Name") or info.get("AccessorID", "?")[:8]
        with self.tokens_lock:
            self.tokens[h] = (time.time() + 60, name)
        return name


class Handler(http.server.BaseHTTPRequestHandler):
    server: Api

    def log_message(self, fmt, *args):     # request line only; never headers (tokens)
        log("http", self.address_string(), fmt % args)

    def send(self, code: int, body) -> None:
        raw = (json.dumps(body, indent=1) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def authed(self) -> str | None:
        who = self.server.check_token(self.headers.get("X-Nomad-Token", ""))
        if who is None:
            self.send(401, {"error": "send a valid Nomad ACL token in X-Nomad-Token"})
        return who

    def route(self, method: str) -> None:
        url = urllib.parse.urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        if parts == ["health"]:
            return self.send(200, {"ok": True})
        who = self.authed()
        if who is None:
            return
        s = self.server.sched
        q = urllib.parse.parse_qs(url.query)
        try:
            if method == "POST" and parts == ["jobs"]:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 1_000_000:
                    return self.send(413, {"error": "too big"})
                return self.send(201, s.enqueue(json.loads(self.rfile.read(n) or b"{}"), who))
            if method == "GET" and parts == ["jobs"]:
                states = [x for v in q.get("state", []) for x in v.split(",")] or list(ACTIVE)
                if states == ["all"]:
                    states = list(ACTIVE + FINAL)
                limit = int(q.get("limit", ["200"])[0])
                rows = s.db().execute(
                    f"SELECT * FROM jobs WHERE state IN ({','.join('?' * len(states))}) "
                    "ORDER BY submitted DESC LIMIT ?", [*states, limit]).fetchall()
                return self.send(200, [s.job_view(r) for r in rows])
            if len(parts) == 2 and parts[0] == "jobs":
                if method == "GET":
                    r = s.db().execute("SELECT * FROM jobs WHERE id=?", (parts[1],)).fetchone()
                    return self.send(200, s.job_view(r, full=True)) if r else self.send(404, {"error": "no such job"})
                if method == "DELETE":
                    res = s.cancel(parts[1])
                    return self.send(200, res) if res else self.send(404, {"error": "no such job"})
            if method == "GET" and parts == ["nodes"]:
                return self.send(200, s.nodes_view())
            if method == "GET" and parts == ["history"]:
                rows = s.db().execute("SELECT * FROM history ORDER BY kind, node").fetchall()
                return self.send(200, [dict(r) for r in rows])
            return self.send(404, {"error": "unknown path"})
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            return self.send(400, {"error": str(e)})

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")


# ---------------------------------------------------------------- client
def sched_url() -> str:
    """LB_SCHED, else the Nomad server's address from inventory.ini on PORT."""
    if os.environ.get("LB_SCHED"):
        return os.environ["LB_SCHED"].rstrip("/")
    from lb.nomad import default_addr
    host = urllib.parse.urlparse(default_addr()).hostname
    return f"http://{host}:{PORT}"


def api(method: str, path: str, body: dict | None = None, timeout: float = 15):
    from lb.nomad import Nomad
    token = Nomad().token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(sched_url() + path, data=data, method=method)
    req.add_header("X-Nomad-Token", token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", "")
        except Exception:
            msg = ""
        raise SystemExit(f"lb-sched: {e.code} {msg or e.reason}")


def fmt_s(s) -> str:
    if s is None:
        return "-"
    s = float(s)
    return f"{s:.0f}s" if s < 120 else f"{s / 60:.1f}m" if s < 7200 else f"{s / 3600:.1f}h"


def cmd_status(args) -> int:
    jobs = api("GET", "/jobs?state=" + ("all&limit=50" if args.all else "queued,dispatched,running"))
    nodes = api("GET", "/nodes")
    now = time.time()
    print(f"{'JOB':<30} {'STATE':<10} {'PRI':>3} {'KIND':<16} {'WHERE':<10} {'EST':>12}  NOTE")
    rank = {"running": 0, "dispatched": 1, "queued": 2, "done": 3, "failed": 4, "cancelled": 5}
    for j in sorted(jobs, key=lambda j: (rank[j["state"]], -j["priority"], j["submitted"])):
        e = j.get("estimate") or {}
        where = j.get("node") or (("->" + j["held_for"]) if j.get("held_for") else "")
        if j["state"] == "running" and j.get("started"):
            note = f"running {fmt_s(now - j['started'])}"
        elif j["state"] == "queued" and e:
            note = f"wait {fmt_s(e.get('wait'))} + move {fmt_s(e.get('transfer'))}"
        elif j["state"] in FINAL:
            note = f"exit {j.get('exit_code')} in {fmt_s(j.get('run_s'))}" + (
                f" ({j['error'][:40]})" if j.get("error") and j["state"] == "failed" else "")
        else:
            note = ""
        est = f"{fmt_s(e.get('run'))}/{fmt_s(e.get('finish'))}" if e else "-"
        print(f"{j['id']:<30} {j['state']:<10} {j['priority']:>3} {j['kind'][:16]:<16} {where:<10} {est:>12}  {note}")
    if not jobs:
        print("(no active jobs)")
    print(f"\n{'LAPTOP':<8} {'SPEED':>5} {'IDLE':>5} {'CPU FREE':>13} {'MEM FREE':>13}  JOBS")
    for n in nodes:
        print(f"{n['name']:<8} {n['speed']:>5.2f} {n['idle_frac']:>5.0%} {n['cpu_free']:>6}/{n['cpu_total']:<6} "
              f"{n['mem_free']:>6}/{n['mem_total']:<6}  {len(n['jobs'])} ours, {n['nomad_allocs']} allocs"
              + (f", {len(n['waiting_for_it'])} waiting" if n["waiting_for_it"] else ""))
    return 0


def cmd_wait(args) -> int:
    deadline = time.time() + args.timeout if args.timeout else None
    while True:
        j = api("GET", f"/jobs/{args.id}")
        if j["state"] in FINAL:
            break
        if deadline and time.time() > deadline:
            print(f"{args.id}: still {j['state']} after {args.timeout}s", file=sys.stderr)
            return 124
        time.sleep(3)
    print(f"{j['id']}: {j['state']} on {j.get('node')} exit {j.get('exit_code')} "
          f"in {fmt_s(j.get('run_s'))} (estimated {fmt_s((j.get('estimate') or {}).get('run'))})")
    if j.get("stdout_tail"):
        print("--- stdout (tail)\n" + j["stdout_tail"].rstrip())
    if j["state"] != "done" and j.get("stderr_tail"):
        print("--- stderr (tail)\n" + j["stderr_tail"].rstrip())
    if j["state"] == "done":
        return int(j.get("exit_code") or 0)
    return int(j.get("exit_code") or 1) or 1


def cmd_serve(args) -> int:
    from lb.nomad import Nomad
    os.makedirs(args.state, exist_ok=True)
    token = None
    if args.token_file:
        token = open(args.token_file).read().strip()
    nomad = Nomad(addr=args.nomad, token=token)
    s = Scheduler(os.path.join(args.state, "sched.db"), nomad, args.bench)
    log("speeds", s.speeds)
    host = args.host or urllib.parse.urlparse(nomad.addr).hostname
    srv = Api((host, args.port), s)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"lb-sched on http://{host}:{args.port}, Nomad {nomad.addr}, state {args.state}")
    s.run_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-sched", description="hub job queue with earliest-finish placement")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="run the scheduler (on the hub)")
    sv.add_argument("--host", help="address to listen on (default: the Nomad server's)")
    sv.add_argument("--port", type=int, default=PORT)
    sv.add_argument("--state", default=os.environ.get("LB_SCHED_STATE", "/var/lib/lb-sched"))
    sv.add_argument("--bench", help="folder holding bench/results-*/ (default: repo bench/)")
    sv.add_argument("--nomad", help="Nomad address (default: from inventory.ini)")
    sv.add_argument("--token-file", help="Nomad token for the service (default: NOMAD_TOKEN or ~/.config/lb/nomad.token)")
    st = sub.add_parser("status", help="queue, running jobs and per-laptop load")
    st.add_argument("-a", "--all", action="store_true", help="include the last 50 finished jobs")
    w = sub.add_parser("wait", help="block until a job finishes; print exit and output tail")
    w.add_argument("id")
    w.add_argument("--timeout", type=float, default=0)
    c = sub.add_parser("cancel", help="cancel a queued or running job")
    c.add_argument("id")
    sh = sub.add_parser("show", help="one job as JSON (estimates per laptop, logs)")
    sh.add_argument("id")
    args = ap.parse_args(argv)
    if args.cmd == "serve":
        return cmd_serve(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "wait":
        return cmd_wait(args)
    if args.cmd == "cancel":
        print(json.dumps(api("DELETE", f"/jobs/{args.id}")))
        return 0
    if args.cmd == "show":
        print(json.dumps(api("GET", f"/jobs/{args.id}"), indent=1))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
