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

import concurrent.futures
import dataclasses
import functools
import glob
import ipaddress
import json
import math
import os
import re
import socket
import shutil
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_RUN_S = 600.0          # a job with no hint and no history
DEFAULT_BW = 30e6              # bytes/s to a laptop on Wi-Fi (learned later)
EWMA = 0.3                     # weight of the newest run in the history average
CPU_PER_CORE = 1000            # a job's Nomad "cpu" MHz that counts as one core
OVERRUN_S = 60.0               # a running job past its estimate: assume it ends this much later
DAILY_BIAS_S = 60.0            # Fred's daily laptops (role=daily: the Mac, deb) rank this much
                               # later, so on a near tie a compute laptop wins (daily ones preempt)


# ------------------------------------------------------------------ model
@dataclasses.dataclass
class Node:
    name: str
    cpu_free: int              # Nomad CPU shares (MHz) free now
    mem_free: int              # MB free now
    cpu_total: int
    mem_total: int
    cores: int = 0             # real cores (Nomad TotalCpuCores); 0 = cpu_total / CPU_PER_CORE
    mhz_per_core: float = CPU_PER_CORE   # Nomad MHz of one core here (dispatch converts to it)
    speed: float = 1.0         # benchmark speed, fleet median = 1.0
    bw: float = DEFAULT_BW     # bytes/s into this laptop
    accepts: str = "any"       # battery rule (Nomad meta.accepts)
    gpu: bool = False
    os: str = "linux"          # Nomad attr kernel.name: linux | darwin
    arch: str = "amd64"        # Nomad attr cpu.arch: amd64 | arm64
    role: str = "compute"      # Nomad meta role: compute | daily (idle-only: the Mac, deb)
    cpu_ok: bool = True        # daily laptops: CPU jobs allowed now (user away, machine fit)
    gpu_ok: bool = False       # daily laptops: GPU free for one --gpu job (no one else's CUDA, fit)
    idle_frac: float = 1.0     # share of the CPU not used by anything (incl. non-Nomad)
    # (end_time, cpu, mem) of what is running or pinned here, for the wait estimate
    running: list[tuple[float, int, int]] = dataclasses.field(default_factory=list)
    cached: set[str] = dataclasses.field(default_factory=set)   # dependency keys held here
    # (start, end, cpu, mem) of queued jobs booked to start here later
    held: list[tuple[float, float, int, int]] = dataclasses.field(default_factory=list)
    heat_speed: float = 1.0    # share of full speed left under its heat cap now (lb/heathub.py)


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
    owner: str = ""                        # which agent/project: fair share between owners
    os: str = "linux"                      # linux | darwin | any (the Mac only takes opted-in jobs)
    arch: str = "any"                      # amd64 | arm64 | any
    daily: bool = False                    # may run on the idle-only daily laptops (Mac, deb)
    only: str = ""                         # --node X: run only on this laptop (debugging/repro)
    exclusive: bool = False                # --exclusive: a whole laptop to itself (timing runs)
    filler: bool = False                   # BOINC-style filler: only spare room, stopped for any real job


def eligible(job: Job, node: Node) -> bool:
    if job.cpu > node.cpu_total or job.mem > node.mem_total:
        return False
    if job.gpu and not node.gpu:
        return False
    if node.name in job.avoid:
        return False
    if job.only and node.name != job.only:
        return False
    if node.role == "daily":
        # GPU jobs: the GPU must be free (they ignore the keyboard; one at a time).
        # CPU jobs: opt-in (--daily: the Mac/deb lack the laptops' setup), user away.
        if job.gpu:
            if not node.gpu_ok:
                return False
        elif not (job.daily and node.cpu_ok):
            return False
    if job.os != "any" and job.os != node.os:
        return False
    if job.arch != "any" and job.arch != node.arch:
        return False
    # Daily laptops: their idle watcher gates them (AC power included), and the
    # service drops them from the pool while their user is around.
    if node.role != "daily" and node.accepts not in ("any", job.origin) and not job.battery_ok:
        return False
    return True


def missing_bytes(job: Job, node: Node) -> int:
    b = sum(size for path, size in job.inputs.items()
            if node.name not in job.input_nodes.get(path, set()))
    b += sum(size for key, size in job.needs.items() if key not in node.cached)
    return b


def transfer_s(job: Job, node: Node) -> float:
    return missing_bytes(job, node) / max(node.bw, 1.0)


RATIO_SUFFIX = "#vs-est"        # history rows: actual run / the job's --est, per kind and laptop


class History:
    """Run times per (kind, node), as an EWMA of seconds, plus run counts."""

    def __init__(self, rows: dict[tuple[str, str], float] | None = None,
                 counts: dict[tuple[str, str], int] | None = None):
        self.rows = dict(rows or {})
        self.counts = dict(counts or {})     # runs behind each row (unknown = treat as plenty)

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
    rkind = job.kind + RATIO_SUFFIX
    if job.est_s is not None and hist.others(rkind):
        # The job sized itself (--est): scale that by what this kind has really
        # taken versus its own --est, per laptop. Mixed-size jobs of one kind then
        # each get their own estimate instead of one blurred average.
        r = hist.get(rkind, node.name)
        n = hist.counts.get((rkind, node.name), 99)
        if r is None:
            seen = hist.others(rkind)
            r = sum(x * speeds.get(nm, 1.0) for nm, x in seen) / len(seen) / node.speed
            n = sum(hist.counts.get((rkind, nm), 99) for nm, _ in seen)
        # Few runs behind the ratio: trust the job's own --est more (one short test
        # run must not rescale a 7-hour job). Weight n/(n+3): 1 run = 25 %, 9 runs = 75 %.
        w = n / (n + 3)
        base = job.est_s * (w * r + (1 - w) / node.speed)
    elif own is not None:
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
    return base / share / node.heat_speed     # history is kept at full speed (finish())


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
            jn = whole(job, n)
            tr, rn = transfer_s(jn, n), run_s(jn, n, hist, speeds)
            out.append(Estimate(n.name, wait_s(jn, n, now, tr + rn), tr, rn))
    bias = {n.name: DAILY_BIAS_S for n in nodes if n.role == "daily"}
    out.sort(key=lambda e: (e.finish + bias.get(e.node, 0.0), e.node))
    return out


def whole(job: Job, n: Node) -> Job:
    """An --exclusive job, as seen on laptop n: it needs every core (so nothing else
    is placed beside it) and the memory it asked for. Booking all of mem_total never
    fit once placement capped free memory at the measured free RAM minus headroom
    (22 Dec 2026: hbc2js perf jobs waited forever on idle laptops)."""
    return dataclasses.replace(job, cpu=n.cpu_total) if job.exclusive else job


@dataclasses.dataclass
class Decision:
    job: str
    node: str | None           # None: wait (held for `held_for`, or nowhere fits)
    est: Estimate | None
    held_for: str | None = None
    options: list[Estimate] = dataclasses.field(default_factory=list)   # every eligible laptop


def plan(queue: list[Job], nodes: list[Node], hist: History, now: float,
         speeds: dict[str, float] | None = None,
         usage: dict[str, float] | None = None) -> list[Decision]:
    """One scheduling pass. Returns a decision per queued job, highest priority
    first; within a priority, the owner who has used least recently goes first
    (fair share; `usage` is recent core-seconds per owner), then oldest.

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
    used = dict(usage or {})
    remaining = list(queue)
    # A laptop's GPU is the scarcest thing here: for the first queued --gpu job
    # that could use each GPU laptop, hold back the CPU and memory it needs, so
    # CPU jobs placed in this pass can't fill the laptop and leave the GPU idle
    # behind them (deb, Dec 2026). The job gets its share back on its turn.
    reserve: dict[str, tuple[str, int, int]] = {}      # job id -> (node, cpu, mem)
    for job in sorted((j for j in queue if j.gpu), key=lambda j: (-j.priority, j.submitted, j.id)):
        for n in nodes:
            # gpu_ok is off while another GPU job runs there; hold the room anyway, or CPU
            # jobs fill it during that run and the next GPU job can't start (deb, 22 Dec).
            if n.gpu and n.name not in {r[0] for r in reserve.values()} and \
                    eligible(job, dataclasses.replace(n, gpu_ok=True)):
                c, m = min(job.cpu, max(n.cpu_free, 0)), min(job.mem, max(n.mem_free, 0))
                n.cpu_free -= c
                n.mem_free -= m
                reserve[job.id] = (n.name, c, m)
                break
    while remaining:
        # Pick the next job each time: every job placed charges its owner, so one
        # owner's 100 queued jobs don't take every free slot in a single pass.
        job = min(remaining, key=lambda j: (-j.priority, used.get(j.owner, 0.0), j.submitted, j.id))
        remaining.remove(job)
        if job.id in reserve:
            rn, c, m = reserve.pop(job.id)
            by_name[rn].cpu_free += c
            by_name[rn].mem_free += m
        ests = estimates(job, nodes, hist, now, speeds)
        if not ests or ests[0].finish == float("inf"):
            out.append(Decision(job.id, None, ests[0] if ests else None, options=ests))
            continue
        best = ests[0]
        n = by_name[best.node]
        dur = best.transfer + best.run
        used[job.owner] = used.get(job.owner, 0.0) + max(job.cpu / CPU_PER_CORE, 1.0) * dur
        jn = whole(job, n)
        if best.wait == 0.0:
            n.cpu_free -= jn.cpu
            n.mem_free -= jn.mem
            n.running.append((now + dur, jn.cpu, jn.mem))
            n.cached |= set(job.needs)
            out.append(Decision(job.id, best.node, best, options=ests))
        else:
            start = now + best.wait
            n.held.append((start, start + dur, jn.cpu, jn.mem))
            out.append(Decision(job.id, None, best, held_for=best.node, options=ests))
    return out


# ------------------------------------------------------------- speed table
def load_speeds(bench_dir: str | None = None, extra_dirs: list[str] | tuple = ()) -> dict[str, float]:
    """Speed per laptop from bench/results-*/, fleet median = 1.0.

    extra_dirs: more results-*/ parents, read after bench_dir (newer wins), e.g.
    the hub's state folder where idle watchers upload their own short runs.
    bench/estimated.txt ("name speed  # why") gives a guess for a laptop with no
    run yet (the Mac and deb are benchmarked only while idle, by their watcher).

    Each laptop's newest finished run counts (a results folder may hold only
    the laptop just added); a run without "done 1" is used only if that laptop
    has nothing finished.

    Uses the sustained all-core rate per core (the last half of the 30 s
    windows, after any thermal throttling) blended with single-core: most agent
    jobs use one to a few cores, so per-core speed is what decides how fast one
    runs.
    """
    bench_dir = bench_dir or os.path.join(REPO, "bench")
    dirs = sorted(glob.glob(os.path.join(bench_dir, "results-*")))
    for extra in extra_dirs:
        dirs += sorted(glob.glob(os.path.join(extra, "results-*")))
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
    out: dict[str, float] = {}
    if raw:
        vals = sorted(v for _, v in raw.values())
        median = vals[len(vals) // 2]
        out = {k: round(v / median, 3) for k, (_, v) in raw.items()}
    try:
        for line in open(os.path.join(bench_dir, "estimated.txt")):
            parts = line.split("#", 1)[0].split()
            if len(parts) >= 2 and parts[0] not in out:
                out[parts[0]] = float(parts[1])
    except (OSError, ValueError):
        pass
    return out


# =================================================================== service
# Everything below talks to Nomad and SQLite. The model above stays pure.
import argparse                 # noqa: E402
import datetime as _dt          # noqa: E402
import hashlib                  # noqa: E402
import http.server              # noqa: E402
import secrets                  # noqa: E402
import sqlite3                  # noqa: E402
import subprocess               # noqa: E402
import sys                      # noqa: E402
import threading                # noqa: E402
import urllib.error             # noqa: E402
import urllib.parse             # noqa: E402
import urllib.request           # noqa: E402

from lb import heathub           # noqa: E402
from lb import returns           # noqa: E402

PORT = 7490
LOOP_S = 5.0
FOREIGN_END_S = 600.0          # a Nomad job we didn't place: assume it ends in this long
PENDING_TIMEOUT_S = 180.0      # sent to Nomad but not placed by then: take it back, try elsewhere
MAX_ATTEMPTS = 2               # infra failures: first try + one retry on a different laptop
LABEL_KEEP_S = 14 * 86400      # a --needs label unused this long is forgotten: lb.janitor deletes such files
LOAD_EVERY_S = 60              # load history: one sample per laptop a minute ...
LOAD_KEEP_S = 90 * 86400       # ... kept 90 days (~1M small rows)
EXIT_PAUSED = 76                # lb.submit's guard froze the job to disk (CRIU) for memory: resume it
PAUSE_MARK = "lb: paused for memory"
PRESSURE_MARK = "lb: paused for laptop memory"
SNAP_WAIT_S = 20 * 60           # a job lost with its laptop waits this long for the laptop to come
                                # back with its snapshot (lb-netwatch freezes jobs before rebooting)
SNAP_WAIT_MIN_RUN_S = 15 * 60   # ... if it had run this long (else restarting elsewhere costs little)   # laptop short, not the job over --mem
PEAK_RE = re.compile(r"^lb: peak memory (\d+) MB", re.M)
DISK_RE = re.compile(r"^lb: disk read (\d+) MB, wrote (\d+) MB", re.M)
CACHE_RE = re.compile(r"^lb: cache (hit|miss)\b", re.M)       # a job may say so, once per --needs label it looked for
METRICS_STATUS = "/var/lib/lb-metrics/status.json"           # lb/metricsdb.py: what is copied there, last backup
CPU_RE = re.compile(r"^lb: cpu (\d+) core-seconds over (\d+) s", re.M)   # ... and its average cores   # printed by lb.submit's guard at the end
LEARNED_BOOKING = True          # book what a kind really uses; the guard freezes a job if the laptop runs short
FILLER_HOLD_S = 120             # after a filler gives way, the new job gets the laptop this long
FILLER_FEED_S = 60              # how often the scheduler tops up the filler jobs (filler.json)
REAL_MEM_HEADROOM_MB = 1024    # placement leaves this much of a laptop's measured free RAM untouched
MEM_FIT_RUNS, MEM_FIT_SHARE, MEM_FIT_MARGIN = 30, 1, 1.25     # what is booked for a kind: mem_fit()
MEM_LEARN_MIN_RUNS = 3          # past successful runs of a kind before --mem is learned / checked
EXIT_CANT_RUN_HERE = 75         # EX_TEMPFAIL: "this laptop can't run me" -> elsewhere, never back here
CANT_RUN_TTL_S = 6 * 3600       # an exit-75 "can't run on X" mark lapses after this, or when X is re-set-up
MAX_CANT_RUN = 4               # ... on at most this many laptops before giving up
MIN_STEP_GAP_S = 1.0           # a POST /jobs wakes the loop early, but never more often than this
COALESCE_S = 0.25              # ... after waiting this long for the rest of a burst of submissions
DISPATCH_THREADS = 8           # Nomad POSTs of one step go out in parallel
TIMEOUT_MIN_S = 2 * 3600       # default limit with --est: max(4 x est, this)
TIMEOUT_NO_EST_S = 12 * 3600   # default limit with no --est
TIMEOUT_GPU_MIN_S = 24 * 3600  # default limit floor for --gpu jobs
TIMEOUT_MAX_S = 7 * 86400      # hard cap, also for explicit --timeout
MAX_RETRIES = 5                # --retries cap (retries of the job's own non-zero exits)


class NotFound(LookupError):
    pass


OOM_MARK = "lb: killed: used more than its --mem"   # printed by lb.submit's wrapper
OOM_ERROR = "killed: used more than its --mem"       # ... and how the job's error then reads


def default_timeout(est_s: float | None, gpu: bool) -> float:
    """Run-time limit (per attempt) when --timeout isn't given."""
    t = max(4 * est_s, TIMEOUT_MIN_S) if est_s else TIMEOUT_NO_EST_S
    if gpu:
        t = max(t, TIMEOUT_GPU_MIN_S)
    return min(t, TIMEOUT_MAX_S)


def is_infra_failure(code: int | None, client_status: str = "") -> bool:
    """A failure that isn't the job's own answer: no exit code (the laptop or the
    allocation was lost), or killed by a signal (exit 129..159, e.g. 137 = OOM
    kill). These are retried on another laptop. A plain non-zero exit is the
    job's result (a failing test, a compile error) and is final unless the job
    asked for --retries."""
    if client_status == "lost" or code is None:
        return True
    return 128 < code < 160
TAIL_BYTES = 4000
LOG_CAP = 50 * 1024 * 1024     # full stdout/stderr kept per job on the hub, each
LOG_KEEP_S = 24 * 3600         # ... for this long (lb.sched logs <id>)
NOMAD_PREFIX = "lbs-"          # every Nomad job this service creates; it only ever purges these
ACTIVE = ("queued", "dispatched", "running")
# Whole-laptop leases: leased -> dirty -> restoring -> ready (see lease()).
#   ready -> draining -> leased -> dirty -> restoring -> ready (or needs-reinstall)
# The decisions after a lease (keep / restore / wipe) are made by lb/lease.py on
# a master (Mac/deb), which has SSH, Ansible and Claude; this service only
# keeps the state and says when the pool is full.
LEASE_DEFAULT_S = 6 * 3600
LEASE_MAX_S = 7 * 86400        # per grant; --extend pushes the expiry out again
DRAIN_DEADLINE_S = 3600        # running jobs get this long to finish before Nomad stops them
STARVED_S = 120                # queued work that can't start on any clean laptop this long = pool full
LEASE_HELD = ("draining", "leased", "dirty", "restoring", "needs-reinstall")   # no shared jobs there
OWNER_STATES = ("clean", "dirty", "wipe")
DECISIONS = ("KEEP", "RESTORE", "WIPE")
SERVER_WARNING = ("this laptop runs the Nomad server and lb-sched: never stop, reconfigure or "
                  "upgrade Nomad, lb-sched or Tailscale on it, and don't reboot it, or the whole "
                  "cluster stops scheduling")
FINAL = ("done", "failed", "cancelled")
# Daily laptops (Nomad meta role=daily: the Mac, deb) take jobs only while their
# idle watcher (lb/idle.py) says the user is away; no fresh report = not in the pool.
DAILY_STALE_S = 45.0
OSES = ("linux", "darwin", "any")
ARCHES = ("amd64", "arm64", "any")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, name TEXT, kind TEXT, state TEXT, priority INT, submitted REAL,
  cpu INT, mem INT, gpu INT, est_s REAL, origin TEXT, battery_ok INT, submitter TEXT,
  command TEXT, inputs TEXT, input_nodes TEXT, needs TEXT,
  node TEXT, nomad_id TEXT, alloc_id TEXT, attempts INT DEFAULT 0, tried TEXT DEFAULT '[]',
  dispatched REAL, started REAL, finished REAL, run_s REAL, exit_code INT,
  estimate TEXT, estimates TEXT, held_for TEXT, error TEXT,
  stdout_tail TEXT, stderr_tail TEXT, updated REAL, cpu_limit TEXT DEFAULT 'cores', owner TEXT,
  os TEXT DEFAULT 'linux', arch TEXT DEFAULT 'any', preempted INT DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE TABLE IF NOT EXISTS history(
  kind TEXT, node TEXT, run_s REAL, n INT, updated REAL, PRIMARY KEY(kind, node));
CREATE TABLE IF NOT EXISTS runs(
  job TEXT, attempt INT, kind TEXT, node TEXT, started REAL, finished REAL, wall_s REAL,
  learned_s REAL, exit_code INT, est_run REAL, est_transfer REAL);
CREATE TABLE IF NOT EXISTS cache(
  node TEXT, key TEXT, bytes INT, updated REAL, PRIMARY KEY(node, key));
CREATE TABLE IF NOT EXISTS leases(
  id INTEGER PRIMARY KEY AUTOINCREMENT, node TEXT, owner TEXT, reason TEXT, state TEXT,
  created REAL, expires REAL, released REAL, restored REAL, note TEXT, by TEXT, warning TEXT,
  owner_state TEXT, decision TEXT, decision_why TEXT, baseline INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS daily(
  node TEXT PRIMARY KEY, state TEXT, available INT, reason TEXT, report TEXT, at REAL);
CREATE TABLE IF NOT EXISTS push_subs(
  endpoint TEXT PRIMARY KEY, label TEXT, created REAL, last_ok REAL, fails INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS alert_state(
  key TEXT PRIMARY KEY, text TEXT, level TEXT, first REAL, last_push REAL, cleared REAL);
CREATE TABLE IF NOT EXISTS load_samples(
  ts REAL, node TEXT, role TEXT, up INT, cores INT, cpu_used REAL, cpu_booked REAL,
  mem_total REAL, mem_used REAL, mem_booked REAL, jobs INT, temp_c INT);
CREATE INDEX IF NOT EXISTS load_samples_ts ON load_samples(ts);
CREATE TABLE IF NOT EXISTS seen(
  node TEXT PRIMARY KEY, role TEXT, last_seen REAL);
CREATE TABLE IF NOT EXISTS maint(
  id INTEGER PRIMARY KEY AUTOINCREMENT, node TEXT, task TEXT, due REAL, lead_s REAL,
  every_s REAL, state TEXT, note TEXT, created REAL, updated REAL, done_at REAL);
"""


METRICS_BACKUP_S = 3 * 86400


def metrics_status() -> dict:
    try:
        with open(METRICS_STATUS) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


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
    """Compute time to learn from a finished run. The job fetched its own
    missing data, so wall time includes the transfer: subtract the estimate
    only when it is plausible (under half the wall time). A bigger estimate
    than that means the data wasn't really moved (or moved much faster), so
    learn the whole wall time rather than a near-zero run."""
    return wall - est_transfer if est_transfer < wall / 2 else wall


def node_from_nomad(n: dict, detail: dict, allocs: list[dict], stats: dict | None,
                    now: float, ours: dict[str, float], speed: float,
                    cached: set[str]) -> Node:
    """Build a model Node from Nomad's view of one client.

    CPU is converted to core units (CPU_PER_CORE = one real core) because
    Nomad's MHz per core differ a lot between laptops (emu 2375, wombat 1000):
    a job asking for 1000 gets one core wherever it lands.

    allocs: this node's allocations that hold resources (pending/running).
    ours: Nomad job id -> estimated end time, for jobs this service placed.
    stats: /v1/client/stats, for load Nomad can't see (SSH jobs, other agents).
    """
    res, rsv = n.get("NodeResources") or {}, n.get("ReservedResources") or {}
    cores = int((res.get("Cpu") or {}).get("TotalCpuCores") or 0)
    cpu_raw = int((res.get("Cpu") or {}).get("CpuShares") or 0)
    mhz = cpu_raw / cores if (cpu_raw and cores) else float(CPU_PER_CORE)
    scale = CPU_PER_CORE / mhz
    cpu_total = int((cpu_raw - int((rsv.get("Cpu") or {}).get("CpuShares") or 0)) * scale)
    mem_total = int((res.get("Memory") or {}).get("MemoryMB") or 0) - int((rsv.get("Memory") or {}).get("MemoryMB") or 0)
    gpu = any((d.get("Type") == "gpu") for d in (res.get("Devices") or []))
    attrs = (detail or {}).get("Attributes") or n.get("Attributes") or {}
    meta = (detail or {}).get("Meta") or {}
    running, cpu_used, mem_used = [], 0, 0
    for a in allocs:
        c = m = 0
        for t in ((a.get("AllocatedResources") or {}).get("Tasks") or {}).values():
            c += int(int((t.get("Cpu") or {}).get("CpuShares") or 0) * scale)
            m += int((t.get("Memory") or {}).get("MemoryMB") or 0)
        cpu_used += c
        mem_used += m
        running.append((ours.get(a.get("JobID"), now + FOREIGN_END_S), c, m))
    idle = 1.0
    if stats and stats.get("CPU") and cores:
        idle_pct = sum(c.get("Idle", 100) for c in stats["CPU"]) / len(stats["CPU"])
        busy_cores = cores * (1 - idle_pct / 100)
        nomad_cores = cpu_used / CPU_PER_CORE
        outside = max(0.0, busy_cores - nomad_cores)
        idle = max(0.0, min(1.0, 1 - outside / cores))
    return Node(name=n["Name"], cpu_free=cpu_total - cpu_used, mem_free=mem_total - mem_used,
                cpu_total=cpu_total, mem_total=mem_total, cores=cores, mhz_per_core=mhz, speed=speed,
                accepts=meta.get("accepts", "any"), gpu=gpu,
                os=attrs.get("kernel.name", "linux"), arch=attrs.get("cpu.arch", "amd64"),
                role=meta.get("role", "compute"),
                idle_frac=round(idle, 3), running=running, cached=set(cached))


def job_from_row(r) -> Job:
    return Job(id=r["id"], kind=r["kind"], cpu=r["cpu"], mem=r["mem"], gpu=bool(r["gpu"]),
               exclusive=bool(r["exclusive"]) if "exclusive" in r.keys() else False,
               priority=r["priority"], submitted=r["submitted"], est_s=r["est_s"],
               origin=r["origin"] or "", battery_ok=bool(r["battery_ok"]),
               inputs=json.loads(r["inputs"] or "{}"),
               input_nodes={k: set(v) for k, v in json.loads(r["input_nodes"] or "{}").items()},
               needs=json.loads(r["needs"] or "{}"),
               owner=(r["owner"] if "owner" in r.keys() else None) or r["submitter"] or "",
               os=(r["os"] if "os" in r.keys() else None) or "linux",
               arch=(r["arch"] if "arch" in r.keys() else None) or "any",
               daily=bool(r["daily"]) if "daily" in r.keys() else False,
               only=(r["only"] if "only" in r.keys() else None) or "",
               filler=bool(r["filler"]) if "filler" in r.keys() else False)


def est_dict(e: Estimate | None) -> dict | None:
    if e is None:
        return None
    return {"node": e.node, "wait": round(e.wait, 1), "transfer": round(e.transfer, 1),
            "run": round(e.run, 1), "finish": round(e.finish, 1)}


def nomad_job(row, node: str, nomad_id: str, mhz_per_core: float = CPU_PER_CORE,
              daily: bool = False, book_mb: int | None = None, book_cpu: int | None = None) -> dict:
    """The Nomad batch job for one attempt: lb.submit's job, pinned to `node`,
    its CPU converted from core units to that laptop's Nomad MHz.
    Nomad doesn't restart or reschedule it: a failure comes back here, and the
    retry goes to a different laptop.
    daily: the node is a daily laptop (meta.accepts there is "idle-only", which
    no ordinary job matches); this service already checked its idle watcher, so
    drop the battery constraint and allow role=daily."""
    from lb.submit import build_job
    inputs = list(json.loads(row["inputs"] or "{}"))
    job = build_job(name=row["name"], command=json.loads(row["command"]), origin=row["origin"] or "",
                    cpu=max(int((book_cpu or row["cpu"]) * mhz_per_core / CPU_PER_CORE), 1), mem=row["mem"], book_mb=book_mb, gpu=bool(row["gpu"]), inputs=inputs,
                    battery_ok=bool(row["battery_ok"]), job_id=nomad_id, cores=row["cpu"] / CPU_PER_CORE,
                    snap=row["id"], resume=bool(row["resume"] if "resume" in row.keys() else 0),
                    os=(row["os"] if "os" in row.keys() else None) or "linux",
                    cpu_limit=None if (row["cpu_limit"] if "cpu_limit" in row.keys() else "cores") == "none"
                    else row["cpu"] / CPU_PER_CORE)
    j = job["Job"]
    for tg_ in j["TaskGroups"]:          # GPU: lb-sched checked deb's watcher; Nomad has no GPU plugin
        for t in tg_["Tasks"]:
            (t.get("Resources") or {}).pop("Devices", None)
            if row["gpu"]:
                t.setdefault("Env", {})["CUDA_VISIBLE_DEVICES"] = "0"
    if daily:
        j["Constraints"] = [c for c in j["Constraints"] if c["LTarget"] != "${meta.accepts}"]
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
        self.bench_dir = bench_dir
        # Short runs the idle watchers upload (POST /bench/<node>) land here.
        self.uploaded_bench = os.path.join(os.path.dirname(os.path.abspath(db_path)), "bench")
        self.speeds = load_speeds(bench_dir, [self.uploaded_bench])
        self._local = threading.local()
        self.lock = threading.Lock()        # guards the snapshot below
        self.hw: dict[str, dict] = {}        # per-laptop hardware report (lb-screen), for the dashboard
        self.heat: dict[str, dict] = {}       # per-laptop heat report (lb-heat): speed cap, temperature
        self.heat_gate: dict[str, dict] = {}  # hot laptops whose free cores are held back (lb/heathub.py)
        self.nodes: list[Node] = []           # the pool plan() uses now
        self.all_nodes: list[Node] = []       # every ready node, daily ones too (for status)
        self.node_info: dict[str, dict] = {}   # name -> {"id", "detail", "detail_at"}
        self.stats: dict[str, tuple[float, dict | None]] = {}
        self.raw_nodes: list[dict] = []
        self.starved: list[str] = []
        self.state_dir = os.path.dirname(os.path.abspath(db_path))
        self._returning: set[int] = set()       # leases whose laptop is being looked at (lb/returns.py)
        self.wake = threading.Event()        # set by enqueue: run a step soon
        with self.db() as c:
            c.executescript(SCHEMA + heathub.SCHEMA)
            # Columns added after the first deploy (CREATE TABLE IF NOT EXISTS
            # won't add them to an existing database).
            cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
            if "cpu_limit" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN cpu_limit TEXT DEFAULT 'cores'")
            if "owner" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN owner TEXT")
            if "why" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN why TEXT")
            for col, decl in (("os", "TEXT DEFAULT 'linux'"), ("arch", "TEXT DEFAULT 'any'"),
                              ("preempted", "INT DEFAULT 0"), ("retries", "INT DEFAULT 0"),
                              ("attempt_log", "TEXT DEFAULT '[]'"), ("daily", "INT DEFAULT 0"),
                              ("grp", "TEXT"), ("cannot", "TEXT DEFAULT '[]'"), ("cannot_at", "TEXT DEFAULT '{}'"),
                              ("only", "TEXT"), ("timeout_s", "REAL"), ("resume", "INT DEFAULT 0"),
                              ("peak_mb", "INT"), ("mem_book", "INT"), ("exclusive", "INT DEFAULT 0"), ("filler", "INT DEFAULT 0"), ("cpu_book", "INT"),
                              ("cores_used", "REAL"), ("back_by", "REAL"), ("heat_speed", "REAL"), ("read_mb", "INT"), ("wrote_mb", "INT"),
                              ("cache_hits", "INT"), ("cache_misses", "INT"),
                              ("mem_full", "INT DEFAULT 0")):
                if col not in cols:
                    c.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
            returns.setup(c)

    say = staticmethod(log)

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
        rows = self.db().execute("SELECT kind, node, run_s, n FROM history").fetchall()
        return History({(r["kind"], r["node"]): r["run_s"] for r in rows},
                       {(r["kind"], r["node"]): r["n"] or 1 for r in rows})

    def learn(self, kind: str, node: str, run: float) -> None:
        c = self.db()
        r = c.execute("SELECT run_s, n FROM history WHERE kind=? AND node=?", (kind, node)).fetchone()
        h = History({(kind, node): r["run_s"]} if r else {})
        h.add(kind, node, run)
        c.execute("INSERT OR REPLACE INTO history VALUES (?,?,?,?,?)",
                  (kind, node, h.get(kind, node), (r["n"] if r else 0) + 1, time.time()))

    def cached(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for r in self.db().execute("SELECT node, key FROM cache WHERE updated > ?", (time.time() - LABEL_KEEP_S,)):
            out.setdefault(r["node"], set()).add(r["key"])
        return out

    # ---------------------------------------------------------------- jobs
    def usage(self, now: float, half_life: float = 3600.0) -> dict[str, float]:
        """Recent CPU use per owner, in core-seconds: finished jobs decay by half
        every `half_life`; running jobs count fully so far. Fair share orders
        jobs of equal priority by this (least first)."""
        out: dict[str, float] = {}
        rows = self.db().execute(
            "SELECT owner, submitter, cpu, started, finished, run_s, state FROM jobs "
            "WHERE started IS NOT NULL AND (finished IS NULL OR finished > ?)",
            (now - 8 * half_life,)).fetchall()
        for r in rows:
            who = r["owner"] or r["submitter"] or ""
            cores = max((r["cpu"] or 1000) / CPU_PER_CORE, 1.0)
            if r["finished"]:
                secs = r["run_s"] or max(r["finished"] - r["started"], 0.0)
                w = 0.5 ** (max(now - r["finished"], 0.0) / half_life)
            else:
                secs, w = max(now - r["started"], 0.0), 1.0
            out[who] = out.get(who, 0.0) + cores * secs * w
        return out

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

        os_ = str(spec.get("os") or "linux")
        arch = str(spec.get("arch") or "any")
        if os_ not in OSES:
            raise ValueError(f"os: one of {OSES}")
        if arch not in ARCHES:
            raise ValueError(f"arch: one of {ARCHES}")
        job_id = f"{name[:24].strip('-') or 'job'}-{secrets.token_hex(3)}"
        est_s = num("est_s", None, 0.1, 30 * 86400, float)
        timeout_s = num("timeout_s", None, 1, 10 * 365 * 86400, float)
        timeout_s = (min(timeout_s, TIMEOUT_MAX_S) if timeout_s
                     else default_timeout(est_s, bool(spec.get("gpu"))))
        notes = []
        mem = num("mem", 1024, 32, 1000000)
        n_peaks, peak = self.mem_peaks(kind)
        if n_peaks >= MEM_LEARN_MIN_RUNS:
            fit = max(256, int(peak * 1.25) + 128)      # the limit: roomy. Booked: mem_fit(), tighter
            if spec.get("mem_auto"):
                mem = fit
                notes.append(f"--mem {mem} MB learned from this kind's last {n_peaks} runs (peak {peak} MB)")
            elif mem > 3 * peak + 512:
                notes.append(f"booked --mem {mem} MB, but this kind peaked at {peak} MB over its last {n_peaks} "
                             f"runs: --mem {fit} would let more jobs run at once")
            elif mem < peak:
                notes.append(f"this kind peaked at {peak} MB (last {n_peaks} runs), more than --mem {mem}: "
                             "it may be paused or killed for memory")
        row = dict(id=job_id, name=name, kind=kind, state="queued",
                   priority=num("priority", 0, -100, 100), submitted=time.time(),
                   cpu=num("cpu", 1000, 100, 200000), mem=mem,
                   gpu=int(bool(spec.get("gpu"))), est_s=est_s, timeout_s=timeout_s,
                   origin=str(spec.get("origin") or "")[:64], battery_ok=int(bool(spec.get("battery_ok"))),
                   submitter=submitter, command=json.dumps(cmd), inputs=json.dumps(sizes("inputs")),
                   input_nodes=json.dumps({str(k): sorted(map(str, v)) for k, v in (spec.get("input_nodes") or {}).items()}),
                   needs=json.dumps(sizes("needs")), updated=time.time(),
                   cpu_limit="cores" if spec.get("cpu_limit", "cores") == "cores" else "none",
                   owner=str(spec.get("owner") or submitter)[:64], os=os_, arch=arch,
                   retries=num("retries", 0, 0, MAX_RETRIES), daily=int(bool(spec.get("daily"))),
                   grp=(str(spec["group"])[:64] if spec.get("group") else None),
                   only=(str(spec["node"])[:64] if spec.get("node") else None),
                   exclusive=int(bool(spec.get("exclusive"))), filler=int(bool(spec.get("filler"))))
        if row["filler"]:
            row["priority"] = -100
        self.db().execute(f"INSERT INTO jobs ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                          list(row.values()))
        log("queued", job_id, "kind", kind, "prio", row["priority"], "by", submitter)
        self.wake.set()
        with self.lock:
            nodes = list(self.nodes)
        ests = estimates(job_from_row(row), nodes, self.history(), time.time(), self.speeds) if nodes else []
        return {"id": job_id, "state": "queued", "estimates": [est_dict(e) for e in ests], "notes": notes}

    def mem_peaks(self, kind: str) -> tuple[int, int]:
        """(runs, highest peak MB) over this kind's last 10 successful runs. A kind
        with too few runs borrows its family's: the longest name prefix, cut at
        _ - . (fea-h17_tw1.2 -> fea-h17_tw1 -> fea-h17 -> fea), with enough runs,
        using the family's highest peak over its last 30 (agents often name every
        sweep point as its own kind)."""
        c = self.db()
        rows = [r[0] for r in c.execute(
            "SELECT peak_mb FROM jobs WHERE kind=? AND state='done' AND peak_mb IS NOT NULL "
            "ORDER BY finished DESC LIMIT 10", (kind,))]
        floor = self.mem_killed_floor(kind)
        if len(rows) >= MEM_LEARN_MIN_RUNS:
            return len(rows), max(rows + [floor])
        cuts = [i for i, ch in enumerate(kind) if ch in "_-."]
        for i in reversed(cuts):
            prefix = kind[:i]
            if len(prefix) < 3:
                break
            fam = [pk for k, pk in c.execute(
                "SELECT kind, peak_mb FROM jobs WHERE substr(kind, 1, ?) = ? AND state='done' "
                "AND peak_mb IS NOT NULL ORDER BY finished DESC LIMIT 200", (len(prefix), prefix))
                   if len(k) == len(prefix) or k[len(prefix)] in "_-."][:30]
            if len(fam) >= MEM_LEARN_MIN_RUNS:
                return len(fam), max(fam + [floor, self.mem_killed_floor(prefix, family=True)])
        return len(rows), max(rows + [floor], default=0)

    def mem_fit(self, kind: str) -> int | None:
        """MB to book for one job of this kind: the highest recent peak (mem_peaks) + 25 % + 128 MB.
        None = too few runs: book its --mem. Only the booking: a job may still use its --mem,
        and a run killed for memory is run again booked in full.
        MEM_FIT_SHARE below 1 books for that share of the last MEM_FIT_RUNS runs instead. Off: with
        released laptops back at once it saved no waiting and tripled memory kills (28 Dec 2026)."""
        n, peak = self.mem_peaks(kind)
        if n < MEM_LEARN_MIN_RUNS:
            return None
        if MEM_FIT_SHARE < 1:
            used = sorted(self.history_of(kind, "peak_mb", MEM_FIT_RUNS)[:MEM_FIT_RUNS])
            peak = max(used[math.ceil(MEM_FIT_SHARE * len(used)) - 1], self.mem_killed_floor(kind))
        return max(256, int(peak * MEM_FIT_MARGIN) + 128)

    def history_of(self, kind: str, col: str, n: int = 10) -> list[float]:
        """Recent successful runs' `col` for this kind, or else for its name family
        (as in mem_peaks)."""
        c = self.db()
        vals = [r[0] for r in c.execute(
            f"SELECT {col} FROM jobs WHERE kind=? AND state='done' AND {col} IS NOT NULL "
            "ORDER BY finished DESC LIMIT ?", (kind, n))]
        if len(vals) >= MEM_LEARN_MIN_RUNS:
            return vals
        for i in reversed([i for i, ch in enumerate(kind) if ch in "_-."]):
            prefix = kind[:i]
            if len(prefix) < 3:
                break
            fam = [v for k, v in c.execute(
                f"SELECT kind, {col} FROM jobs WHERE substr(kind, 1, ?) = ? AND state='done' "
                f"AND {col} IS NOT NULL ORDER BY finished DESC LIMIT 200", (len(prefix), prefix))
                   if len(k) == len(prefix) or k[len(prefix)] in "_-."][:3 * n]
            if len(fam) >= MEM_LEARN_MIN_RUNS:
                return fam
        return vals

    def learned_view(self, days: float = 14, limit: int = 20) -> dict:
        """Per job kind: what it asks for vs what it really used, and what the
        scheduler books for it now (the dashboard's 'learned' table)."""
        rows = self.db().execute(
            "SELECT kind, COUNT(*) n, AVG(mem) mem_ask, MAX(peak_mb) peak, AVG(cpu) cpu_ask, MAX(cores_used) cores, "
            "MAX(finished) last FROM jobs WHERE state='done' AND finished > ? "
            "AND (peak_mb IS NOT NULL OR cores_used IS NOT NULL) GROUP BY kind "
            "ORDER BY n DESC LIMIT ?", (time.time() - days * 86400, limit)).fetchall()
        out = []
        for r in rows:
            fit = self.mem_fit(r["kind"])
            out.append({"kind": r["kind"], "runs": r["n"], "mem_asked_mb": round(r["mem_ask"] or 0),
                        "mem_peak_mb": r["peak"], "mem_booked_mb": min(fit, round(r["mem_ask"])) if fit else None,
                        "cores_asked": round((r["cpu_ask"] or 0) / 1000, 1), "cores_used": r["cores"],
                        "cores_booked": (self.cpu_fit(r["kind"], 32) or 0) / 1000 or None, "last": r["last"]})
        return {"days": days, "kinds": out}

    def cpu_fit(self, kind: str, max_cores: float) -> int | None:
        """Cores (x1000) to book for this kind from what its runs really used: their
        highest average + 15 %, rounded up to half a core, 0.5 .. max_cores. Can be
        more than asked: a job that uses 9 cores on a 4-core booking crowds others."""
        used = self.history_of(kind, "cores_used")
        if len(used) < MEM_LEARN_MIN_RUNS:
            return None
        want = math.ceil(max(used) * 1.15 * 2) / 2
        return int(min(max(want, 0.5), max_cores) * 1000)

    def mem_killed_floor(self, kind: str, family: bool = False) -> int:
        """The highest --mem a recent run of this kind (or family) was killed for
        outgrowing: it needs at least that, so never book below it."""
        c = self.db()
        q = ("SELECT kind, MAX(COALESCE(peak_mb, 0), mem) FROM jobs WHERE state='failed' AND error LIKE ? "
             "AND finished > ? AND " + ("substr(kind, 1, ?) = ?" if family else "kind = ?"))
        args = [f"%{OOM_ERROR}%", time.time() - 14 * 86400] + ([len(kind), kind] if family else [kind])
        return max((m for k, m in c.execute(q, args)
                    if not family or len(k) == len(kind) or k[len(kind)] in "_-."), default=0)

    def cancel(self, job_id: str) -> dict | None:
        r = self.db().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if r is None:
            return None
        if r["state"] in FINAL:
            return {"id": job_id, "state": r["state"]}
        if self.update(job_id, ACTIVE, state="cancelled", finished=time.time()) and r["nomad_id"]:
            # Keep what it printed so far (the purge takes the Nomad alloc and its logs).
            self.keep_logs(r)
            self.purge(r["nomad_id"])
        log("cancelled", job_id)
        return {"id": job_id, "state": "cancelled"}

    def cancel_group(self, group: str) -> list[dict]:
        ids = [r["id"] for r in self.db().execute(
            f"SELECT id FROM jobs WHERE grp=? AND state IN ({','.join('?' * len(ACTIVE))})", (group, *ACTIVE))]
        return [self.cancel(i) for i in ids]

    def keep_logs(self, r) -> tuple[str | None, str | None]:
        """Save a still-live allocation's output (before its Nomad job is
        purged) and return the (stdout, stderr) tails. Never raises."""
        try:
            alloc_id = r["alloc_id"]
            if not alloc_id and r["nomad_id"]:
                allocs = self.nomad._req(
                    "GET", f"/v1/job/{urllib.parse.quote(r['nomad_id'], safe='')}/allocations") or []
                if allocs:
                    alloc_id = max(allocs, key=lambda x: x.get("CreateIndex", 0))["ID"]
            if not alloc_id:
                return None, None
            saved = self.save_logs(r["id"], alloc_id, r["attempts"] or 1)
            out = saved["stdout"] if "stdout" in saved else self.logs(alloc_id, "stdout")
            err = saved["stderr"] if "stderr" in saved else self.logs(alloc_id, "stderr")
            self.db().execute("UPDATE jobs SET stdout_tail=?, stderr_tail=?, alloc_id=? WHERE id=?",
                              (out, err, alloc_id, r["id"]))
            return out, err
        except Exception as e:
            log("keep logs", r["id"], "failed:", repr(e))
            return None, None

    def time_out(self, r, alloc: dict, started: float, now: float) -> None:
        """Running longer than its limit: stop it, keep its logs, fail it (no retry)."""
        limit = float(r["timeout_s"])
        ran = now - started
        msg = f"timed out after {fmt_s(ran)} (limit {fmt_s(limit)}); resubmit with a bigger --timeout"
        if not self.update(r["id"], ("dispatched", "running"), state="failed", finished=now,
                           started=started, run_s=ran, error=msg, alloc_id=alloc["ID"]):
            return
        out, err = self.keep_logs({**dict(r), "alloc_id": alloc["ID"]})
        self.purge(r["nomad_id"])
        hist = json.loads((r["attempt_log"] if "attempt_log" in r.keys() else None) or "[]")
        hist.append({"attempt": r["attempts"], "node": r["node"], "exit": None, "started": started,
                     "finished": now, "retried": False, "timed_out": True, "why": msg,
                     "stderr_tail": (err or "")[-500:]})
        self.update(r["id"], ("failed",), attempt_log=json.dumps(hist), tried=json.dumps(
            sorted(set(json.loads(r["tried"] or "[]")) | {r["node"]})))
        self.db().execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (r["id"], r["attempts"], r["kind"], r["node"], started, now, ran,
                           None, None, None, None))
        log("timed out", r["id"], "on", r["node"], msg)

    def live_logs(self, alloc_id: str, kind: str, offset: int):
        """Nomad's log for a still-running allocation, from byte `offset`."""
        url = (f"{self.nomad.addr}/v1/client/fs/logs/{alloc_id}"
               f"?task=main&type={kind}&plain=true&origin=start&offset={int(offset)}")
        req = urllib.request.Request(url)
        if getattr(self.nomad, "token", None):
            req.add_header("X-Nomad-Token", self.nomad.token)
        return urllib.request.urlopen(req, timeout=20)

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
        if not self.all_nodes:          # just started: track() needs the laptops' sizes
            self.all_nodes = self.snapshot(now)
        self.track(now)
        all_nodes = self.snapshot(now)
        self.lease_tick(now)
        self.maint_tick(now)
        self.feed_fillers(now)
        held = self.leased_nodes() | set(self.maint_nodes())
        for node in set(self.maint_nodes()):     # draining for maintenance: a filler never ends by itself
            self.drop_fillers(node, "laptop going into maintenance")
        avail = self.daily_available(now)
        gpu_has, gpu_ok = self.daily_gpu(now)
        for n in all_nodes:
            if n.role == "daily":
                n.cpu_ok = n.name in avail
                n.gpu = n.gpu or n.name in gpu_has
                n.gpu_ok = n.name in gpu_ok
        # Daily laptops (the Mac, deb) join the pool while their user is away (CPU
        # jobs) or their GPU is free (--gpu jobs).
        nodes = [n for n in all_nodes if n.name not in held
                 and (n.role != "daily" or n.cpu_ok or n.gpu_ok)]
        for n in all_nodes:
            n.heat_speed = heathub.speed_now(self, n.name, n.cores, now)
        with self.lock:
            self.nodes = nodes
            self.all_nodes = all_nodes
        planned = heathub.hold_back(self, nodes, now)      # every step, so a quiet queue still cools the gate
        self.note_seen(all_nodes, now)
        rows = {r["id"]: r for r in self.db().execute("SELECT * FROM jobs WHERE state='queued'")}
        for jid, r in list(rows.items()):        # waiting for its laptop to come back with a snapshot
            if r["back_by"]:
                if r["back_by"] > now:
                    del rows[jid]                # don't place it: a fresh start would delete the snapshot
                else:
                    self.update(jid, ("queued",), back_by=None, only=None, why=None)
                    del rows[jid]                # next round, anywhere
        if not rows:
            self.starved = []
            return
        # Real memory: a laptop can't take more than it has free right now, measured
        # (booked figures can be off either way; this is the safety net for booking
        # learned peaks below instead of what jobs ask for).
        measured: dict[str, int] = {}
        for n in nodes:
            hw = self.hw.get(n.name) or {}
            if n.role != "daily" and hw.get("mem_avail_gb") is not None and now - (hw.get("at") or 0) < 180:
                # BOINC's memory counts as free: its governor pauses it (tasks leave
                # memory) as soon as a new lb job starts or free RAM runs low
                avail_mb = (hw["mem_avail_gb"] + (hw.get("boinc_mem_gb") or 0)) * 1024
                measured[n.name] = int(avail_mb) - REAL_MEM_HEADROOM_MB
                n.mem_free = min(n.mem_free, measured[n.name])
        # A laptop too hot for its speed cap to cool takes fewer new jobs (copies: status and
        # the dashboard keep the real free room).
        for i, (n, p) in enumerate(zip(nodes, planned)):
            if p is not n:
                nodes[i] = dataclasses.replace(p, mem_free=n.mem_free)
        # Fillers (BOINC): real jobs see the room fillers hold as free (a filler is
        # stopped for them); fillers get only what is really free, after real jobs.
        fill_rows = {jid: r for jid, r in rows.items() if "filler" in r.keys() and r["filler"]}
        for jid in fill_rows:
            del rows[jid]
        fill_on: dict[str, list] = {}
        for fr in self.db().execute("SELECT * FROM jobs WHERE filler=1 AND state IN ('dispatched','running')"):
            fill_on.setdefault(fr["node"], []).append(fr)
        real = {n.name: (n.cpu_free, n.mem_free) for n in nodes}
        # plan on copies: the shared Node records (status, dashboard) keep the real free room
        nodes = [dataclasses.replace(n) if n.name in fill_on else n for n in nodes]
        for n in nodes:
            for fr in fill_on.get(n.name, []):
                n.cpu_free += fr["cpu_book"] or fr["cpu"]     # what it was booked at, not asked for
                n.mem_free = min(n.mem_free + (fr["mem_book"] or fr["mem"]), measured.get(n.name, 1 << 30))
        fits: dict[str, int | None] = {}
        self._book: dict[str, int] = {}
        self._book_cpu: dict[str, int] = {}
        queue = []
        for r in rows.values():
            j = job_from_row(r)
            # Book what this kind really uses (Google Autopilot style; mem_fit),
            # when that's under its --mem. Its limit stays its --mem.
            if r["kind"] not in fits:
                fits[r["kind"]] = self.mem_fit(r["kind"])
            resuming = r["resume"] or r["mem_full"]        # or killed for memory before: book all it may use
            if LEARNED_BOOKING and not resuming and fits[r["kind"]] and fits[r["kind"]] < j.mem and not j.exclusive:
                j.mem = fits[r["kind"]]
            self._book[r["id"]] = j.mem
            if LEARNED_BOOKING and not j.exclusive and not j.gpu:
                ck = ("cpu", r["kind"])
                if ck not in fits:
                    fits[ck] = self.cpu_fit(r["kind"], max((n.cores or n.cpu_total / 1000) for n in nodes) if nodes else 8)
                capped = ("cpu_limit" not in r.keys()) or r["cpu_limit"] != "none"
                want = min(fits[ck], j.cpu) if (fits[ck] and capped) else fits[ck]   # capped: can't use more
                if want and want != j.cpu:
                    j.cpu = want
                    self._book_cpu[r["id"]] = j.cpu
            tried = set(json.loads(r["tried"] or "[]"))
            # Avoid laptops it failed on, unless that leaves nowhere at all.
            if not j.only and any(eligible(j, n) for n in nodes if n.name not in tried):
                j.avoid = tried
            # Laptops the job said it can't run on (exit 75): never, even if nowhere else is free.
            j.avoid |= self.cannot_now(r, now)
            queue.append(j)
        decisions = plan(queue, nodes, self.history(), now, self.speeds, self.usage(now)) if queue else []
        self.note_starved(decisions, rows, now)
        # Real jobs placed where they need a filler's room: that filler gives way first.
        by_id = {j.id: j for j in queue}
        placed: dict[str, list[int]] = {}
        for d in decisions:
            if d.node:
                j = by_id[d.job]
                c = whole(j, next(n for n in nodes if n.name == d.node))
                t = placed.setdefault(d.node, [0, 0])
                t[0] += c.cpu
                t[1] += c.mem
        hold = getattr(self, "_filler_hold", {})
        self._filler_hold = hold
        for node, (c, m) in placed.items():
            if fill_on.get(node) and (c > real.get(node, (0, 0))[0] or m > real.get(node, (0, 0))[1]):
                self.drop_fillers(node, "a job needs its room")
                hold[node] = now + FILLER_HOLD_S
                fill_on.pop(node)
        for jid, r in fill_rows.items():
            node = r["only"]
            n = next((x for x in nodes if x.name == node), None)
            cpu_free, mem_free = real.get(node, (0, 0))
            cores = min(r["cpu"], int(cpu_free // CPU_PER_CORE) * CPU_PER_CORE)
            mem = min(r["mem"], mem_free - 1024)
            if n is None or fill_on.get(node) or node in placed or hold.get(node, 0) > now \
                    or cores < CPU_PER_CORE or mem < 512:
                self.update(jid, ("queued",), why="filler: waits for spare cores on " + str(node))
                continue
            self._book[jid] = mem
            self._book_cpu[jid] = cores
            decisions.append(Decision(job=jid, node=node, est=None))
            rows[jid] = r
        gpu_placed: set[str] = set()
        todo: list[tuple] = []
        for d in decisions:
            r = rows[d.job]
            opts = json.dumps([est_dict(e) for e in d.options])
            if d.node and r["gpu"]:
                if d.node in gpu_placed:       # one GPU job at a time per laptop
                    d.node = None
                else:
                    gpu_placed.add(d.node)
            if d.node:
                todo.append((r, d, opts))
            else:
                self.update(d.job, ("queued",), estimate=json.dumps(est_dict(d.est)),
                            estimates=opts, held_for=d.held_for,
                            why=self.why_waiting(r, d, all_nodes, nodes))
        if len(todo) > 1:      # each is a Nomad POST: send a burst in parallel, not one by one
            with concurrent.futures.ThreadPoolExecutor(min(DISPATCH_THREADS, len(todo))) as ex:
                list(ex.map(lambda t: self.dispatch(*t), todo))
        else:
            for t in todo:
                self.dispatch(*t)

    def dispatch(self, r, d: Decision, opts: str) -> None:
        attempt = (r["attempts"] or 0) + 1
        # GPU jobs are lbs-gpu-...: the idle watcher on deb tells them apart (never paused).
        nomad_id = f"{NOMAD_PREFIX}{'gpu-' if r['gpu'] else ''}{r['id']}-{attempt}"
        try:
            n = next((n for n in self.nodes if n.name == d.node), None)
            book = getattr(self, "_book", {}).get(r["id"]) or r["mem"]
            ex = bool("exclusive" in r.keys() and r["exclusive"] and n)
            if ex:
                book = n.mem_total
            book_cpu = n.cpu_total if ex else getattr(self, "_book_cpu", {}).get(r["id"])
            res = self.nomad.submit(nomad_job(r, d.node, nomad_id, n.mhz_per_core if n else CPU_PER_CORE,
                                              daily=bool(n and n.role == "daily"), book_mb=book,
                                              book_cpu=book_cpu))
        except Exception as e:
            log("dispatch", r["id"], "to", d.node, "failed:", e)
            return
        ok = self.update(r["id"], ("queued",), state="dispatched", node=d.node, nomad_id=nomad_id,
                         alloc_id=None, attempts=attempt, dispatched=time.time(), held_for=None, mem_book=book, cpu_book=book_cpu,
                         estimate=json.dumps(est_dict(d.est)), estimates=opts)
        if not ok:      # cancelled while we were sending it
            self.purge(nomad_id)
            return
        log("dispatched", r["id"], "->", d.node, "eval", (res or {}).get("EvalID", "?")[:8],
            "est", est_dict(d.est))

    def snapshot(self, now: float) -> list[Node]:
        nomad = self.nomad
        # Leases whose drain Nomad had been told of before this list was made (lease_tick).
        self.drains_listed = {r["id"] for r in self.db().execute("SELECT id FROM leases WHERE state='draining'")}
        raw = nomad._req("GET", "/v1/nodes?resources=true")
        self.raw_nodes = raw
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
        # Alive = Nomad hears from it, even when it may not take jobs (leased, maintenance):
        # else a leased laptop looks DOWN to the alerts (numbat, 26 Dec 2026).
        self.heard = {n["Name"] for n in raw if n.get("Status") == "ready"}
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
        base = f"/v1/client/fs/logs/{alloc_id}?task=main&type={kind}&plain=true"
        err = None
        # The end of the log; if Nomad rejects an offset past a short file, read it all.
        for q in (f"&origin=end&offset={TAIL_BYTES}", "&origin=start&offset=0"):
            try:
                return self.nomad.raw("GET", base + q, timeout=10).decode("utf-8", "replace")[-TAIL_BYTES:]
            except Exception as e:
                err = e
        return f"(logs unavailable: {err})"

    def log_path(self, job_id: str, kind: str, attempt: int | None = None) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", job_id) or kind not in ("stdout", "stderr"):
            raise ValueError("bad job id or log type")
        suffix = f".a{int(attempt)}" if attempt else ""
        return os.path.join(self.state_dir, "logs", f"{job_id}{suffix}.{kind}")

    def save_logs(self, job_id: str, alloc_id: str, attempt: int | None = None) -> dict[str, str]:
        """Stream a finished allocation's full stdout/stderr (up to LOG_CAP each)
        into state_dir/logs/<job>.<type>, the latest attempt overwriting older
        ones. Returns {type: tail} for what was saved."""
        tails: dict[str, str] = {}
        os.makedirs(os.path.join(self.state_dir, "logs"), mode=0o750, exist_ok=True)
        for kind in ("stdout", "stderr"):
            path = self.log_path(job_id, kind)
            url = (f"{self.nomad.addr}/v1/client/fs/logs/{alloc_id}"
                   f"?task=main&type={kind}&plain=true&origin=start&offset=0")
            req = urllib.request.Request(url)
            if getattr(self.nomad, "token", None):
                req.add_header("X-Nomad-Token", self.nomad.token)
            try:
                n, truncated = 0, False
                with urllib.request.urlopen(req, timeout=30) as resp, open(path + ".part", "wb") as f:
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        if n + len(chunk) > LOG_CAP:
                            f.write(chunk[:LOG_CAP - n])
                            truncated = True
                            break
                        f.write(chunk)
                        n += len(chunk)
                    if truncated:
                        f.write(f"\n[lb-sched: log cut at {LOG_CAP // 2**20} MB]\n".encode())
                os.replace(path + ".part", path)
                if attempt:
                    # Every attempt is kept as <job>.a<N>.<type>; <job>.<type> is the latest.
                    keep = self.log_path(job_id, kind, attempt)
                    try:
                        os.remove(keep)
                    except OSError:
                        pass
                    os.link(path, keep)
                with open(path, "rb") as f:
                    f.seek(max(os.path.getsize(path) - TAIL_BYTES, 0))
                    tails[kind] = f.read().decode("utf-8", "replace")
            except Exception as e:
                log("save logs", job_id, kind, "failed:", e)
                try:
                    os.remove(path + ".part")
                except OSError:
                    pass
        return tails

    def expire_logs(self, now: float) -> None:
        d = os.path.join(self.state_dir, "logs")
        try:
            names = os.listdir(d)
        except OSError:
            return
        for name in names:
            p = os.path.join(d, name)
            try:
                if now - os.path.getmtime(p) > LOG_KEEP_S:
                    os.remove(p)
            except OSError:
                pass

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
                lim = r["timeout_s"] if "timeout_s" in r.keys() else None
                t0 = r["started"] or started
                if lim and t0 and now - t0 > lim:       # time lost to a heat cap doesn't count
                    lim /= heathub.mean_speed(self, r["node"], t0, now)
                if lim and t0 and cs == "running" and now - t0 > lim:
                    self.time_out(r, a, t0, now)
                    continue
                if r["state"] == "dispatched" and (started or cs == "running"):
                    self.update(r["id"], ("dispatched",), state="running", alloc_id=a["ID"],
                                started=started or now)
                elif not r["alloc_id"]:
                    self.update(r["id"], ACTIVE, alloc_id=a["ID"])
                continue
            if cs not in ("complete", "failed", "lost"):
                continue
            if cs == "lost" and self.may_have_reboot_snap(r, now):
                self.purge(r["nomad_id"])
                self.update(r["id"], ("dispatched", "running"), state="queued",
                            attempts=max((r["attempts"] or 1) - 1, 0), only=r["node"], back_by=now + SNAP_WAIT_S,
                            nomad_id=None, alloc_id=None, started=None,
                            why=f"{r['node']} dropped off the network; waiting up to {fmt_s(SNAP_WAIT_S)} "
                                "for it to come back with this job's snapshot")
                log("lost", r["id"], "on", r["node"], "- waiting for its snapshot")
                continue
            if a.get("DesiredStatus") in ("stop", "evict") and cs != "complete":
                # Stopped by Nomad (node drained for a lease, or lost): not the
                # job's fault, so it doesn't use up an attempt.
                self.purge(r["nomad_id"])
                tried = sorted(set(json.loads(r["tried"] or "[]")) | {r["node"]})
                self.update(r["id"], ("dispatched", "running"), state="queued", tried=json.dumps(tried),
                            attempts=max((r["attempts"] or 1) - 1, 0), node=None, nomad_id=None,
                            alloc_id=None, started=None)
                log("stopped by Nomad", r["id"], "on", r["node"], "- requeued")
                continue
            finished = nomad_time(task.get("FinishedAt")) or now
            code = None
            for ev in task.get("Events") or []:
                if ev.get("Type") == "Terminated":
                    code = int((ev.get("Details") or {}).get("exit_code", ev.get("ExitCode", 0)) or 0)
            ok = cs == "complete" and (code in (None, 0))
            self.finish(r, ok=ok, alloc=a, started=started, finished=finished, code=code, now=now,
                        error=None if ok else (
                            f"{cs}, exit {code}" + (f": killed, most likely for using more than its --mem "
                                                    f"{r['mem']} MB (limit {r['mem'] + max(256, r['mem'] // 10)} MB); "
                                                    "resubmit with a bigger --mem" if code == 137 else "")),
                        client_status=cs)

    def finish(self, r, ok: bool, now: float, alloc: dict | None = None, started: float | None = None,
               finished: float | None = None, code: int | None = None, error: str | None = None,
               client_status: str = "") -> None:
        out = err = None
        attempt = r["attempts"] or 1
        if alloc:
            # Keep the whole output on the hub (the Nomad alloc and its logs go
            # with the purge below); the DB keeps only the tails.
            saved = self.save_logs(r["id"], alloc["ID"], attempt)
            out = saved.get("stdout") if "stdout" in saved else self.logs(alloc["ID"], "stdout")
            err = saved.get("stderr") if "stderr" in saved else self.logs(alloc["ID"], "stderr")
        if not ok:          # a success is recorded first: stopped in between, it would be "disappeared" and run again
            self.purge(r["nomad_id"])
        peaks = [int(x) for x in PEAK_RE.findall(err or "")]
        if peaks:
            self.db().execute("UPDATE jobs SET peak_mb=MAX(COALESCE(peak_mb, 0), ?) WHERE id=?", (max(peaks), r["id"]))
        cpu = CPU_RE.findall(err or "")
        if cpu and int(cpu[-1][1]) >= 30:          # too short a run says little about its CPU
            self.db().execute("UPDATE jobs SET cores_used=? WHERE id=?",
                              (round(int(cpu[-1][0]) / int(cpu[-1][1]), 2), r["id"]))
        disk, cache = DISK_RE.findall(err or ""), CACHE_RE.findall(err or "")
        if disk:
            self.db().execute("UPDATE jobs SET read_mb=?, wrote_mb=? WHERE id=?", (int(disk[-1][0]), int(disk[-1][1]), r["id"]))
        if cache:
            self.db().execute("UPDATE jobs SET cache_hits=?, cache_misses=? WHERE id=?",
                              (cache.count("hit"), cache.count("miss"), r["id"]))
        est = json.loads(r["estimate"] or "null") or {}
        wall = (finished - started) if (started and finished) else None
        if wall is not None:
            heat = heathub.mean_speed(self, r["node"], started, finished)
            if heat < 0.995:
                self.db().execute("UPDATE jobs SET heat_speed=? WHERE id=?", (round(heat, 3), r["id"]))
            # Learn the full-speed time: run_s() slows it again by whatever cap is on then.
            learned = learned_run(wall, float(est.get("transfer", 0))) * heat
            self.db().execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (r["id"], r["attempts"], r["kind"], r["node"], started, finished, wall,
                               learned if ok else None, code, est.get("run"), est.get("transfer")))
            if ok:
                self.learn(r["kind"], r["node"], learned)
                if r["est_s"]:
                    self.learn(r["kind"] + RATIO_SUFFIX, r["node"], learned / float(r["est_s"]))
        if ok:
            for key, size in json.loads(r["needs"] or "{}").items():
                self.db().execute("INSERT OR REPLACE INTO cache VALUES (?,?,?,?)", (r["node"], key, size, now))
            self.update(r["id"], ("dispatched", "running"), state="done", exit_code=code or 0, error=None,
                        started=started, finished=finished, run_s=wall, stdout_tail=out, stderr_tail=err,
                        alloc_id=alloc["ID"] if alloc else r["alloc_id"])
            self.purge(r["nomad_id"])
            log("done", r["id"], "on", r["node"], f"{wall:.1f}s" if wall is not None else "", "est", est.get("run"))
            return
        tried = sorted(set(json.loads(r["tried"] or "[]")) | {r["node"]})
        keys = r.keys()
        if code == EXIT_PAUSED and PAUSE_MARK in (err or ""):
            # Frozen to disk for memory on r["node"]: resume there, with more memory, as
            # soon as it fits. Not counted as an attempt; the snapshot is on that laptop.
            hist = json.loads((r["attempt_log"] if "attempt_log" in keys else None) or "[]")
            node = next((n for n in (self.all_nodes or self.nodes) if n.name == r["node"]), None)
            # its limit is --mem + 10 %, and must stay 1.5 GB under the laptop's RAM
            room = int((node.mem_total - 1536) / 1.1) if node else 0
            new_mem = min(max(int(r["mem"] * 1.5), r["mem"] + 1024), room) if room else int(r["mem"] * 1.5)
            pressure = PRESSURE_MARK in (err or "")
            if pressure:
                new_mem = r["mem"]           # it was within its --mem; resumes booked in full (no learned discount)
            pauses = sum(1 for h in hist if h.get("paused"))
            hist.append({"attempt": attempt, "node": r["node"], "exit": code, "started": started,
                         "finished": finished or now, "paused": True, "lost_s": 0,
                         "why": f"paused for memory at --mem {r['mem']} MB; resuming on {r['node']} with {new_mem} MB",
                         "stderr_tail": (err or "")[-500:]})
            if (new_mem > r["mem"] or pressure) and pauses < 4:
                self.update(r["id"], ("dispatched", "running"), state="queued", attempts=max(attempt - 1, 0),
                            mem=new_mem, only=r["node"], resume=1, nomad_id=None, alloc_id=None, started=None,
                            error=f"paused for memory on {r['node']} (used more than --mem {r['mem']} MB); "
                                  f"resumes there from its snapshot with --mem {new_mem} MB",
                            stdout_tail=out, stderr_tail=err, attempt_log=json.dumps(hist))
                log("paused", r["id"], "on", r["node"], "- resume with --mem", new_mem)
            else:
                self.update(r["id"], ("dispatched", "running"), state="failed", exit_code=137, started=started,
                            finished=finished or now, run_s=wall,
                            error=f"killed: needs more memory than {r['node']} can give ({r['mem']} MB of "
                                  f"{node.mem_total if node else '?'} MB); resubmit with a bigger --mem on a bigger laptop",
                            stdout_tail=out, stderr_tail=err, attempt_log=json.dumps(hist))
            return
        if code == EXIT_CANT_RUN_HERE:
            cannot = sorted(self.cannot_now(r, now) | {r["node"]})
            cannot_at = {**json.loads(r["cannot_at"] or "{}"), r["node"]: now}
            hist = json.loads((r["attempt_log"] if "attempt_log" in keys else None) or "[]")
            again = len(cannot) < MAX_CANT_RUN
            hist.append({"attempt": attempt, "node": r["node"], "exit": code, "started": started,
                         "finished": finished or now, "retried": again,
                         "why": f"exit 75: can't run on {r['node']} (not counted as an attempt)",
                         "stderr_tail": (err or "")[-500:]})
            if again:
                self.update(r["id"], ("dispatched", "running"), state="queued", cannot=json.dumps(cannot),
                            cannot_at=json.dumps(cannot_at),
                            attempts=max(attempt - 1, 0), node=None, nomad_id=None, alloc_id=None,
                            started=None, error=f"can't run on {', '.join(cannot)} (exit 75)",
                            stdout_tail=out, stderr_tail=err, attempt_log=json.dumps(hist))
                log("cant-run-here", r["id"], "on", r["node"], "- rescheduling elsewhere")
            else:
                self.update(r["id"], ("dispatched", "running"), state="failed", cannot=json.dumps(cannot),
                            exit_code=code, started=started, finished=finished or now, run_s=wall,
                            error=f"exit 75 on {len(cannot)} laptops ({', '.join(cannot)}): giving up",
                            stdout_tail=out, stderr_tail=err, attempt_log=json.dumps(hist))
            return
        retries = (r["retries"] if "retries" in keys else 0) or 0
        infra = is_infra_failure(code, client_status)
        more: dict = {}
        oom = next((ln.strip() for ln in (err or "").splitlines() if ln.startswith(OOM_MARK)), None)
        if oom:
            # Over its --mem: once more with twice as much (all of it booked), then it is final.
            error = oom[len("lb: "):]
            top = max((n.mem_total for n in (self.all_nodes or self.nodes)
                       if n.role != "daily" and r["only"] in (None, "", n.name)), default=0)
            more["mem"] = min(r["mem"] * 2, int((top - 1536) / 1.1))      # its limit is --mem + 10 %, 1.5 GB under the RAM
            retry = r["mem_full"] != 2 and more["mem"] > r["mem"] * 1.1
            why = f"exit {code}: {error}" + (f"; once more with --mem {more['mem']} MB" if retry else "")
        elif infra:
            if code == 137:          # killed outright, maybe because the laptop ran short: book all of its --mem
                more["mem"] = r["mem"]
            retry = attempt < max(MAX_ATTEMPTS, 1 + retries)
            why = f"infrastructure failure ({error})"
        else:
            retry = attempt < 1 + retries
            why = f"exit {code}" + (f", --retries {retries}" if retries else " (the job's own result: not retried)")
        hist = json.loads((r["attempt_log"] if "attempt_log" in keys else None) or "[]")
        hist.append({"attempt": attempt, "node": r["node"], "exit": code, "started": started,
                     "finished": finished or now, "retried": retry, "why": why,
                     "stderr_tail": (err or "")[-500:]})
        if retry:
            self.update(r["id"], ("dispatched", "running"), state="queued", tried=json.dumps(tried),
                        node=None, nomad_id=None, alloc_id=None, started=None, error=error,
                        **({**more, "mem_full": 2 if oom else 1} if more else {}),   # 1: book all of its --mem; 2: raised once
                        stdout_tail=out, stderr_tail=err, attempt_log=json.dumps(hist))
            log("failed", r["id"], "on", r["node"], error, "- retrying elsewhere:", why)
        else:
            self.update(r["id"], ("dispatched", "running"), state="failed", tried=json.dumps(tried),
                        exit_code=code, started=started, finished=finished or now, run_s=wall,
                        error=(error if oom else
                               f"{error}: {(err or '').strip()[-500:]}" if (err or "").strip() else
                               f"{error}, no stderr; last stdout: {((out or '').strip().splitlines() or [''])[-1][:200]}"),
                        stdout_tail=out, stderr_tail=err, attempt_log=json.dumps(hist))
            log("failed", r["id"], "on", r["node"], error, "- giving up")

    def run_forever(self) -> None:
        last_expire = 0.0
        while True:
            t = time.time()
            try:
                self.step()
            except Exception as e:      # Nomad restarting, network blip: keep going
                log("step failed:", repr(e))
            if t - last_expire > 600:
                self.expire_logs(t)
                last_expire = t
            if t - getattr(self, "_last_load", 0) >= LOAD_EVERY_S:
                self._last_load = t
                try:
                    self.load_tick(t)
                except Exception as e:
                    log("load tick failed:", repr(e))
            if t - getattr(self, "_last_alert", 0) > 30:
                self._last_alert = t
                try:
                    self.alert_tick(t)
                except Exception as e:
                    log("alert tick failed:", repr(e))
            self.wait_for_next(t)

    def wait_for_next(self, t: float) -> None:
        """Sleep until the next step: LOOP_S after the last, or earlier when a job
        was submitted (woken by enqueue) - after a short wait for the rest of a
        burst, and never closer than MIN_STEP_GAP_S to the last step."""
        deadline = t + LOOP_S
        if self.wake.wait(max(0.0, deadline - time.time())):
            time.sleep(COALESCE_S)
            self.wake.clear()
            gap = t + MIN_STEP_GAP_S - time.time()
            if gap > 0:
                time.sleep(gap)
        elif time.time() - t > LOOP_S:       # the step itself was slow: still breathe
            time.sleep(0.5)


    # ---------------------------------------------------------------- daily laptops
    # The Mac and deb run lb/idle.py: it reports every few seconds whether the
    # user is away (and the machine fit: AC, RAM, disk, GPU), pauses our jobs
    # there the moment the user comes back, and asks for a preemption when the
    # user's own use gets heavy or a pause lasts too long.
    def daily_report(self, node: str, body: dict) -> dict:
        battery = body.pop("battery_health", None)      # a few times a day (lb/idle.py)
        if isinstance(battery, dict):
            heathub.put_battery(self, node, battery, time.time())
        state = str(body.get("state") or "unknown")[:20]
        avail = bool(body.get("available"))
        reason = str(body.get("reason") or "")[:200]
        now = time.time()
        old = self.db().execute("SELECT state, available FROM daily WHERE node=?", (node,)).fetchone()
        self.db().execute("INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,?)",
                          (node, state, int(avail), reason, json.dumps(body)[:4000], now))
        if old is None or old["state"] != state or bool(old["available"]) != avail:
            log("daily", node, state, "available" if avail else "not available", reason)
        return {"node": node, "state": state, "available": avail, "mode": self.daily_modes().get(node, "auto"),
                "reserved": self.reservations().get(node)}

    def daily_modes(self) -> dict[str, str]:
        """Fred's switch per daily laptop (dashboard): auto (idle-only, the default),
        on (take jobs even while he uses it; its watcher stops pausing them) or off
        (no jobs at all), or reserved (no new jobs; running ones finish; for someone
        working on it over SSH; ends by itself, see reservations()). <state>/daily_mode.json."""
        modes = self._switches()
        for node in self.reservations():
            modes[node] = "reserved"
        return modes

    def _switches(self) -> dict[str, str]:
        """The saved switches alone, reservations not laid over them."""
        try:
            return {k: v for k, v in json.load(open(os.path.join(self.state_dir, "daily_mode.json"))).items()
                    if v in ("on", "off")}
        except (OSError, ValueError):
            return {}

    def reservations(self, now: float | None = None) -> dict[str, dict]:
        """Live reservations {node: {by, note, since, until}} (<state>/daily_reserve.json)."""
        now = now or time.time()
        try:
            r = json.load(open(os.path.join(self.state_dir, "daily_reserve.json")))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in r.items() if v.get("until", 0) > now}

    def _save_reservations(self, r: dict) -> None:
        path = os.path.join(self.state_dir, "daily_reserve.json")
        with open(path + ".tmp", "w") as f:
            json.dump(r, f)
        os.replace(path + ".tmp", path)

    def set_daily_mode(self, node: str, mode: str, who: str, hours: float | None = None,
                       note: str = "") -> dict:
        with self.lock:
            daily = {n.name for n in self.all_nodes if n.role == "daily"}
        # ...or one that has reported before and is away now (reserve it before it's back)
        daily |= {r[0] for r in self.db().execute("SELECT node FROM daily")}
        if node not in daily:
            raise ValueError(f"node must be a daily laptop: {sorted(daily)}")
        if mode not in ("auto", "on", "off", "reserved"):
            raise ValueError("mode: auto | on | off | reserved")
        res = self.reservations()
        if mode == "reserved":
            hours = float(hours or 4)
            if not 0 < hours <= 72:
                raise ValueError("hours: more than 0, at most 72")
            now = time.time()
            res[node] = {"by": who, "note": str(note)[:200], "since": now, "until": now + hours * 3600}
            self._save_reservations(res)
            log("daily reserved", node, f"{hours:g}h", "by", who, note)
            self.wake.set()
            return {"node": node, "mode": "reserved", **res[node],
                    "note": res[node]["note"], "running_jobs_finish": True}
        if res.pop(node, None) is not None:
            self._save_reservations(res)
        modes = self._switches()
        modes.pop(node, None)
        if mode != "auto":
            modes[node] = mode
        path = os.path.join(self.state_dir, "daily_mode.json")
        with open(path + ".tmp", "w") as f:
            json.dump(modes, f)
        os.replace(path + ".tmp", path)
        log("daily mode", node, mode, "by", who)
        moved = self.preempt(node, f"switched off by {who}", "all")["requeued"] if mode == "off" else []
        self.wake.set()
        return {"node": node, "mode": mode, "requeued": moved}

    def daily_available(self, now: float) -> set[str]:
        off = {k for k, v in self.daily_modes().items() if v in ("off", "reserved")}
        return {r["node"] for r in self.db().execute(
            "SELECT node FROM daily WHERE available=1 AND at > ?", (now - DAILY_STALE_S,))} - off

    def daily_gpu(self, now: float) -> tuple[set[str], set[str]]:
        """(daily laptops with an NVIDIA GPU, those whose GPU can take a --gpu job now).
        Free = the watcher says no one else's CUDA work and the machine is fit, and
        none of our GPU jobs is already there (one at a time)."""
        has, ok = set(), set()
        busy = {r["node"] for r in self.db().execute(
            "SELECT node FROM jobs WHERE gpu=1 AND state IN ('dispatched','running')")}
        for r in self.db().execute("SELECT node, report, at FROM daily WHERE at > ?", (now - DAILY_STALE_S,)):
            try:
                rep = json.loads(r["report"] or "{}")
            except ValueError:
                continue
            if rep.get("gpu_stats"):
                has.add(r["node"])
                if rep.get("gpu_ok") and r["node"] not in busy and \
                        self.daily_modes().get(r["node"]) not in ("off", "reserved"):
                    ok.add(r["node"])
        return has, ok

    def daily_view(self, now: float | None = None) -> dict[str, dict]:
        now = now or time.time()
        out = {}
        for r in self.db().execute("SELECT * FROM daily"):
            d = {"state": r["state"], "available": bool(r["available"]), "reason": r["reason"],
                 "age_s": round(now - r["at"], 1)}
            if r["state"] == "stopped":         # its watcher was stopped on purpose: not a fault
                d.update(available=False, reason=f"{r['reason']} ({fmt_s(now - r['at'])} ago)")
            elif now - r["at"] > DAILY_STALE_S:
                d.update(state="no-report", available=False,
                         reason=f"watcher silent {fmt_s(now - r['at'])} (was {r['state']})")
            try:
                rep = json.loads(r["report"] or "{}")
                d.update({k: rep[k] for k in ("idle_s", "paused_s", "fake", "jobs") if k in rep})
            except ValueError:
                pass
            out[r["node"]] = d
        return out

    def bump(self, job_id: str, who: str) -> dict:
        """Run this queued job next: top priority, and whatever held it back (a hold
        for a snapshot, a booked slot) dropped. It still needs a laptop with room."""
        r = self.db().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not r:
            raise LookupError("no such job")
        if r["state"] != "queued":
            raise ValueError(f"{job_id} is {r['state']}, not queued")
        self.update(job_id, ("queued",), priority=100, held_for=None, back_by=None,
                    why=f"moved to the front by {who}")
        log("bumped", job_id, "by", who)
        self.wake.set()
        return {"id": job_id, "priority": 100}

    EDITABLE = {"name": "name", "kind": "kind", "group": "grp", "cpu": "cpu", "mem": "mem",
                "est_s": "est_s", "timeout_s": "timeout_s", "command": "command"}

    def edit(self, job_id: str, body: dict, who: str) -> dict:
        """Change a queued job in place (same id and history): its command, sizes,
        estimate, kind or group, and/or its place in its owner's queue ("before" or
        "after" another queued job of the same owner and priority). The body must name
        the job's owner: a guard against editing someone else's job by mistake."""
        r = self.db().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not r:
            raise LookupError("no such job")
        if body.get("owner") != r["owner"]:
            raise ValueError(f"{job_id} belongs to owner {r['owner']!r}: pass owner={r['owner']!r} to edit it")
        if r["state"] != "queued":
            raise ValueError(f"{job_id} is {r['state']}: only queued jobs can be edited")
        unknown = set(body) - set(self.EDITABLE) - {"owner", "before", "after"}
        if unknown:
            raise ValueError(f"can't edit {sorted(unknown)}; editable: {sorted(self.EDITABLE)}, before, after")
        lims = {"cpu": (100, 200000, int), "mem": (32, 1000000, int), "est_s": (0.1, 30 * 86400, float),
                "timeout_s": (1, TIMEOUT_MAX_S, float)}
        cols: dict = {}
        for k, col in self.EDITABLE.items():
            if k not in body:
                continue
            v = body[k]
            if k in lims:
                lo, hi, typ = lims[k]
                v = typ(v)
                if not lo <= v <= hi:
                    raise ValueError(f"{k}: {lo}..{hi}")
            elif k == "command":
                if not (isinstance(v, list) and v and all(isinstance(x, str) for x in v)):
                    raise ValueError("command: a non-empty list of strings")
                v = json.dumps(v)
            else:
                v = str(v)[:64] if v else None
                if k in ("name", "kind") and not v:
                    raise ValueError(f"{k} can't be empty")
            cols[col] = v
        if body.get("before") and body.get("after"):
            raise ValueError("before or after, not both")
        ref = body.get("before") or body.get("after")
        if ref:
            t = self.db().execute("SELECT * FROM jobs WHERE id=?", (ref,)).fetchone()
            if not t or t["state"] != "queued" or t["owner"] != r["owner"]:
                raise ValueError(f"{ref}: not a queued job of owner {r['owner']!r}")
            if t["priority"] != r["priority"]:
                raise ValueError(f"{ref} has priority {t['priority']}, this job {r['priority']}: "
                                 "order only counts within one priority")
            # Queue order within a priority is the submitted time: sit between the
            # reference job and its neighbour on that side.
            op, agg = ("<", "MAX") if body.get("before") else (">", "MIN")
            nb = self.db().execute(f"SELECT {agg}(submitted) FROM jobs WHERE state='queued' AND owner=? "
                                   f"AND priority=? AND id NOT IN (?, ?) AND submitted {op} ?",
                                   (r["owner"], r["priority"], job_id, ref, t["submitted"])).fetchone()[0]
            step = -1.0 if body.get("before") else 1.0
            cols["submitted"] = (t["submitted"] + nb) / 2 if nb is not None else t["submitted"] + step
        if not cols:
            raise ValueError("nothing to change")
        if not self.update(job_id, ("queued",), **cols):
            raise ValueError(f"{job_id} left the queue meanwhile")
        log("edited", job_id, "by", who, sorted(cols))
        self.wake.set()
        return {"id": job_id, "changed": sorted(k for k, c in self.EDITABLE.items() if c in cols)
                + (["order"] if "submitted" in cols else [])}

    def again(self, job_id: str, who: str) -> dict:
        """Run a finished, failed or cancelled job again: a new job, same command and sizes."""
        r = self.db().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not r:
            raise LookupError("no such job")
        if r["state"] not in FINAL:
            raise ValueError(f"{job_id} is still {r['state']}")
        spec = {"command": json.loads(r["command"]), "kind": r["kind"], "name": r["name"],
                "cpu": r["cpu"], "mem": r["mem"], "gpu": bool(r["gpu"]), "est_s": r["est_s"],
                "priority": r["priority"], "origin": r["origin"], "battery_ok": bool(r["battery_ok"]),
                "inputs": json.loads(r["inputs"] or "{}"), "needs": json.loads(r["needs"] or "{}"),
                "owner": r["owner"], "os": r["os"], "arch": r["arch"], "daily": bool(r["daily"]),
                "group": r["grp"], "node": r["only"], "exclusive": bool(r["exclusive"]),
                "cpu_limit": r["cpu_limit"] or "cores", "timeout_s": r["timeout_s"]}
        out = self.enqueue({k: v for k, v in spec.items() if v is not None}, who)
        log("again", job_id, "->", out["id"], "by", who)
        return out

    def drop_fillers(self, node: str, reason: str) -> list[str]:
        """Stop the filler jobs on a laptop (a real job needs the room) and put them
        back in the queue. Not a failure, no attempt used: a filler's work (BOINC)
        keeps its own checkpoints."""
        moved = []
        for r in self.db().execute("SELECT * FROM jobs WHERE node=? AND filler=1 AND state IN ('dispatched','running')",
                                   (node,)).fetchall():
            if self.update(r["id"], ("dispatched", "running"), state="queued", node=None, nomad_id=None,
                           alloc_id=None, started=None, attempts=max((r["attempts"] or 1) - 1, 0),
                           held_for=None, why=f"filler: gave way on {node} ({reason})"):
                if r["nomad_id"]:
                    self.purge(r["nomad_id"])
                moved.append(r["id"])
                log("filler gave way", r["id"], "on", node, "-", reason)
        return moved

    def feed_fillers(self, now: float) -> None:
        """Keep one filler job per laptop named in <state>/filler.json:
            {"command": ["/usr/local/bin/lb-boinc-run"], "mem": 3072,
             "nodes": {"possum": 9, "dingo": 8}}          # laptop -> most cores
        A laptop taken out of the file loses its filler."""
        if now - getattr(self, "_fed_at", 0) < FILLER_FEED_S:
            return
        self._fed_at = now
        try:
            cfg = json.load(open(os.path.join(self.state_dir, "filler.json")))
        except (OSError, ValueError):
            cfg = {}
        want = {str(k): int(v) for k, v in (cfg.get("nodes") or {}).items() if int(v) > 0}
        have: dict[str, list] = {}
        for r in self.db().execute("SELECT id, only, state FROM jobs WHERE filler=1 AND state IN ('queued','dispatched','running')"):
            have.setdefault(r["only"], []).append(r)
        for node, rs in have.items():
            if node not in want:
                for r in rs:
                    self.cancel(r["id"])
        for node, cores in want.items():
            if node not in have:
                self.enqueue({"command": cfg.get("command") or ["/usr/local/bin/lb-boinc-run"],
                              "kind": "boinc", "name": f"boinc-{node}", "filler": True, "node": node,
                              "cpu": cores * CPU_PER_CORE, "mem": int(cfg.get("mem") or 3072),
                              "owner": "boinc", "group": "boinc", "est_s": 12 * 3600}, "lb-sched")

    def preempt(self, node: str, reason: str, which: str = "cpu") -> dict:
        """The user of a daily laptop is back for real: take our jobs off it.
        Each goes back in the queue WITHOUT using up an attempt (not the job's
        fault) and the laptop leaves the pool until its watcher says idle again,
        so the requeued job lands elsewhere. Only lbs- jobs placed here."""
        reason = str(reason or "user back")[:200]
        now = time.time()
        if which not in ("cpu", "gpu", "all"):
            raise ValueError("which: cpu | gpu | all")
        if which != "gpu":
            self.db().execute("UPDATE daily SET available=0, state='preempting', reason=?, at=? WHERE node=?",
                              (reason, now, node))
        else:   # GPU wanted by someone else: no new GPU job until the watcher says it's free
            r = self.db().execute("SELECT report FROM daily WHERE node=?", (node,)).fetchone()
            if r:
                rep = json.loads(r["report"] or "{}")
                rep["gpu_ok"] = False
                self.db().execute("UPDATE daily SET report=? WHERE node=?", (json.dumps(rep)[:4000], node))
        cond = {"cpu": " AND gpu=0", "gpu": " AND gpu=1", "all": ""}[which]
        rows = self.db().execute("SELECT * FROM jobs WHERE node=? AND state IN ('dispatched','running')" + cond,
                                 (node,)).fetchall()
        moved = []
        for r in rows:
            hist = json.loads((r["attempt_log"] if "attempt_log" in r.keys() else None) or "[]")
            lost = round(now - r["started"]) if r["started"] else 0
            hist.append({"attempt": r["attempts"], "node": node, "exit": None, "started": r["started"],
                         "finished": now, "retried": True, "preempted": True, "lost_s": lost,
                         "why": f"preempted after {fmt_s(lost)}: {reason}. Restarts from zero unless "
                                "the command resumes from its own checkpoint (not counted as an attempt)"})
            if self.update(r["id"], ("dispatched", "running"), state="queued", node=None, nomad_id=None,
                           alloc_id=None, started=None, attempts=max((r["attempts"] or 1) - 1, 0),
                           preempted=(r["preempted"] or 0) + 1, held_for=None, attempt_log=json.dumps(hist),
                           error=f"preempted on {node} after {fmt_s(lost)} of run: {reason}"):
                if r["started"]:
                    self.db().execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                      (r["id"], r["attempts"], r["kind"], node, r["started"], now,
                                       now - r["started"], None, None, None, None))
                if r["nomad_id"]:
                    self.purge(r["nomad_id"])
                moved.append(r["id"])
                log("preempted", r["id"], "on", node, "-", reason, "- requeued")
        return {"node": node, "requeued": moved}

    def put_bench(self, node: str, text: str) -> dict:
        """A short benchmark the node's idle watcher ran while its user was away."""
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", node) or "cpu1_gbs" not in text:
            raise ValueError("a bench.sh output for a valid node name")
        d = os.path.join(self.uploaded_bench, "results-idle")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"{node}.txt"), "w") as f:
            f.write(text[:20000])
        self.speeds = load_speeds(self.bench_dir, [self.uploaded_bench])
        log("bench from", node, "speeds now", self.speeds)
        return {"node": node, "speed": self.speeds.get(node)}

    # ---------------------------------------------------------------- leases
    # A lease gives one owner a whole laptop (sudo, system changes, reboots).
    # Nomad drains it, then it is theirs until release or expiry. Then it is
    # "dirty" (no shared jobs; the same owner may lease it again as it is)
    # until lb/lease.py decides KEEP / RESTORE / WIPE and acts.
    def lease_row(self, node: str):
        return self.db().execute(
            f"SELECT * FROM leases WHERE node=? AND state IN ({','.join('?' * len(LEASE_HELD))}) "
            "ORDER BY id DESC LIMIT 1", (node, *LEASE_HELD)).fetchone()

    def must_lease(self, node: str):
        r = self.lease_row(node)
        if r is None:
            raise NotFound(f"{node} has no lease")
        return r

    # ---------------------------------------------------------------- maintenance
    # Planned work on a laptop (BIOS change, upgrades, reboot). From due - lead the
    # laptop takes no new jobs; its running jobs finish. Empty -> "ready". Then
    # start -> done (a repeating task books its next date) and it rejoins the pool.
    MAINT_OPEN = ("scheduled", "draining", "ready", "in_progress")

    def maint_add(self, body: dict, who: str) -> list[dict]:
        nodes = body.get("node")
        if nodes == "all":
            with self.lock:
                nodes = [n.name for n in self.all_nodes if n.role != "daily"]
        elif isinstance(nodes, str):
            nodes = [nodes]
        with self.lock:
            known = {n.name for n in self.all_nodes}
        if not nodes or any(n not in known for n in nodes):
            raise ValueError(f"node must be one of {sorted(known)} or 'all'")
        task = str(body.get("task") or "").strip()[:200]
        if not task:
            raise ValueError("say what the maintenance is (task)")
        now = time.time()
        due = float(body.get("due") or now)
        lead = float(body.get("lead_s") if body.get("lead_s") is not None else 3600)
        every = float(body.get("every_s") or 0) or None
        out = []
        for n in nodes:
            c = self.db().execute(
                "INSERT INTO maint(node, task, due, lead_s, every_s, state, note, created, updated) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (n, task, due, lead, every, "scheduled", f"by {who}", now, now))
            out.append(self.maint_row(c.lastrowid))
            log("maintenance", n, task, "due", time.strftime("%d %b %H:%M", time.localtime(due)))
        self.maint_tick(now)
        return [self.maint_row(o["id"]) for o in out]

    def maint_row(self, mid: int) -> dict:
        r = self.db().execute("SELECT * FROM maint WHERE id=?", (mid,)).fetchone()
        if r is None:
            raise LookupError(f"no maintenance #{mid}")
        d = dict(r)
        d["running_jobs"] = self.db().execute(
            "SELECT COUNT(*) FROM jobs WHERE node=? AND state IN ('dispatched','running')", (r["node"],)).fetchone()[0]
        return d

    def maint_tick(self, now: float) -> None:
        for r in self.db().execute(
                "SELECT * FROM maint WHERE state IN ('scheduled','draining')").fetchall():
            busy = self.db().execute("SELECT COUNT(*) FROM jobs WHERE node=? AND state IN ('dispatched','running')",
                                     (r["node"],)).fetchone()[0]
            new = r["state"]
            if r["state"] == "scheduled" and now >= r["due"] - (r["lead_s"] or 0):
                new = "draining"
            if new == "draining" and busy == 0:
                new = "ready"
            if new != r["state"]:
                self.db().execute("UPDATE maint SET state=?, updated=? WHERE id=?", (new, now, r["id"]))
                log("maintenance", r["node"], f"#{r['id']}", r["task"], "->", new)

    def maint_set(self, mid: int, action: str, note: str = "") -> dict:
        r = self.maint_row(mid)
        now = time.time()
        if action == "start":
            if r["state"] not in ("draining", "ready", "scheduled"):
                raise ValueError(f"#{mid} is {r['state']}")
            self.db().execute("UPDATE maint SET state='in_progress', updated=?, note=? WHERE id=?",
                              (now, note or r["note"], mid))
        elif action in ("done", "cancel"):
            if r["state"] not in self.MAINT_OPEN:
                raise ValueError(f"#{mid} is already {r['state']}")
            self.db().execute("UPDATE maint SET state=?, updated=?, done_at=?, note=? WHERE id=?",
                              ("done" if action == "done" else "cancelled", now, now, note or r["note"], mid))
            if action == "done" and r["every_s"]:
                due = max(r["due"], now) + r["every_s"]
                self.db().execute(
                    "INSERT INTO maint(node, task, due, lead_s, every_s, state, note, created, updated) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (r["node"], r["task"], due, r["lead_s"], r["every_s"], "scheduled", "repeat", now, now))
        else:
            raise ValueError("action: start | done | cancel")
        log("maintenance", r["node"], f"#{mid}", action)
        return self.maint_row(mid)

    def maint_view(self, all_: bool = False) -> list[dict]:
        q = "SELECT id FROM maint " + ("" if all_ else
             f"WHERE state IN ({','.join(repr(x) for x in self.MAINT_OPEN)}) ") + "ORDER BY due"
        return [self.maint_row(r["id"]) for r in self.db().execute(q)]

    def maint_nodes(self) -> dict[str, str]:
        """Laptops that take no new jobs because of maintenance: node -> state."""
        return {r["node"]: r["state"] for r in self.db().execute(
            "SELECT node, state FROM maint WHERE state IN ('draining','ready','in_progress')")}

    def leased_nodes(self) -> set[str]:
        return {r["node"] for r in self.db().execute(
            f"SELECT node FROM leases WHERE state IN ({','.join('?' * len(LEASE_HELD))})", LEASE_HELD)}

    def nomad_node(self, name: str) -> dict:
        for n in self.nomad._req("GET", "/v1/nodes") or []:
            if n["Name"] == name:
                return n
        raise NotFound(f"no Nomad node called {name!r}")

    def is_server(self, n: dict) -> bool:
        host = urllib.parse.urlparse(self.nomad.addr).hostname
        return (n.get("Address") or n.get("HTTPAddr") or "").split(":")[0] == host      # the list has no HTTPAddr

    def set_meta(self, name: str, value: str | None) -> None:
        try:
            nid = self.nomad_node(name)["ID"]
            self.nomad._req("POST", f"/v1/client/metadata?node_id={nid}", {"Meta": {"lb_lease": value}})
        except Exception as e:      # only a label: never block a lease on it
            log("meta lb_lease", name, e)

    def set_eligible(self, name: str, yes: bool) -> None:
        n = self.nomad_node(name)
        if yes and n.get("Drain"):
            self.nomad._req("POST", f"/v1/node/{n['ID']}/drain", {"DrainSpec": None, "MarkEligible": True})
        self.nomad._req("POST", f"/v1/node/{n['ID']}/eligibility",
                        {"Eligibility": "eligible" if yes else "ineligible"})

    def set_state(self, r, state: str, **cols) -> dict:
        cols["state"] = state
        sets = ", ".join(f"{k}=?" for k in cols)
        self.db().execute(f"UPDATE leases SET {sets} WHERE id=?", [*cols.values(), r["id"]])
        log("lease", r["node"], r["state"], "->", state, cols.get("note") or "")
        return self.lease_view(self.db().execute("SELECT * FROM leases WHERE id=?", (r["id"],)).fetchone())

    def lease(self, spec: dict, by: str) -> dict:
        name = str(spec.get("node") or "")
        secs = float(spec.get("seconds") or LEASE_DEFAULT_S)
        if not 60 <= secs <= LEASE_MAX_S:
            raise ValueError(f"a lease lasts 60 s .. {LEASE_MAX_S // 86400} days (extend it later if needed)")
        owner = str(spec.get("owner") or by)[:64]
        reason = str(spec.get("reason") or "")[:300]
        n = self.nomad_node(name)
        if ((self.node_info.get(name, {}).get("detail") or {}).get("Meta") or {}).get("role") == "daily":
            raise ValueError(f"{name} is someone's daily laptop: it can't be leased")
        now = time.time()
        cur = self.lease_row(name)
        if cur:
            if cur["state"] == "dirty" and cur["owner"] == owner:
                # Same owner again: its setup is still there, no drain needed.
                self.set_meta(name, owner)
                return self.set_state(cur, "leased", expires=now + secs, released=None, owner_state=None,
                                      decision=None, decision_why=None, needs=None, looked=None, tries=0, active=now,
                                      reason=reason or cur["reason"], note="re-leased while dirty")
            raise ValueError(f"{name} is {cur['state']} (owner {cur['owner']})")
        warning = SERVER_WARNING if self.is_server(n) else None
        self.nomad._req("POST", f"/v1/node/{n['ID']}/drain", {
            "DrainSpec": {"Deadline": int(DRAIN_DEADLINE_S * 1e9), "IgnoreSystemJobs": False},
            "MarkEligible": False, "Meta": {"message": f"lb-sched lease for {owner}: {reason}"[:200]}})
        self.set_meta(name, owner)
        cur = self.db().execute(
            "INSERT INTO leases (node, owner, reason, state, created, expires, by, warning) VALUES (?,?,?,?,?,?,?,?)",
            (name, owner, reason, "draining", now, now + secs, by, warning))
        log("lease", name, "draining for", owner, fmt_s(secs), reason, "(SERVER)" if warning else "")
        return self.lease_view(self.db().execute("SELECT * FROM leases WHERE id=?", (cur.lastrowid,)).fetchone())

    def extend(self, name: str, secs: float) -> dict:
        r = self.must_lease(name)
        if r["state"] not in ("draining", "leased"):
            raise ValueError(f"{name} is {r['state']}, not leased")
        if not 60 <= secs <= LEASE_MAX_S:
            raise ValueError(f"extend by 60 s .. {LEASE_MAX_S // 86400} days")
        return self.set_state(r, r["state"], expires=max(r["expires"], time.time()) + secs,
                              note=f"extended by {fmt_s(secs)}")

    def release(self, name: str, owner_state: str | None = None, note: str = "released") -> dict:
        r = self.must_lease(name)
        if owner_state is not None and owner_state not in OWNER_STATES:
            raise ValueError(f"state must be one of {OWNER_STATES}")
        if r["state"] not in ("draining", "leased"):
            return self.lease_view(r)
        self.set_meta(name, f"dirty (was {r['owner']})")
        return self.set_state(r, "dirty", released=time.time(), owner_state=owner_state,
                              note=note + (f", owner says {owner_state}" if owner_state else ", owner said nothing"))

    def decide(self, name: str, decision: str, why: str) -> dict:
        r = self.must_lease(name)
        if decision not in DECISIONS:
            raise ValueError(f"decision must be one of {DECISIONS}")
        if r["state"] != "dirty":
            raise ValueError(f"{name} is {r['state']}, not dirty")
        if decision == "WIPE":
            return self.needs_reinstall(name, why, decision="WIPE")
        return self.set_state(r, "dirty", decision=decision, decision_why=str(why)[:1000],
                              note=f"decided {decision}")

    def restoring(self, name: str) -> dict:
        r = self.must_lease(name)
        if r["state"] in ("draining", "leased"):
            raise ValueError(f"{name} is still leased to {r['owner']}: release it first")
        return self.set_state(r, "restoring", note="restore started", looked=time.time(), needs=None)

    def probe(self, name: str, timeout: float = 120, command: str | None = None) -> dict:
        """The health-check part that goes through Nomad: client ready, and a
        tiny pinned job runs there. Nomad eligibility goes on for this; lb-sched
        still places no shared jobs there while the lease row is 'restoring'.
        On failure the node goes back to ineligible."""
        r = self.must_lease(name)
        if r["state"] != "restoring":
            raise ValueError(f"{name} is {r['state']}, not restoring")
        n = self.nomad_node(name)
        if n.get("Status") != "ready":
            return {"ok": False, "error": f"Nomad client is {n.get('Status')}"}
        self.set_eligible(name, True)
        nomad_id = f"{NOMAD_PREFIX}probe-{name}-{secrets.token_hex(2)}"
        row = {"id": nomad_id, "name": "lb-probe", "kind": "lb-probe", "origin": "lb-sched",
               "command": json.dumps(["bash", "-c", command or "echo probe-ok $(hostname) $(nproc)"]),
               "owner": "lb-sched", "trusted": 1,          # as fred, also where jobs get their own user
               "cpu": 1000 if command else 100, "mem": 512 if command else 64, "gpu": 0, "inputs": "{}", "battery_ok": 1}
        job = nomad_job(row, name, nomad_id)
        job["Job"]["Constraints"] = [c for c in job["Job"]["Constraints"] if c["LTarget"] != "${meta.accepts}"]
        result = {"ok": False, "error": "probe job did not finish in time"}
        try:
            self.nomad.submit(job)
            deadline = time.time() + timeout
            while time.time() < deadline:
                allocs = self.nomad._req("GET", f"/v1/job/{nomad_id}/allocations") or []
                a = max(allocs, key=lambda x: x.get("CreateIndex", 0)) if allocs else None
                if a and a.get("ClientStatus") in ("complete", "failed", "lost"):
                    out = self.logs(a["ID"], "stdout")
                    ok = a["ClientStatus"] == "complete" and "probe-ok" in out
                    result = {"ok": ok, "output": out.strip()[-200:]}
                    if command:                # its whole output, not only the end
                        result["output"] = self.nomad.raw(
                            "GET", f"/v1/client/fs/logs/{a['ID']}?task=main&type=stdout&plain=true&origin=start&offset=0",
                            timeout=30).decode("utf-8", "replace")
                    if not ok:
                        result["error"] = f"probe job {a['ClientStatus']}"
                    break
                time.sleep(2)
        finally:
            self.purge(nomad_id)
            if not result["ok"]:
                self.set_eligible(name, False)
        return result

    def ready(self, name: str, why: str = "") -> dict:
        r = self.must_lease(name)
        if r["state"] != "restoring":
            raise ValueError(f"{name} is {r['state']}, not restoring")
        n = self.nomad_node(name)
        if n.get("Status") != "ready":
            raise ValueError(f"{name}'s Nomad client is {n.get('Status')}, not ready")
        self.set_eligible(name, True)
        self.set_meta(name, None)
        return self.set_state(r, "ready", restored=time.time(), needs=None, note=("back in the pool: " + why)[:500])

    def needs_reinstall(self, name: str, why: str, decision: str | None = None) -> dict:
        r = self.must_lease(name)
        try:
            self.set_eligible(name, False)
        except Exception as e:
            log("ineligible", name, e)
        self.set_meta(name, "needs-reinstall")
        cols = {"decision": decision, "decision_why": str(why)[:1000]} if decision else {}
        # TODO(reinstall): boot the laptop's USB stick once (efibootmgr --bootnext)
        # and reboot; it reinstalls and comes back as itself; then onboard again.
        return self.set_state(r, "needs-reinstall", note=("needs reinstall: " + str(why))[:500], **cols)

    def baseline_path(self, r) -> str:
        d = os.path.join(self.state_dir, "leases")
        os.makedirs(d, mode=0o700, exist_ok=True)
        return os.path.join(d, f"{r['id']}-{r['node']}.baseline")

    def put_baseline(self, name: str, text: str) -> dict:
        r = self.must_lease(name)
        with open(self.baseline_path(r), "w") as f:
            f.write(text)
        self.db().execute("UPDATE leases SET baseline=1 WHERE id=?", (r["id"],))
        return {"node": name, "lease": r["id"], "bytes": len(text)}

    def get_baseline(self, name: str) -> str:
        r = self.must_lease(name)
        p = self.baseline_path(r)
        if not os.path.exists(p):
            raise NotFound(f"no baseline for {name}'s lease")
        return open(p).read()

    def lease_tick(self, now: float) -> None:
        """draining -> leased once Nomad has finished draining; expiry -> dirty."""
        returns.tick(self, now)
        rows = self.db().execute("SELECT * FROM leases WHERE state IN ('draining','leased')").fetchall()
        if not rows:
            return
        by_name = {n["Name"]: n for n in (self.raw_nodes or [])}
        for r in rows:
            try:
                if r["expires"] < now:
                    self.release(r["node"], note="expired")
                elif r["state"] == "draining" and r["id"] in getattr(self, "drains_listed", ()) \
                        and r["node"] in by_name and not by_name[r["node"]].get("Drain"):
                    self.set_state(r, "leased", note="drained")
            except Exception as e:
                log("lease tick", r["node"], e)

    def why_waiting(self, r, d: Decision, all_nodes: list[Node], pool: list[Node]) -> str:
        """One line for status/show: why this queued job has no laptop yet."""
        j = job_from_row(r)
        if d.options:
            if d.held_for:
                return f"booked on {d.held_for}, starts in ~{fmt_s(d.est.wait if d.est else None)}"
            return "waiting for free cores/memory"
        if j.gpu:
            gpus = [n for n in all_nodes if n.gpu]
            if not gpus:
                return "no laptop with a GPU is reporting (deb's watcher down?)"
            big = max(n.mem_total for n in gpus)
            if j.mem > big:
                return f"--mem {j.mem} > {big} MB, the most a GPU laptop allows: lower --mem"
            g = gpus[0]
            mine = self.db().execute("SELECT id FROM jobs WHERE gpu=1 AND node=? AND state IN "
                                     "('dispatched','running')", (g.name,)).fetchone()
            if mine:
                return f"waiting for the GPU: {mine['id']} is using it (one GPU job at a time)"
            rep = self.db().execute("SELECT report FROM daily WHERE node=?", (g.name,)).fetchone()
            why = (json.loads(rep["report"] or "{}").get("gpu_why") if rep else None) or "GPU not free"
            return f"waiting for the GPU on {g.name}: {why}"
        if j.only:
            n = next((n for n in all_nodes if n.name == j.only), None)
            if n is None:
                return f"--node {j.only}: that laptop is offline or unknown"
            if j.mem > n.mem_total or j.cpu > n.cpu_total:
                return f"--node {j.only}: --mem/--cpu bigger than it has ({n.mem_total} MB, {n.cpu_total} cpu)"
            if j.only in j.avoid:
                return f"--node {j.only}: it exited 75 there (can't run here)"
            if n not in pool:
                return f"--node {j.only}: leased, in maintenance, or its user is around"
        fits = [n for n in all_nodes if j.mem <= n.mem_total and j.cpu <= n.cpu_total]
        if not fits:
            return (f"--mem {j.mem} / --cpu {j.cpu} fits no laptop (largest: "
                    f"{max(n.mem_total for n in all_nodes)} MB, {max(n.cpu_total for n in all_nodes)} cpu)")
        if not any(eligible(j, n) for n in all_nodes):
            return "no laptop matches its --os/--arch/--daily or exit-75 exclusions"
        return "its laptops are leased, in maintenance, or (Mac/deb) their user is around"

    def note_starved(self, decisions: list[Decision], rows: dict, now: float) -> None:
        """Pool full = a queued job, waiting over STARVED_S, that could not
        start now on any clean laptop (every option has a wait, or none fits)."""
        self.starved = [d.job for d in decisions if d.node is None
                        and now - rows[d.job]["submitted"] > STARVED_S
                        and all(e.wait > 0 for e in d.options)]

    def reclaim_view(self) -> dict:
        dirty = self.db().execute("SELECT * FROM leases WHERE state='dirty' ORDER BY released").fetchall()
        return {"pool_full": bool(self.starved), "starved_jobs": list(self.starved),
                "dirty": [self.lease_view(r) for r in dirty]}

    def lease_view(self, r) -> dict:
        d = dict(r)
        d["left_s"] = round(d["expires"] - time.time()) if d["state"] in ("draining", "leased") else None
        d.update(returns_itself=True, idle_s=returns.idle_s(r, time.time()))
        d.update(self.lease_entry(r))
        return d

    def lease_entry(self, r) -> dict:
        """How a lease reads in a list of jobs: a title, when it started and the whole laptop's
        cores and memory. Display only: it is never a job row, so nothing learns or counts it."""
        what = " ".join((r["reason"] or r["owner"] or "?").split())
        what = what if len(what) <= 80 else what[:79] + "…"
        title = {"draining": f"Leased (running jobs finish first): {what}", "leased": f"Leased: {what}",
                 "dirty": f"{'Needs a person' if r['needs'] else 'Waiting to be put back'} after: {what}", "restoring": f"Being put back after: {what}",
                 "needs-reinstall": f"Needs reinstalling after: {what}"}.get(r["state"], f"Lease ({r['state']}): {what}")
        raw = next((n for n in self.raw_nodes if n["Name"] == r["node"]), None)
        m = node_from_nomad(raw, {}, [], None, time.time(), {}, 1.0, set()) if raw else None
        return {"title": title, "started": r["created"] if r["state"] in ("draining", "leased") else
                r["released"] or r["created"], "cores": m.cores if m else None, "mem_mb": m.mem_total if m else None}

    def leases_view(self, all_: bool = False) -> list[dict]:
        if all_:
            rows = self.db().execute("SELECT * FROM leases ORDER BY id DESC LIMIT 100").fetchall()
        else:
            rows = self.db().execute(f"SELECT * FROM leases WHERE state IN ({','.join('?' * len(LEASE_HELD))}) "
                                     "ORDER BY id DESC", LEASE_HELD).fetchall()
        return [self.lease_view(r) for r in rows]

    # ---------------------------------------------------------------- views
    def job_view(self, r, full: bool = False) -> dict:
        d = dict(r)
        for k in ("command", "inputs", "input_nodes", "needs", "tried", "estimate", "estimates", "attempt_log"):
            d[k] = json.loads(d[k]) if d.get(k) else None
        d["gpu"], d["battery_ok"] = bool(d["gpu"]), bool(d["battery_ok"])
        if d.get("timeout_s"):
            d["time_limit"] = fmt_s(d["timeout_s"])
        if not full:
            for k in ("stdout_tail", "stderr_tail", "estimates", "input_nodes", "inputs"):
                d.pop(k, None)
            # Lists: a pushed folder rides inside the command as base64 (~600 KB a job), so a
            # group of 80 was 48 MB and killed `lb.sched wait --group` (26 Dec 2026). Show its
            # size here; GET /jobs/<id> has the whole command.
            if d.get("command") and len(json.dumps(d["command"])) > 4000:
                from lb.clusterview import _short
                d["command"], d["command_shortened"] = _short(d["command"], 300), True
        elif d.get("alloc_id"):
            base = f"{self.nomad.addr}/v1/client/fs/logs/{d['alloc_id']}?task=main&plain=true&type="
            d["logs"] = {"stdout": base + "stdout", "stderr": base + "stderr",
                         "note": "live while running (send X-Nomad-Token); tails kept here once finished"}
        return d

    # ------------------------------------------------------------ alerts
    DOWN_AFTER_S = 5 * 60        # a closet laptop missing this long = down
    FORGET_AFTER_S = 14 * 86400  # gone two weeks: retired, stop alerting

    def note_seen(self, nodes: list[Node], now: float) -> None:
        c = self.db()
        if not getattr(self, "_seen_seeded", False):
            # Laptops that ran jobs before this table existed (one down already counts).
            self._seen_seeded = True
            daily = {r[0] for r in c.execute("SELECT node FROM daily")}
            for node, last in c.execute("SELECT node, MAX(COALESCE(finished, started)) FROM jobs "
                                        "WHERE node IS NOT NULL GROUP BY node").fetchall():
                if node not in daily and last:
                    c.execute("INSERT OR IGNORE INTO seen(node, role, last_seen) VALUES (?,?,?)",
                              (node, "compute", last))
        for n in nodes:
            c.execute("INSERT INTO seen(node, role, last_seen) VALUES (?,?,?) ON CONFLICT(node) "
                      "DO UPDATE SET role=excluded.role, last_seen=excluded.last_seen", (n.name, n.role, now))
        listed = {n.name for n in nodes}
        for name in getattr(self, "heard", set()) - listed:     # alive but not taking jobs (leased)
            c.execute("UPDATE seen SET last_seen=? WHERE node=?", (now, name))
        c.commit()

    def alerts(self, now: float | None = None) -> list[dict]:
        """Things Fred must fix by hand: a closet laptop down, on battery (charger
        out), battery low, or overheating. The Mac and deb going away is normal."""
        now = now or time.time()
        out = []
        in_maint = set(self.maint_nodes())
        for r in self.db().execute("SELECT * FROM seen WHERE role != 'daily' ORDER BY node"):
            gone = now - r["last_seen"]
            if self.DOWN_AFTER_S < gone < self.FORGET_AFTER_S and r["node"] not in in_maint:
                out.append({"node": r["node"], "level": "critical", "since": r["last_seen"], "kind": "down",
                            "text": f"{r['node']} is DOWN: not seen for {fmt_s(gone)}. Check its screen and "
                                    "charger; hold power 10 s if frozen."})
        with self.lock:
            roles = {n.name: n.role for n in self.all_nodes}
        # Leased or drained: not in all_nodes, but still on, so its charger and heat matter.
        for r in self.db().execute("SELECT node, role FROM seen").fetchall():
            if r["node"] in getattr(self, "heard", set()) and r["node"] not in in_maint:
                roles.setdefault(r["node"], r["role"])
        for name, hw in sorted(self.hw.items()):
            if roles.get(name) == "daily" or name not in roles or now - hw.get("at", 0) > 600:
                continue
            if hw.get("on_ac") is False:
                b = hw.get("battery")
                out.append({"node": name, "level": "critical" if (b or 0) < 30 else "warning", "kind": "battery",
                            "since": hw["at"], "text": f"{name} is ON BATTERY ({b}%): its charger is out or loose."
                                                      + (" It will die soon." if (b or 0) < 30 else "")})
            if (hw.get("temp_c") or 0) >= 95:
                out.append({"node": name, "level": "warning", "kind": "hot", "since": hw["at"],
                            "text": f"{name} is very hot ({hw['temp_c']} C): check its vents are clear."})
            if hw.get("disk_free_gb") is not None and hw["disk_free_gb"] < 20:
                out.append({"node": name, "level": "warning", "kind": "disk", "since": hw["at"],
                            "text": f"{name} disk nearly full ({hw['disk_free_gb']:.0f} GB free)."})
        ms = metrics_status()
        old = now - float(ms.get("last_backup") or ms.get("since") or now)
        if old > METRICS_BACKUP_S:
            out.append({"node": "wombat", "level": "warning", "kind": "metrics-backup", "since": now - old,
                        "text": f"The measurement database has had no good backup for {fmt_s(old)} (deb makes one when it is on)."})
        if ms and now - float(ms.get("at") or 0) > 6 * 3600:
            out.append({"node": "wombat", "level": "warning", "kind": "metrics", "since": ms.get("at") or now,
                        "text": "The measurement database (lb-metrics) has stopped; laptops keep their readings meanwhile."})
        from lb import proposals as PR
        out += returns.alerts(self, now)
        out += PR.alerts(self.db())             # caretaker fixes waiting for Fred's yes
        return out

    REPUSH_S = 3600              # still broken: remind every hour

    def vapid(self):
        if getattr(self, "_vapid", None) is None:
            from lb import push
            self._vapid = push.Vapid(os.path.join(self.state_dir, "vapid.pem"),
                                     os.environ.get("LB_PUSH_SUBJECT", "https://wombat.taile532f2.ts.net/dash"))
        return self._vapid

    def push_all(self, reason: str) -> int:
        """Wake every subscribed phone; the service worker fetches /alerts itself."""
        c = self.db()
        sent = 0
        for r in c.execute("SELECT endpoint FROM push_subs").fetchall():
            code = self.vapid().send(r["endpoint"])
            if code in (200, 201, 202):
                sent += 1
                c.execute("UPDATE push_subs SET last_ok=?, fails=0 WHERE endpoint=?", (time.time(), r["endpoint"]))
            elif code in (404, 410):          # unsubscribed / app removed
                c.execute("DELETE FROM push_subs WHERE endpoint=?", (r["endpoint"],))
            else:
                c.execute("UPDATE push_subs SET fails=fails+1 WHERE endpoint=?", (r["endpoint"],))
                log("push failed", code, r["endpoint"][:60])
        c.commit()
        log("push:", reason, "->", sent, "devices")
        return sent

    def load_tick(self, now: float) -> None:
        """One row per laptop a minute: real use (load average, memory in use) next to
        what the scheduler has booked on it, for the load history."""
        rows, shown = [], []
        for n in self.dash_data()["nodes"]:
            if n.get("off"):            # a daily machine that is away: nothing to record
                continue
            hw = n.get("hw") or {}
            cores = n.get("cores") or 0
            booked = (n["cpu_total"] - n["cpu_free"]) / n["cpu_total"] * cores if n.get("cpu_total") else 0.0
            used = min(float(hw["load1"]), cores) if hw.get("load1") is not None and cores else None
            mt = hw.get("mem_total_gb")
            mu = (mt - hw["mem_avail_gb"]) * 1024 if mt and hw.get("mem_avail_gb") is not None else None
            rows.append((now, n["name"], n.get("role") or "", 0 if n.get("down") else 1, cores, used,
                         round(booked, 2), (mt * 1024 if mt else n.get("mem_total")) or None, mu,
                         (n["mem_total"] - n["mem_free"]) if n.get("mem_total") else 0,
                         len(n.get("jobs") or []), hw.get("temp_c")))
            shown.append(n)
        heathub.sample(self, shown, now)
        c = self.db()
        c.executemany("INSERT INTO load_samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        if int(now) % 3600 < LOAD_EVERY_S:
            # Only what the measurement database already holds; without one, nothing goes.
            edge = min(now - LOAD_KEEP_S, float(metrics_status().get("load_copied_to") or 0) - 3600)
            c.execute("DELETE FROM load_samples WHERE ts < ?", (edge,))
            c.execute("DELETE FROM heat_samples WHERE ts < ?", (edge,))
        c.commit()

    def setup_changed(self) -> dict[str, float]:
        """When each laptop last booted or was re-set-up (its exit-75 marks lapse then)."""
        from lb import clusterview
        out: dict[str, float] = {}
        c = self.db()
        c.execute(clusterview.SCHEMA)
        for node, ts in c.execute("SELECT node, ts FROM inspect WHERE kind IN ('boot', 'setup')"):
            out[node] = max(out.get(node, 0.0), ts)
        return out

    def cannot_now(self, r, now: float) -> set[str]:
        """The laptops this job still can't run on: marks under CANT_RUN_TTL_S old,
        made after the laptop's last boot or setup. (A laptop missing a tool gets it
        on its next setup run; its old marks shouldn't keep it idle, as koala was.)"""
        keys = r.keys()
        marks = json.loads((r["cannot_at"] if "cannot_at" in keys else None) or "{}")
        changed = getattr(self, "_setup_changed", None)
        if changed is None or now - changed[0] > 60:
            changed = self._setup_changed = (now, self.setup_changed())
        out = set()
        for n in json.loads((r["cannot"] if "cannot" in keys else None) or "[]"):
            t = marks.get(n, 0.0)
            if now - t < CANT_RUN_TTL_S and t > changed[1].get(n, 0.0):
                out.add(n)
        return out

    def may_have_reboot_snap(self, r, now: float) -> bool:
        """A job lost with its laptop that lb-netwatch may have frozen before rebooting."""
        node = next((n for n in self.all_nodes if n.name == r["node"]), None)
        if node:
            role = node.role
        else:                           # already gone from the list, or lb-sched has just restarted
            seen = self.db().execute("SELECT role FROM seen WHERE node=?", (r["node"],)).fetchone()
            role = seen["role"] if seen else None
        keys = r.keys()
        return bool(role == "compute" and not r["gpu"] and r["started"]
                    and now - r["started"] >= SNAP_WAIT_MIN_RUN_S
                    and not (r["only"] if "only" in keys else None))

    def snapshots_unwanted(self, node: str, ids: list[str]) -> dict:
        """The janitor on `node` lists its memory snapshots: which can go (the job
        finished, failed, was cancelled, or is unknown). A job frozen and then not
        resumed - too big for the laptop, or cancelled while frozen - left its
        snapshot behind: 140 GB on four laptops (22 Dec 2026)."""
        drop = []
        for i in ids:
            r = self.db().execute("SELECT state FROM jobs WHERE id=?", (i,)).fetchone()
            if r is None or r["state"] in ("done", "failed", "cancelled"):
                drop.append(i)
        return {"drop": drop}

    def snapshots_back(self, node: str, ids: list[str]) -> dict:
        """lb-netwatch on `node` is back online with snapshots of these jobs: resume
        them there. Jobs that waited for `node` but have none run anywhere, fresh."""
        out = {"resume": [], "fresh": []}
        for r in self.db().execute("SELECT id FROM jobs WHERE state='queued' AND back_by IS NOT NULL AND only=?",
                                   (node,)).fetchall():
            if r["id"] in ids:
                self.update(r["id"], ("queued",), back_by=None, resume=1,
                            why=f"resuming on {node} from the snapshot it took before rebooting")
                out["resume"].append(r["id"])
            else:
                self.update(r["id"], ("queued",), back_by=None, only=None, why=None)
                out["fresh"].append(r["id"])
        log("snapshots back on", node, out)
        return out

    def forgive(self, node: str) -> int:
        """Clear every queued job's exit-75 mark for this laptop (after fixing its setup)."""
        from lb import clusterview
        c = self.db()
        c.execute(clusterview.SCHEMA)
        c.execute("INSERT OR REPLACE INTO inspect(node, kind, ts, data) VALUES (?, 'setup', ?, '{}')",
                  (node, time.time()))
        c.commit()
        self._setup_changed = None
        return c.execute("SELECT COUNT(*) FROM jobs WHERE state='queued' AND cannot LIKE ?",
                         (f'%"{node}"%',)).fetchone()[0]

    def load_history(self, since: float, step: int) -> dict:
        """Averages per time bucket, per laptop, and for the compute laptops together."""
        step = max(60, int(step))
        cur = self.db().execute(
            "SELECT CAST(ts / ? AS INT) * ? AS b, node, MAX(role), AVG(up), MAX(cores), AVG(cpu_used), "
            "AVG(cpu_booked), MAX(mem_total), AVG(mem_used), AVG(mem_booked), AVG(jobs), MAX(temp_c) "
            "FROM load_samples WHERE ts >= ? GROUP BY b, node ORDER BY b", (step, step, since))
        nodes: dict[str, list] = {}
        cl: dict[int, list] = {}
        cap_cores: dict[str, int] = {}
        cap_mem: dict[str, float] = {}
        for b, node, role, up, cores, cu, cb, mt, mu, mb, jobs, temp in cur:
            r1 = lambda v: None if v is None else round(v, 2)
            nodes.setdefault(node, []).append([b, r1(up), cores, r1(cu), r1(cb), r1(mt), r1(mu), r1(mb), r1(jobs), temp])
            if role != "daily":
                t = cl.setdefault(b, [b, 0.0, 0.0, 0, 0.0, 0.0, 0.0, 0.0])
                if up and up > 0.5:
                    t[1] += cu or 0; t[2] += cb or 0
                    t[4] += mu or 0; t[5] += mb or 0; t[7] += jobs or 0
                if cores:
                    cap_cores[node] = max(cap_cores.get(node, 0), cores)
                if mt:
                    cap_mem[node] = max(cap_mem.get(node, 0.0), mt)
        # Capacity is every compute laptop's known size, up or down: a laptop that is
        # down shows as room not used, not as the cluster shrinking and growing (the
        # total line jumped 52 <-> 64 cores while koala went up and down).
        for t in cl.values():
            t[3], t[6] = sum(cap_cores.values()), sum(cap_mem.values())
        return {"step": step, "cols_node": ["t", "up", "cores", "cpu_used", "cpu_booked", "mem_total_mb",
                                            "mem_used_mb", "mem_booked_mb", "jobs", "temp_c"],
                "nodes": {k: v for k, v in sorted(nodes.items())},
                "cols_cluster": ["t", "cores_used", "cores_booked", "cores_total", "mem_used_mb",
                                 "mem_booked_mb", "mem_total_mb", "jobs"],
                "cluster": [[round(x, 2) if isinstance(x, float) else x for x in v] for v in cl.values()]}

    def alert_tick(self, now: float) -> None:
        """New alert, an hour-old one still open, or one cleared: push to phones."""
        c = self.db()
        cur = {f"{a['node']}:{a['kind']}": a for a in self.alerts(now)}
        old = {r["key"]: r for r in c.execute("SELECT * FROM alert_state WHERE cleared IS NULL")}
        why = []
        for k, a in cur.items():
            r = old.get(k)
            if r is None:
                c.execute("INSERT OR REPLACE INTO alert_state VALUES (?,?,?,?,?,NULL)",
                          (k, a["text"], a["level"], now, now))
                why.append("new " + k)
                log("ALERT", a["text"])
            elif now - (r["last_push"] or 0) > self.REPUSH_S and not a.get("once"):
                c.execute("UPDATE alert_state SET last_push=?, text=? WHERE key=?", (now, a["text"], k))
                why.append("still " + k)
        for k in old:
            if k not in cur:
                c.execute("UPDATE alert_state SET cleared=? WHERE key=?", (now, k))
                why.append("cleared " + k)
                log("alert cleared", k)
        c.commit()
        if why:
            self.push_all(", ".join(why))

    def alerts_view(self) -> dict:
        now = time.time()
        recent = [dict(r) for r in self.db().execute(
            "SELECT * FROM alert_state WHERE cleared > ? ORDER BY cleared DESC LIMIT 10", (now - 6 * 3600,))]
        return {"alerts": self.alerts(now), "cleared": recent, "now": now}

    def push_subscribe(self, body: dict) -> dict:
        from lb import push
        sub = body.get("subscription") or body
        ep = str(sub.get("endpoint") or "")
        if not push.allowed_endpoint(ep) or len(ep) > 1000:
            raise ValueError("not a browser push endpoint")
        self.db().execute("INSERT INTO push_subs(endpoint, label, created) VALUES (?,?,?) ON CONFLICT(endpoint) "
                          "DO UPDATE SET label=COALESCE(NULLIF(excluded.label, ''), label)",
                          (ep, str(body.get("label") or "")[:80], time.time()))
        self.db().commit()
        return {"ok": True, "devices": self.db().execute("SELECT COUNT(*) FROM push_subs").fetchone()[0]}

    HW_FIELDS = {"load1": float, "temp_c": int, "battery": int, "on_ac": bool,
                 "mem_avail_gb": float, "disk_free_gb": float,
                 "mem_total_gb": float, "boinc_mem_gb": float, "logins": int}

    def known_nodes(self) -> set[str]:
        """Laptops Nomad lists, or ever did (a leased one's Nomad may be stopped)."""
        with self.lock:
            known = {n.name for n in self.all_nodes} | getattr(self, "heard", set())
        return known | {r["node"] for r in self.db().execute("SELECT node FROM seen")}

    def put_hw(self, node: str, body: dict) -> dict:
        """A laptop's own report (load, temperature, battery, charger). Unauthenticated
        (laptops hold no tokens), so: known node names only, numbers only."""
        if node not in self.known_nodes():
            raise LookupError("unknown laptop")
        rec = {}
        for k, t in self.HW_FIELDS.items():
            if body.get(k) is not None:
                try:
                    rec[k] = t(body[k])
                except (TypeError, ValueError):
                    pass
        rec["at"] = time.time()
        self.hw[node] = rec
        returns.activity(self, node, rec)
        return {"ok": True}

    def dash_data(self) -> dict:
        now = time.time()
        nodes = self.nodes_view()
        nodes += self.absent_nodes({n["name"] for n in nodes}, now)
        leases = {l["node"]: l for l in reversed(self.leases_view())}
        maint = {}
        for m in self.maint_view():
            maint.setdefault(m["node"], m)
        daily = {r["node"]: r for r in self.db().execute("SELECT * FROM daily")}
        for n in nodes:
            if n["name"] in maint:
                m = maint[n["name"]]
                n["maint"] = {"id": m["id"], "task": m["task"], "state": m["state"], "due": m["due"]}
            hw = dict(self.hw.get(n["name"]) or {})
            if not hw and n["name"] in daily:
                # the Mac / deb: from their idle watcher's report
                try:
                    rep = json.loads(daily[n["name"]]["report"] or "{}")
                except ValueError:
                    rep = {}
                hw = {"load1": rep.get("load1"), "on_ac": rep.get("on_ac"),
                      "battery": rep.get("battery"), "temp_c": rep.get("temp_c"),
                      "mem_total_gb": rep.get("mem_total_gb"),
                      "mem_avail_gb": rep.get("mem_free_gb"), "disk_free_gb": rep.get("disk_free_gb"),
                      "gpu": rep.get("gpu_stats"), "at": daily[n["name"]]["at"]}
                hw = {k: v for k, v in hw.items() if v is not None}
            if hw:
                hw["age_s"] = round(now - hw.pop("at"))
            n["hw"] = hw
            if n["name"] in leases:
                n["lease"] = {k: leases[n["name"]][k] for k in ("state", "owner", "left_s", "reason", "note", "title",
                                                                  "started", "cores", "mem_mb")}
            n["state"] = ("down" if n.get("down") else "off" if n.get("off") else
                          n["lease"]["state"] if n.get("lease") else
                          "daily" if n.get("role") == "daily" else
                          "maintenance" if n.get("maint", {}).get("state", "scheduled") != "scheduled" else
                          "ready" if n.get("in_pool") else "not taking jobs")
            n["heat"] = heathub.node_view(self, n["name"], n.get("cores") or 0, now)
            try:
                from lb import clusterview
                he, hts = clusterview._get(self, n["name"], "health")
                if he and now - hts < 7200:
                    n["setup_problems"] = [x for x in he.get("failed") or [] if x != "no reboot pending"]
                    n["reboot_pending"] = "no reboot pending" in (he.get("failed") or [])
            except Exception:
                pass
            n.pop("cached", None)
            n.pop("waiting_for_it", None)
        keep = ("id", "state", "kind", "owner", "node", "run_s", "exit_code", "error", "attempts",
                "started", "finished", "priority", "grp", "resume", "mem", "mem_book", "why", "exclusive")
        def slim(r):
            d = {k: r[k] for k in keep if k in r.keys()}
            e = json.loads(r["estimate"] or "null") or {}
            d["est_wait"] = e.get("wait")
            if d.get("error"):
                d["error"] = d["error"][:160]
            return d
        db = self.db()
        active = [slim(r) for r in db.execute(
            "SELECT * FROM jobs WHERE state IN ('running','dispatched','queued') "
            "ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'dispatched' THEN 1 ELSE 2 END, submitted LIMIT 300")]
        recent = [slim(r) for r in db.execute(
            "SELECT * FROM jobs WHERE state IN ('done','failed','cancelled') ORDER BY finished DESC LIMIT 40")]
        hour = db.execute("SELECT state, COUNT(*) c FROM jobs WHERE finished > ? GROUP BY state",
                          (now - 3600,)).fetchall()
        by = {r["state"]: r["c"] for r in hour}
        compute = [n for n in nodes if n.get("role") != "daily"]
        leased = [n for n in compute if n.get("lease")]        # all of a leased laptop is taken
        return {"now": now, "nodes": nodes, "active": active, "recent": recent,
                "leases": self.leases_view(), "alerts": self.alerts(now),
                "heat": heathub.mode(self, now), "battery": heathub.battery_view(self),
                "totals": {"running": sum(1 for j in active if j["state"] == "running"),
                           "queued": sum(1 for j in active if j["state"] != "running"),
                           "laptops": len(compute), "laptops_ready": sum(1 for n in compute if n.get("in_pool")),
                           "cores": sum(n.get("cores") or 0 for n in compute),
                           "cores_booked": round(sum((n["cpu_total"] - n["cpu_free"]) / 1000 for n in compute if n not in leased)
                                                 + sum(n.get("cores") or 0 for n in leased)),
                           "cores_leased": sum(n.get("cores") or 0 for n in leased),
                           "done_1h": by.get("done", 0), "failed_1h": by.get("failed", 0)}}

    def absent_nodes(self, listed: set[str], now: float) -> list[dict]:
        """Machines the scheduler knows but can't use now, for the dashboard. The pool's list
        leaves out any laptop Nomad may not place on, so leased, dirty and restoring ones
        used to look DOWN here; only one nothing hears from is. A daily machine (deb, the
        Mac) that is away is just off: that is normal, never DOWN."""
        out = []
        raw = {n["Name"]: n for n in self.raw_nodes}
        heard = getattr(self, "heard", None)
        daily = self.daily_view(now)
        for r in self.db().execute("SELECT * FROM seen ORDER BY node").fetchall():
            name = r["node"]
            if name in listed or now - r["last_seen"] > self.FORGET_AFTER_S:
                continue
            hw_at = (self.hw.get(name) or {}).get("at") or 0
            reachable = (name in heard if heard is not None else now - r["last_seen"] < self.DOWN_AFTER_S) \
                or now - hw_at < 120        # Nomad stopped, but the laptop still reports
            n = {"name": name, "role": r["role"], "last_seen": max(r["last_seen"], hw_at), "in_pool": False,
                 "jobs": [], "cpu_total": 0, "cpu_free": 0, "mem_total": 0, "mem_free": 0, "cores": 0}
            if reachable and name in raw:
                m = node_from_nomad(raw[name], {}, [], None, now, {}, 1.0, set())
                n.update(cores=m.cores, cpu_total=m.cpu_total, cpu_free=m.cpu_total,
                         mem_total=m.mem_total, mem_free=m.mem_total)
            if r["role"] == "daily":
                d = daily.get(name) or {"state": "no-report", "reason": "no idle watcher report yet"}
                n["daily"] = dict(d, available=False, mode=self.daily_modes().get(name, "auto"),
                                  reserved=self.reservations().get(name))
                if not reachable:
                    n["off"] = "stopped on purpose" if d["state"] == "stopped" else "asleep, switched off or offline"
            elif not reachable:
                n["down"] = True
            out.append(n)
        return out

    def nodes_view(self) -> list[dict]:
        with self.lock:
            nodes = list(self.all_nodes or self.nodes)
            pool = {n.name for n in self.nodes}
        daily = self.daily_view()
        modes = self.daily_modes()
        resv = self.reservations()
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
                 "waiting_for_it": held.get(n.name, []), "cached": sorted(n.cached),
                 "os": n.os, "arch": n.arch, "role": n.role, "in_pool": n.name in pool,
                 "daily": dict(daily.get(n.name, {"state": "no-report", "available": False,
                                                  "reason": "no idle watcher report yet"}),
                               mode=modes.get(n.name, "auto"), reserved=resv.get(n.name))
                 if n.role == "daily" else None} for n in nodes]


# ---------------------------------------------------------------- HTTP API
PROC_TCP = "/proc/net/tcp"


def from_root(client: tuple, server: tuple) -> bool:
    """Is this local connection's other end a root process (tailscaled)? Only an open one (state 01)
    counts: a closed socket is listed as uid 0 whoever made it. True where there is no /proc (tests on a Mac)."""
    def hexed(a):
        return f"{int.from_bytes(socket.inet_aton(a[0]), sys.byteorder):08X}:{a[1]:04X}"
    try:
        with open(PROC_TCP) as f:
            rows = [line.split() for line in f][1:]
    except FileNotFoundError:
        return not sys.platform.startswith("linux")
    want = [hexed(client), hexed(server), "01"]
    return any(r[1:4] == want and r[7] == "0" for r in rows if len(r) > 7)


@functools.lru_cache(maxsize=256)
def tailnet_ips(ip: str) -> frozenset[str]:
    """Every tailnet address of the machine that has this one (a laptop's IPv6 address isn't in Nomad)."""
    p = subprocess.run(["tailscale", "whois", "--json", ip], capture_output=True, text=True, timeout=10, check=True)
    return frozenset(a.split("/")[0] for a in json.loads(p.stdout)["Node"]["Addresses"])


def from_cluster(sched: Scheduler, ip: str) -> bool:
    """Did the proxy get this request from a cluster laptop? They are all signed in to Tailscale as Fred, so a
    job's (or the caretaker's) curl https://wombat.<tailnet> carries his login. True too when it can't be told."""
    try:
        ipaddress.ip_address(ip)
        ips = {ip} if ip.startswith("100.") else tailnet_ips(ip)
        daily = {r[0] for r in sched.db().execute("SELECT node FROM seen WHERE role='daily'")}
        nodes = list(sched.raw_nodes)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError):
        return True
    return not nodes or not any("." in a for a in ips) or \
        any(n.get("Address") in ips and n["Name"] not in daily for n in nodes)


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
        self.send_header("X-LB-Now", f"{time.time():.3f}")    # clients time things by the hub's clock
        self.end_headers()
        self.wfile.write(raw)

    def tailnet_user(self) -> str | None:
        """The dashboard's login: `tailscale serve` on this laptop proxies
        https://wombat.<tailnet>.ts.net to us and adds Tailscale-User-Login. Trusted
        only when the request comes from that proxy (our own address), and only for
        logins listed in <state>/dash_users.json."""
        login = self.headers.get("Tailscale-User-Login", "")
        if not login or self.client_address[0] not in (self.server.server_address[0], "127.0.0.1"):
            return None
        if not from_root(self.client_address, self.connection.getsockname()):
            return None                 # a job or the caretaker on this laptop writing the header itself
        if from_cluster(self.server.sched, self.headers.get("X-Forwarded-For", "")):
            return None                 # ... or going through the proxy, which vouches for them as Fred
        try:
            allowed = json.load(open(os.path.join(self.server.sched.state_dir, "dash_users.json")))
        except (OSError, ValueError):
            return None
        return f"dash:{login}" if login in allowed else None

    def authed(self) -> str | None:
        who = self.server.check_token(self.headers.get("X-Nomad-Token", "")) or self.tailnet_user()
        if who is None:
            self.send(401, {"error": "send a valid Nomad ACL token in X-Nomad-Token"})
        return who

    def route(self, method: str) -> None:
        url = urllib.parse.urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        if parts == ["health"]:
            return self.send(200, {"ok": True})
        if parts == ["whoami"]:      # the dashboard: show its buttons only if they will work
            return self.send(200, {"login": self.headers.get("Tailscale-User-Login") or None,
                                   "can_act": self.tailnet_user() is not None})
        # Read-only dashboard and laptops' hardware reports: no token (Tailscale-only listener).
        if method == "GET" and parts in (["dash"], []):
            raw = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dash.html"), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if method == "GET" and parts[:1] == ["skills"]:       # Claude skills (lb/skills.py): open, read-only
            from lb import skills as SK
            try:
                if parts == ["skills"]:
                    return self.send(200, SK.index())
                if parts in (["skills", "install"], ["skills", "claude-md"]):
                    raw = (SK.installer() if parts[1] == "install" else SK.claude_md()).encode()
                else:
                    raw = SK.read(parts[1], "/".join(parts[2:]))
            except LookupError as e:
                return self.send(404, {"error": str(e)})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if method == "GET" and parts in (["spend"], ["board"]):
            page = "spend.html" if parts == ["spend"] else "agents.html"
            raw = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), page), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(raw)
            return
        if method == "GET" and parts == ["u"]:
            # One line of Claude usage for agents (~25 tokens): check before big runs.
            try:
                base = f"http://{self.server.server_address[0]}:7480"
                with urllib.request.urlopen(base + "/usage", timeout=20) as r:
                    u = json.loads(r.read())
                try:
                    with urllib.request.urlopen(base + "/history?hours=2", timeout=20) as r:
                        hist = (json.loads(r.read()) or {}).get("default") or []
                except Exception:
                    hist = []
                line = usage_line(u, rows=hist)
            except Exception as e:
                line = f"usage unknown (lb-ledger not answering: {e}); be frugal"
            raw = (line + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if method == "GET" and parts[:1] in (["usage"], ["slots"], ["claims"], ["plan"], ["usage-log"], ["msg"]) or \
                (method == "GET" and parts == ["usage-history"]):
            # Claude plan usage, from lb-ledger on this machine (:7480): one address for agents.
            path = "/history" if parts == ["usage-history"] else url.path
            try:
                with urllib.request.urlopen(f"http://{self.server.server_address[0]}:7480{path}"
                                            + (f"?{url.query}" if url.query else ""), timeout=20) as r:
                    return self.send(200, json.loads(r.read()))
            except urllib.error.HTTPError as e:
                try:
                    return self.send(e.code, json.loads(e.read()))
                except ValueError:
                    return self.send(e.code, {"error": str(e)})
            except Exception as e:
                return self.send(502, {"error": f"lb-ledger not answering: {e}"})
        if method == "GET" and parts == ["alerts"]:
            return self.send(200, self.server.sched.alerts_view())
        if method == "GET" and parts == ["push", "key"]:
            return self.send(200, {"key": self.server.sched.vapid().public})
        if method == "POST" and parts in (["push", "subscribe"], ["push", "test"]):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4000:
                return self.send(413, {"error": "too big"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if parts[1] == "test":
                    return self.send(200, {"sent": self.server.sched.push_all("test from dashboard")})
                return self.send(200, self.server.sched.push_subscribe(body))
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if method == "GET" and (parts == ["sw.js"] or (len(parts) == 2 and parts[0] == "pwa")):
            name = "sw.js" if parts == ["sw.js"] else parts[1]
            types = {".js": "text/javascript", ".png": "image/png", ".webmanifest": "application/manifest+json"}
            ext = os.path.splitext(name)[1]
            d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pwa")
            if ext not in types or "/" in name or name.startswith(".") or not os.path.exists(os.path.join(d, name)):
                return self.send(404, {"error": "not found"})
            raw = open(os.path.join(d, name), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", types[ext])
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(raw)
            return
        if method == "GET" and parts == ["learned"]:
            return self.send(200, self.server.sched.learned_view())
        if method == "GET" and parts == ["load", "history"]:
            q = urllib.parse.parse_qs(url.query)
            hours = min(float(q.get("hours", ["24"])[0]), 24 * 90)
            step = int(q.get("step", [max(60, int(hours * 3600 / 400))])[0])
            return self.send(200, self.server.sched.load_history(time.time() - hours * 3600, step))
        if method == "GET" and parts == ["dash", "data"]:
            return self.send(200, self.server.sched.dash_data())
        # Cluster inspection (lb/clusterview.py): read-only, for people and AIs.
        if method == "GET" and parts[:1] == ["cluster"]:
            from lb import clusterview as cv
            q = urllib.parse.parse_qs(url.query)
            node = (q.get("node") or [""])[0]
            if parts == ["cluster"]:
                return self.send(200, cv.overview(self.server.sched))
            if parts == ["cluster", "procs"] and node:
                return self.send(200, cv.procs(self.server.sched, node, (q.get("sort") or ["cpu"])[0],
                                               int((q.get("limit") or ["25"])[0])))
            if parts == ["cluster", "disk"] and node:
                return self.send(200, cv.disk(self.server.sched, node))
            return self.send(404, {"error": "try /cluster, /cluster/procs?node=X, /cluster/disk?node=X"})
        if method == "POST" and len(parts) == 3 and parts[0] == "inspect":
            from lb import clusterview as cv
            n = int(self.headers.get("Content-Length") or 0)
            try:
                return self.send(200, cv.put(self.server.sched, parts[1], parts[2], self.rfile.read(min(n, cv.MAX_REPORT + 1))))
            except (LookupError, ValueError) as e:
                return self.send(400, {"error": str(e)})
        if parts == ["mcp"]:
            from lb import clusterview as cv
            if method != "POST":
                return self.send(405, {"error": "MCP: POST JSON-RPC here (streamable HTTP, JSON responses)"})
            n = int(self.headers.get("Content-Length") or 0)
            try:
                msg = json.loads(self.rfile.read(min(n, 1 << 20)) or b"{}")
            except ValueError:
                return self.send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            out = [cv.mcp(self.server.sched, m) for m in msg] if isinstance(msg, list) else cv.mcp(self.server.sched, msg)
            if out is None or out == [None] * (len(msg) if isinstance(msg, list) else 1):
                self.send_response(202); self.send_header("Content-Length", "0"); self.end_headers()
                return
            return self.send(200, [o for o in out if o] if isinstance(out, list) else out)
        if method == "POST" and len(parts) == 2 and parts[0] == "hw":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4000:
                return self.send(413, {"error": "too big"})
            try:
                return self.send(200, self.server.sched.put_hw(parts[1], json.loads(self.rfile.read(n) or b"{}")))
            except (LookupError, ValueError) as e:
                return self.send(400, {"error": str(e)})
        if method == "GET" and parts == ["heat"]:
            return self.send(200, heathub.view(self.server.sched))
        if method == "POST" and len(parts) == 2 and parts[0] == "heat":      # lb-heat on a laptop
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4000:
                return self.send(413, {"error": "too big"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("a JSON object, please")
                return self.send(200, heathub.put(self.server.sched, parts[1], body))
            except (LookupError, ValueError) as e:
                return self.send(400, {"error": str(e)})
        who = self.authed()
        if who is None:
            return
        s = self.server.sched
        q = urllib.parse.parse_qs(url.query, keep_blank_values=True)
        try:
            if method == "POST" and len(parts) == 3 and parts[0] == "nodes" and parts[2] == "forgive":
                return self.send(200, {"node": parts[1], "jobs_cleared": s.forgive(parts[1])})
            if method == "POST" and parts == ["jobs"]:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 1_000_000:
                    return self.send(413, {"error": "too big"})
                return self.send(201, s.enqueue(json.loads(self.rfile.read(n) or b"{}"), who))
            if method == "GET" and parts == ["jobs"]:
                states = [x for v in q.get("state", []) for x in v.split(",")]
                if not states:
                    states = ["all"] if q.get("group") else list(ACTIVE)
                if states == ["all"]:
                    states = list(ACTIVE + FINAL)
                limit = int(q.get("limit", ["200"])[0])
                where, vals = [f"state IN ({','.join('?' * len(states))})"], list(states)
                for key, col in (("owner", "owner"), ("kind", "kind"), ("group", "grp")):
                    if q.get(key):
                        where.append(f"{col}=?")
                        vals.append(q[key][0])
                rows = s.db().execute(f"SELECT * FROM jobs WHERE {' AND '.join(where)} "
                                      "ORDER BY submitted DESC LIMIT ?", [*vals, limit]).fetchall()
                return self.send(200, [s.job_view(r) for r in rows])
            if method == "DELETE" and parts == ["jobs"] and q.get("group"):
                return self.send(200, s.cancel_group(q["group"][0]))
            if len(parts) == 2 and parts[0] == "jobs":
                if method == "GET":
                    r = s.db().execute("SELECT * FROM jobs WHERE id=?", (parts[1],)).fetchone()
                    return self.send(200, s.job_view(r, full=True)) if r else self.send(404, {"error": "no such job"})
                if method == "PATCH":
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 200_000:
                        return self.send(413, {"error": "too big"})
                    return self.send(200, s.edit(parts[1], json.loads(self.rfile.read(n) or b"{}"), who))
                if method == "DELETE":
                    res = s.cancel(parts[1])
                    return self.send(200, res) if res else self.send(404, {"error": "no such job"})
            if method == "POST" and len(parts) == 3 and parts[0] == "jobs" and parts[2] in ("bump", "again"):
                return self.send(200, s.bump(parts[1], who) if parts[2] == "bump" else s.again(parts[1], who))
            if method == "GET" and len(parts) == 3 and parts[0] == "jobs" and parts[2] == "logs":
                kind = (q.get("type") or ["stdout"])[0]
                att = (q.get("attempt") or [""])[0]
                offset = int((q.get("offset") or ["0"])[0] or 0)
                path = s.log_path(parts[1], kind, int(att) if att else None)
                if not att:     # a running job: its current attempt, not an earlier one's saved log
                    r = s.db().execute("SELECT state, alloc_id FROM jobs WHERE id=?", (parts[1],)).fetchone()
                    if r and r["state"] == "running" and r["alloc_id"]:
                        try:
                            resp = s.live_logs(r["alloc_id"], kind, offset)
                        except urllib.error.HTTPError:
                            return self.send(404, {"error": "no output yet"})
                        with resp:
                            data = resp.read(LOG_CAP)
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("X-Lb-Job-State", "running")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                if not os.path.exists(path):
                    return self.send(404, {"error": f"no saved {kind} for {parts[1]} (still running, "
                                                    "older than 24 h, or the job never started)"})
                size = os.path.getsize(path)
                offset = min(max(offset, 0), size)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("X-Lb-Job-State", "finished")
                self.send_header("Content-Length", str(size - offset))
                self.end_headers()
                with open(path, "rb") as f:
                    f.seek(offset)
                    shutil.copyfileobj(f, self.wfile, 1 << 20)
                return
            if method == "GET" and parts == ["nodes"]:
                return self.send(200, s.nodes_view())
            if parts[:1] in (["daily"], ["bench"]) and method == "POST" and len(parts) in (2, 3):
                n = int(self.headers.get("Content-Length") or 0)
                if n > 100_000:
                    return self.send(413, {"error": "too big"})
                body = json.loads(self.rfile.read(n) or b"{}")
                if parts[0] == "bench" and len(parts) == 2:
                    return self.send(200, s.put_bench(parts[1], str(body.get("text", ""))))
                if parts[0] == "daily" and len(parts) == 2:
                    return self.send(200, s.daily_report(parts[1], body))
                if parts[0] == "daily" and parts[2] == "mode":
                    return self.send(200, s.set_daily_mode(parts[1], str(body.get("mode", "")), who,
                                                           body.get("hours"), str(body.get("note", ""))))
                if parts[0] == "daily" and parts[2] == "preempt":
                    return self.send(200, s.preempt(parts[1], str(body.get("reason", "")),
                                                    str(body.get("which") or "cpu")))
            if method == "POST" and parts == ["heat"]:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 4000)) or b"{}")
                res = heathub.set_mode(s, str(body.get("mode") or ""), who, body.get("seconds"),
                                       str(body.get("by") or ""), str(body.get("reason") or ""))
                log("heat mode", res["mode"], "until", res["until"], "by", res["by"] or who, "login", who, res["reason"] or "")
                return self.send(200, res)
            if method == "GET" and parts == ["daily"]:
                return self.send(200, s.daily_view())
            if parts[:1] == ["leases"]:
                body: dict = {}
                if method == "POST":
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 20_000_000:
                        return self.send(413, {"error": "too big"})
                    body = json.loads(self.rfile.read(n) or b"{}")
                if len(parts) == 1:
                    if method == "POST":
                        return self.send(201, s.lease(body, who))
                    if method == "GET":
                        return self.send(200, s.leases_view("all" in q))
                node = parts[1] if len(parts) > 1 else ""
                if method == "DELETE" and len(parts) == 2:
                    return self.send(200, s.release(node, (q.get("state") or [None])[0]))
                act = parts[2] if len(parts) == 3 else ""
                if method == "GET" and act == "baseline":
                    return self.send(200, {"node": node, "text": s.get_baseline(node)})
                if method == "POST":
                    if act == "baseline":
                        return self.send(200, s.put_baseline(node, str(body.get("text", ""))))
                    if act == "extend":
                        return self.send(200, s.extend(node, float(body.get("seconds") or 0)))
                    if act == "decide":
                        return self.send(200, s.decide(node, str(body.get("decision")), str(body.get("why", ""))))
                    if act == "restore":
                        return self.send(200, s.restoring(node))
                    if act == "probe":
                        return self.send(200, s.probe(node))
                    if act == "ready":
                        return self.send(200, s.ready(node, str(body.get("why", ""))))
                    if act == "needs-reinstall":
                        return self.send(200, s.needs_reinstall(node, str(body.get("why", ""))))
            if parts[:1] == ["maint"]:
                if method == "GET" and len(parts) == 1:
                    return self.send(200, s.maint_view("all" in q))
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if method == "POST" and n else {}
                if method == "POST" and len(parts) == 1:
                    return self.send(201, s.maint_add(body, who))
                if method == "POST" and len(parts) == 3:
                    return self.send(200, s.maint_set(int(parts[1]), parts[2], str(body.get("note", ""))))
            if parts and parts[0] == "proposals":       # caretaker fixes Fred approves (lb/proposals.py)
                from lb import proposals as PR
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if method == "POST" else {}
                if method == "GET" and parts == ["proposals"]:
                    return self.send(200, PR.listing(s.db()))
                if method == "POST" and parts == ["proposals"]:
                    # It becomes an alert, so alert_tick pings Fred's phone within a minute.
                    return self.send(201, PR.add(s.db(), str(body.get("text", "")), list(body.get("cmds") or [])))
                if method == "POST" and len(parts) == 3 and parts[2] in ("approve", "reject"):
                    if not self.tailnet_user():       # Fred on the dashboard only, never a token
                        return self.send(403, {"error": "approve on the dashboard"})
                    return self.send(200, PR.decide(s.db(), int(parts[1]), parts[2] == "approve", who))
                if method == "POST" and len(parts) == 3 and parts[2] == "done":
                    return self.send(200, PR.done(s.db(), int(parts[1]), str(body.get("result", ""))))
            if parts and parts[0] == "agents":          # agent board (lb/agents.py)
                from lb import agents as AG
                n = int(self.headers.get("Content-Length") or 0)
                if n > 400_000:
                    return self.send(413, {"error": "too big"})
                body = json.loads(self.rfile.read(n) or b"{}") if method == "POST" else {}
                if method == "POST" and parts == ["agents", "beat"]:
                    return self.send(200, AG.beat(s.db(), body))
                if method == "GET" and parts == ["agents"]:
                    return self.send(200, AG.board(s.db()))
                if method == "GET" and len(parts) == 3 and parts[2] == "chat":
                    return self.send(200, AG.chat(s.db(), parts[1]))
                if method == "POST" and len(parts) == 3 and parts[2] == "message":
                    return self.send(200, AG.message(s.db(), parts[1], body.get("text"), body.get("from") or who))
            if method == "GET" and parts == ["reclaim"]:
                return self.send(200, s.reclaim_view())
            if method == "GET" and parts == ["history"]:
                rows = s.db().execute("SELECT * FROM history ORDER BY kind, node").fetchall()
                return self.send(200, [dict(r) for r in rows])
            return self.send(404, {"error": "unknown path"})
        except LookupError as e:
            return self.send(404, {"error": str(e)})
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            return self.send(400, {"error": str(e)})
        except urllib.error.HTTPError as e:      # Nomad refused (e.g. token lacks node:write)
            return self.send(502, {"error": f"Nomad said {e.code} {e.reason}"})

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")

    def do_PATCH(self):
        self.route("PATCH")


# ---------------------------------------------------------------- client
def sched_url() -> str:
    """LB_SCHED, else the Nomad server's address from inventory.ini on PORT."""
    if os.environ.get("LB_SCHED"):
        return os.environ["LB_SCHED"].rstrip("/")
    from lb.nomad import default_addr
    host = urllib.parse.urlparse(default_addr()).hostname
    return f"http://{host}:{PORT}"


CLOCK_SKEW = 0.0   # hub clock - this machine's clock, from the last reply (the Mac ran 1 h slow, Dec 2026)


def hub_now() -> float:
    return time.time() + CLOCK_SKEW


def api(method: str, path: str, body: dict | None = None, timeout: float = 15):
    from lb.nomad import Nomad
    token = Nomad().token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(sched_url() + path, data=data, method=method)
    req.add_header("X-Nomad-Token", token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    # Reads retry a dropped connection (the hub restarting, a Wi-Fi blip);
    # POST never does, so a job is never submitted twice.
    tries = 3 if method in ("GET", "DELETE") else 1
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                hub = r.headers.get("X-LB-Now")
                if hub:
                    global CLOCK_SKEW
                    CLOCK_SKEW = float(hub) - time.time()
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", "")
            except Exception:
                msg = ""
            raise SystemExit(f"lb-sched: {e.code} {msg or e.reason}")
        except (ConnectionError, urllib.error.URLError, TimeoutError) as e:
            if attempt == tries - 1:
                raise SystemExit(f"lb-sched: hub unreachable ({e}); the job itself is unaffected, "
                                 "retry `lb.sched wait <id>`")
            time.sleep(2 * (attempt + 1))


def api_raw(path: str, out, timeout: float = 120) -> None:
    """Stream a plain-text endpoint (job logs) to `out` (a binary file)."""
    from lb.nomad import Nomad
    req = urllib.request.Request(sched_url() + path)
    req.add_header("X-Nomad-Token", Nomad().token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            shutil.copyfileobj(r, out, 1 << 20)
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
    q = {"state": "all" if (args.all or args.group) else "queued,dispatched,running",
         "limit": str(args.limit or (50 if args.all else 500))}
    for k in ("owner", "kind", "group"):
        if getattr(args, k):
            q[k] = getattr(args, k)
    jobs = api("GET", "/jobs?" + urllib.parse.urlencode(q))
    nodes = api("GET", "/nodes")
    now = hub_now()
    print(f"{'JOB':<30} {'STATE':<10} {'PRI':>3} {'KIND':<16} {'WHERE':<10} {'EST':>12}  NOTE")
    rank = {"running": 0, "dispatched": 1, "queued": 2, "done": 3, "failed": 4, "cancelled": 5}
    for j in sorted(jobs, key=lambda j: (rank[j["state"]], -j["priority"], j["submitted"])):
        e = j.get("estimate") or {}
        where = j.get("node") or (("->" + j["held_for"]) if j.get("held_for") else "")
        if j["state"] == "running" and j.get("started"):
            note = f"running {fmt_s(now - j['started'])}"
        elif j["state"] == "queued" and j.get("why"):
            note = j["why"][:70]
        elif j["state"] == "queued" and e:
            note = f"wait {fmt_s(e.get('wait'))} + move {fmt_s(e.get('transfer'))}"
        elif j["state"] in FINAL:
            note = f"exit {j.get('exit_code')} in {fmt_s(j.get('run_s'))}" + (
                f" ({j['error'][:40]})" if j.get("error") and j["state"] == "failed" else "")
        else:
            note = ""
        est = f"{fmt_s(e.get('run'))}/{fmt_s(e.get('finish'))}" if e else "-"
        print(f"{j['id']:<30} {j['state']:<10} {j['priority']:>3} {j['kind'][:16]:<16} {where:<10} {est:>12}  {note}")
    leases = api("GET", "/leases")
    for l in leases:            # a laptop someone holds is in use: show it like a job
        since = f"since {time.strftime('%a %H:%M', time.localtime(l['started']))}" if l.get("started") else ""
        print(f"{'(lease ' + str(l['id']) + ')':<30} {l['state']:<10} {'-':>3} {'lease':<16} {l['node']:<10} {'-':>12}  "
              + ", ".join(x for x in (l.get("title") or l["reason"], l["owner"], since,
                                      f"{fmt_s(l['left_s'])} left" if l["left_s"] is not None else "",
                                      f"all {l['cores']} cores, {l['mem_mb'] / 1024:.0f} GB" if l.get("cores") else "") if x))
    if not jobs and not leases:
        print("(no active jobs)")
    if leases:
        print(f"\n{'LEASED':<8} {'STATE':<15} {'OWNER':<18} {'LEFT':>6}  REASON / NOTE")
        for l in leases:
            print(f"{l['node']:<8} {l['state']:<15} {l['owner'][:18]:<18} {fmt_s(l['left_s']):>6}  "
                  f"{(l['reason'] or '')[:40]}" + (f"  [{l['decision']}]" if l.get("decision") else "")
                  + ("  ** NOMAD SERVER **" if l.get("warning") else ""))
    w = max([8] + [len(n["name"]) for n in nodes])
    print(f"\n{'LAPTOP':<{w}} {'SPEED':>5} {'IDLE':>5} {'CPU FREE':>13} {'MEM FREE':>13}  JOBS")
    for n in sorted(nodes, key=lambda n: (n.get("role") == "daily", n["name"])):
        line = (f"{n['name']:<{w}} {n['speed']:>5.2f} {n['idle_frac']:>5.0%} {n['cpu_free']:>6}/{n['cpu_total']:<6} "
                f"{n['mem_free']:>6}/{n['mem_total']:<6}  {len(n['jobs'])} ours, {n['nomad_allocs']} allocs"
                + (f", {len(n['waiting_for_it'])} waiting" if n["waiting_for_it"] else ""))
        if n.get("os", "linux") != "linux":
            line += f"  [{n['os']}/{n['arch']}]"
        d = n.get("daily")
        if d:   # idle-only daily laptop: idle (in the pool) / active / paused / preempting / blocked
            line += (f"  DAILY {d['state'].upper()}" + (" (fake)" if d.get("fake") else "")
                     + (f": {d['reason']}" if d.get("reason") else ""))
        print(line)
    for l in leases:
        if l.get("cores") and l["node"] not in {n["name"] for n in nodes}:
            c, m = l["cores"] * CPU_PER_CORE, l["mem_mb"]
            print(f"{l['node']:<{w}} {'-':>5} {'-':>5} {0:>6}/{c:<6} {0:>6}/{m:<6}  taken: {l['title']}")
    return 0


def wait_one(job_id: str, deadline: float | None):
    while True:
        j = api("GET", f"/jobs/{job_id}")
        if j["state"] in FINAL:
            return j
        if deadline and time.time() > deadline:
            return None
        time.sleep(3)


def five_rate(rows: list, now: float) -> float | None:
    """%/h of the 5-hour window over the last hour (rows: ts, five_pct, five_reset, ...)."""
    rows = [r for r in rows if r[1] is not None]
    if not rows:
        return None
    win = [r for r in rows if r[0] >= now - 3600 and r[2] == rows[-1][2]]
    if len(win) < 2 or win[-1][0] - win[0][0] < 600:
        return None
    return max(0.0, (win[-1][1] - win[0][1]) / ((win[-1][0] - win[0][0]) / 3600))


def usage_line(u: dict, now: float | None = None, rows: list | None = None) -> str:
    """'5h 99% (resets 29m) | week 22% (resets 4.4d) | STOP: ...' from lb-ledger /usage."""
    now = now or u.get("now") or time.time()
    a = (u.get("accounts") or {}).get("default") or {}
    def part(name, k):
        w = a.get(k) or {}
        if w.get("pct") is None:
            return f"{name} ?"
        left = (w.get("resets_at") or now) - now
        return f"{name} {w['pct']:.0f}% (resets {fmt_s(max(left, 0))})"
    adv = a.get("advice") or {}
    if (a.get("age_s") or 0) > 3600:     # an old reading says nothing about now: be careful
        return (f"{part('5h', 'five_hour')} | {part('week', 'seven_day')} | USAGE UNKNOWN: last reading "
                f"{fmt_s(a['age_s'])} old; no big runs or new agents until it's fresh")
    verdict = ("STOP: no new agents, finish small" if adv.get("stop_now") else
               "OK for new agents" if adv.get("new_agents_ok") else "no new agents; keep work small")
    why = f" ({adv['why']})" if adv.get("why") else ""
    stale = f" [reading {fmt_s(a['age_s'])} old]" if (a.get("age_s") or 0) > 900 else ""
    hit = ""
    fh = a.get("five_hour") or {}
    r5 = five_rate(rows or [], now)
    if r5 and fh.get("pct") is not None and fh["pct"] < 100:
        h = (100 - fh["pct"]) / r5 * 3600
        to_reset = (fh.get("resets_at") or now) - now
        hit = (f" | 5h full in {fmt_s(h)} at {r5:.0f}%/h" if h < to_reset
               else f" | 5h: {fh['pct'] + r5 * to_reset / 3600:.0f}% by reset at {r5:.0f}%/h")
    return f"{part('5h', 'five_hour')} | {part('week', 'seven_day')}{hit} | {verdict}{why}{stale}"


BIGGEST_LAPTOP_MB = 14500     # 16 GB laptops less the OS and headroom (possum, dingo, koala, numbat)


def report_card(j: dict) -> dict:
    """Asked vs used, for the agent that sized the job: memory, cores, time. `loud`
    lists what was badly off; `next` suggests the flags for the next run."""
    out: dict = {"loud": [], "next": {}}
    mem, peak = j.get("mem"), j.get("peak_mb")
    # Outgrew its booking and was frozen + resumed with more: the card judges the agent's
    # first --mem, not the bigger one the guard gave it.
    grown = [int(m) for a in (j.get("attempt_log") or [])
             for m in re.findall(r"paused for memory at --mem (\d+) MB", str(a.get("why") or ""))]
    if grown and mem:
        out["loud"].append(f"MEMORY UNDER-BOOKED: --mem {min(grown)} MB was too small; the job was frozen and "
                           f"resumed with {mem} MB (that costs time).")
        mem = min(grown)
    if mem and peak:
        fit = max(256, int(peak * 1.25) + 128)      # the scheduler's own rule (enqueue)
        out["mem"] = f"memory: booked {mem} MB, peak {peak} MB"
        if peak > mem:
            out["loud"].append(f"MEMORY UNDER-BOOKED: used {peak} MB, booked {mem} MB (it could have been "
                               f"frozen or killed). Next time --mem {fit}")
        elif mem > 1.5 * fit and mem - fit > 1024:
            out["loud"].append(f"MEMORY OVER-BOOKED {mem / max(peak, 1):.0f}x: booked {mem} MB, used {peak} MB; "
                               f"{(mem - peak) / 1024:.1f} GB sat idle that other jobs needed. Next time --mem {fit}")
        out["next"]["mem"] = fit
        if fit > BIGGEST_LAPTOP_MB:
            out["loud"].append(f"TOO BIG FOR ANY LAPTOP: needs ~{fit} MB, the largest has ~{BIGGEST_LAPTOP_MB} MB "
                               "free for jobs. Split the work or cut per-process memory (fewer workers, smaller chunks)")
    elif mem and j.get("state") == "done":
        out["mem"] = f"memory: booked {mem} MB, peak not measured"
    if "memory" in str(j.get("error") or "").lower() or j.get("exit_code") == 137:
        out["loud"].append("killed or frozen for MEMORY: measure the peak (shard-compute skill, 'Memory') and "
                           "resubmit with a bigger --mem")
    cpu, cores = j.get("cpu"), j.get("cores_used")
    if cpu and cores is not None:
        out["cores"] = f"cores: booked {cpu / 1000:g}, used {cores:.1f}"
        if cpu >= 2000 and cores < cpu / 1000 / 2.5:
            out["loud"].append(f"CORES OVER-BOOKED: booked {cpu / 1000:g}, used {cores:.1f} (is the program "
                               "single-threaded, or sized from nproc instead of $LB_CPUS?)")
        out["next"]["cpu"] = max(1000, int(round(max(cores, 0.5))) * 1000)
    est, run = j.get("est_s"), j.get("run_s")
    if est and run:
        out["time"] = f"time: estimated {fmt_s(est)}, took {fmt_s(run)}"
        if run > 3 * est or est > 3 * run:
            out["loud"].append(f"TIME ESTIMATE OFF {max(run / est, est / run):.0f}x: --est {est:.0f}, took "
                               f"{run:.0f} s. Next time --est {run:.0f}")
        out["next"]["est"] = round(run)
        if j.get("heat_speed"):
            out["time"] += f" at ~{j['heat_speed']:.0%} speed (laptop held cool; allowed for in what is learned)"
    return out


def card_lines(c: dict) -> list[str]:
    lines = ["report card: " + " | ".join(c[k] for k in ("mem", "cores", "time") if c.get(k))] \
        if any(c.get(k) for k in ("mem", "cores", "time")) else []
    lines += ["  !! " + x for x in c["loud"]]
    return lines


def cmd_wait(args) -> int:
    """Wait for one or more jobs. One job: print its output tails. Several: one
    line per job as each finishes. Exit 0 only if every job succeeded."""
    deadline = time.time() + args.timeout if args.timeout else None
    ids = list(args.id)
    if args.group:
        ids += [j["id"] for j in api("GET", "/jobs?" + urllib.parse.urlencode(
            {"group": args.group, "state": "all", "limit": "5000"}))]
    if not ids:
        raise SystemExit("lb-sched: no jobs to wait for")
    worst = 0
    pending = set(ids)
    while pending:
        # A group: one small list tells which jobs ended; full records only for those.
        going: set[str] = set()
        if args.group:
            going = {j["id"] for j in api("GET", "/jobs?" + urllib.parse.urlencode(
                {"group": args.group, "state": "all", "limit": "5000"})) if j["state"] not in FINAL}
        for job_id in sorted(pending):
            if job_id in going:         # not listed (moved to another group): ask for it by id
                continue
            j = api("GET", f"/jobs/{job_id}")
            if j["state"] not in FINAL:
                continue
            pending.discard(job_id)
            code = int(j.get("exit_code") or 0) if j["state"] == "done" else (int(j.get("exit_code") or 1) or 1)
            worst = worst or code
            card = report_card(j)
            if args.json:
                print(json.dumps({"id": j["id"], "state": j["state"], "exit": j.get("exit_code"),
                                  "node": j.get("node"), "run_s": j.get("run_s"),
                                  "attempts": j.get("attempts"), "group": j.get("grp"),
                                  "error": j.get("error"), "mem": j.get("mem"), "peak_mb": j.get("peak_mb"),
                                  "card": card}), flush=True)
                continue
            print(f"{j['id']}: {j['state']} on {j.get('node')} exit {j.get('exit_code')} "
                  f"in {fmt_s(j.get('run_s'))} (estimated {fmt_s((j.get('estimate') or {}).get('run'))})",
                  flush=True)
            for line in card_lines(card):
                print(line, flush=True)
            if len(ids) == 1:
                if j.get("stdout_tail"):
                    print("--- stdout (tail; full: lb.sched logs " + j["id"] + ")\n" + j["stdout_tail"].rstrip())
                if j.get("stderr_tail") and (j["state"] != "done" or args.stderr):
                    print("--- stderr (tail; full: lb.sched logs " + j["id"] + " --stderr)\n"
                          + j["stderr_tail"].rstrip())
                elif j.get("stderr_tail"):
                    print(f"(stderr has output: lb.sched logs {j['id']} --stderr)")
        if pending:
            if deadline and time.time() > deadline:
                print(f"still waiting after {args.timeout}s: {' '.join(sorted(pending))}", file=sys.stderr)
                return 124
            time.sleep(3)
    return worst


def cmd_logs(args) -> int:
    q = f"type={'stderr' if args.stderr else 'stdout'}" + (f"&attempt={args.attempt}" if args.attempt else "")
    j = api("GET", f"/jobs/{args.id}")
    print(f"[{j['id']}: attempt {args.attempt or j.get('attempts')} on {j.get('node') or '-'}, {j['state']}]",
          file=sys.stderr, flush=True)
    if not args.follow:
        api_raw(f"/jobs/{args.id}/logs?{q}", sys.stdout.buffer)
        sys.stdout.flush()
        return 0
    # Follow: poll from the byte we have, until the job is over and its saved log is drained.
    from lb.nomad import Nomad
    token, offset = Nomad().token, 0
    while True:
        state = api("GET", f"/jobs/{args.id}")["state"]
        req = urllib.request.Request(sched_url() + f"/jobs/{args.id}/logs?{q}&offset={offset}")
        req.add_header("X-Nomad-Token", token)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
        except urllib.error.HTTPError:
            data = b""
        except (ConnectionError, urllib.error.URLError, TimeoutError):
            data = b""
        if data:
            sys.stdout.buffer.write(data)
            sys.stdout.flush()
            offset += len(data)
        if state in FINAL and not data:
            return 0
        if state == "cancelled":
            return 0
        time.sleep(2)


def cmd_kinds(args) -> int:
    rows = api("GET", "/history")
    if args.kind:
        rows = [r for r in rows if r["kind"] == args.kind]
    if not rows:
        print("(nothing learned yet)")
        return 0
    print(f"{'KIND':<24} {'LAPTOP':<18} {'LEARNED RUN':>11} {'RUNS':>5}  UPDATED")
    for r in sorted(rows, key=lambda r: (r["kind"], r["run_s"])):
        print(f"{r['kind'][:24]:<24} {r['node']:<18} {fmt_s(r['run_s']):>11} {r['n']:>5}  "
              f"{time.strftime('%d %b %H:%M', time.localtime(r['updated']))}")
    return 0


def parse_duration(s: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", s.strip())
    if not m:
        raise SystemExit(f"lb-sched: not a duration: {s!r} (e.g. 90m, 6h, 2d)")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def parse_when(s: str) -> float:
    """now | +2h | 2026-12-22 09:00 | 09:00 (today, or tomorrow if past)."""
    s = s.strip()
    if s in ("now", ""):
        return time.time()
    if s.startswith("+"):
        return time.time() + parse_duration(s[1:])
    import datetime as _dt
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return _dt.datetime.strptime(s, fmt).timestamp()
        except ValueError:
            pass
    try:
        t = _dt.datetime.combine(_dt.date.today(), _dt.datetime.strptime(s, "%H:%M").time())
        if t.timestamp() < time.time():
            t += _dt.timedelta(days=1)
        return t.timestamp()
    except ValueError:
        raise SystemExit(f"lb-sched: not a time: {s!r} (now, +2h, 09:00, 2026-12-22 09:00)")


def cmd_maint(args) -> int:
    if args.action in (None, "list"):
        rows = api("GET", "/maint" + ("?all" if args.all else ""))
        if not rows:
            print("(no maintenance planned)")
        for m in rows:
            print(f"#{m['id']:<4} {m['node']:<8} {m['state']:<12} due {time.strftime('%a %d %b %H:%M', time.localtime(m['due']))}"
                  f"  jobs {m['running_jobs']}" + (f"  every {fmt_s(m['every_s'])}" if m.get("every_s") else "")
                  + f"  {m['task']}")
        return 0
    if args.action == "add":
        if not args.target or not args.task:
            raise SystemExit("lb-sched: maint add NODE|all --task '...' [--at now|+2h|09:00] [--every 30d] [--lead 1h]")
        body = {"node": args.target, "task": args.task, "due": parse_when(args.at),
                "lead_s": parse_duration(args.lead), "every_s": parse_duration(args.every) if args.every else None}
        for m in api("POST", "/maint", body):
            print(f"#{m['id']} {m['node']}: {m['state']} ({m['running_jobs']} job(s) still running there)")
        return 0
    if not args.target:
        raise SystemExit(f"lb-sched: maint {args.action} <id>")
    m = api("POST", f"/maint/{int(args.target)}/{args.action}", {"note": args.note or ""})
    print(f"#{m['id']} {m['node']}: {m['state']}")
    return 0


def coord_log(line: str) -> None:
    """START/STOP lines in ~/usage-coord/log.md (on the Mac), where sessions announce big work."""
    path = os.path.expanduser("~/usage-coord/log.md")
    if os.path.isdir(os.path.dirname(path)):
        with open(path, "a") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + line + "\n")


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
    st.add_argument("-a", "--all", action="store_true", help="include finished jobs (last 50, or --limit)")
    st.add_argument("--owner")
    st.add_argument("--kind")
    st.add_argument("--group", help="one batch, finished jobs included")
    st.add_argument("--limit", type=int)
    w = sub.add_parser("wait", help="block until job(s) finish; print exit and output tail")
    w.add_argument("id", nargs="*")
    w.add_argument("--group", help="every job in this batch")
    w.add_argument("--json", action="store_true", help="one JSON line per job as it finishes")
    w.add_argument("--timeout", type=float, default=0)
    w.add_argument("--stderr", action="store_true", help="also print the stderr tail on success")
    lg = sub.add_parser("logs", help="a job's full stdout (or --stderr); -f while it runs; kept 24 h")
    lg.add_argument("id")
    lg.add_argument("--stderr", action="store_true")
    lg.add_argument("--attempt", type=int, help="a specific attempt's log (default: the latest)")
    lg.add_argument("-f", "--follow", action="store_true", help="stream while it runs, until it ends")
    kd = sub.add_parser("kinds", help="learned run time per job kind and laptop")
    kd.add_argument("--kind")
    c = sub.add_parser("cancel", help="cancel queued or running job(s)")
    c.add_argument("id", nargs="?")
    c.add_argument("--group", help="every unfinished job in this batch")
    ed = sub.add_parser("edit", help="change a queued job in place (same id): sizes, estimate, kind, group, command")
    ed.add_argument("id")
    ed.add_argument("--owner", help="the job's owner (default: as lb.submit works it out)")
    for f, t in (("name", str), ("kind", str), ("group", str), ("cpu", int), ("mem", int), ("est", float),
                 ("timeout", float)):
        ed.add_argument(f"--{f}", type=t)
    ed.add_argument("new_command", nargs=argparse.REMAINDER, help="-- new command")
    mv = sub.add_parser("move", help="reorder your queue: put a queued job before/after another of yours")
    mv.add_argument("id")
    g = mv.add_mutually_exclusive_group(required=True)
    g.add_argument("--before")
    g.add_argument("--after")
    mv.add_argument("--owner", help="the job's owner (default: as lb.submit works it out)")
    sh = sub.add_parser("show", help="one job as JSON (estimates per laptop, logs)")
    sh.add_argument("id")
    ls = sub.add_parser("lease", help="a whole laptop for one owner (sudo, system changes); see lb/lease.py")
    ls.add_argument("node")
    ls.add_argument("--for", dest="duration", default="6h", help="how long (90m, 6h, 2d; max 7d per grant)")
    ls.add_argument("--reason", help="what it is for (required for a new lease)")
    ls.add_argument("--owner", help="who holds it (default: this machine's name)")
    ls.add_argument("--extend", action="store_true", help="push the expiry out by --for")
    ls.add_argument("--release", action="store_true", help="end the lease")
    ls.add_argument("--state", choices=["clean", "dirty", "wipe"], help="with --release: what you left")
    sub.add_parser("leases", help="current leases as JSON")
    rc = sub.add_parser("reclaim", help="decide and act on dirty laptops (run on a master: Mac or deb)")
    rc.add_argument("--force", action="store_true", help="restore now even if the pool isn't full")
    rc.add_argument("--loop", type=float, metavar="SECONDS", help="keep going, every SECONDS")
    rv = sub.add_parser("reserve", help="deb / the Mac: no new jobs (running ones finish), e.g. while you work on it over SSH")
    rv.add_argument("node")
    rv.add_argument("--hours", type=float, default=4, help="ends by itself after this (default 4, max 72)")
    rv.add_argument("--note", default="", help="who/why, shown on the dashboard")
    rl = sub.add_parser("release", help="end a reservation: the laptop goes back to auto")
    rl.add_argument("node")
    fg = sub.add_parser("forgive", help="a laptop's setup was fixed: let jobs that exited 75 there try it again")
    fg.add_argument("node")
    mt = sub.add_parser("maint", help="planned maintenance: the laptop drains (no new jobs), then you work on it")
    mt.add_argument("action", nargs="?", choices=["list", "add", "start", "done", "cancel"])
    mt.add_argument("target", nargs="?", help="add: a laptop or 'all'; start/done/cancel: the #id")
    mt.add_argument("--task", help="what the maintenance is")
    mt.add_argument("--at", default="now", help="when it's due: now, +2h, 09:00, 2026-12-22 09:00")
    mt.add_argument("--lead", default="1h", help="stop new jobs this long before it's due (default 1h)")
    mt.add_argument("--every", help="repeat, e.g. 30d")
    mt.add_argument("--note")
    mt.add_argument("-a", "--all", action="store_true", help="list finished ones too")
    ht = sub.add_parser("heat", help="heat limits: normal (easy on the batteries), or sprint for a set time")
    ht.add_argument("mode", nargs="?", default="status", choices=["normal", "sprint", "status"])
    ht.add_argument("--for", dest="duration", default="2d", help="sprint: how long from now (default and most: 2d; renew it as needed)")
    ht.add_argument("--reason", default="", help="sprint: why, shown on the dashboard")
    ht.add_argument("--by", default="", help="who asks (default: as lb.submit works it out)")
    ht.add_argument("--json", action="store_true", help="print the state as JSON")
    rs = sub.add_parser("restore", help="restore one dirty laptop now (plays + health check)")
    rs.add_argument("node")
    args = ap.parse_args(argv)
    if not os.environ.get("LB_NO_SKILL_CHECK") and args.cmd != "serve":
        from lb import skills
        skills.notice()        # one line if this machine's cluster skills are missing or old
    if args.cmd in ("lease", "reclaim", "restore"):
        from lb import lease as L
        if args.cmd == "lease":
            return L.main_lease(args)
        if args.cmd == "restore":
            return 0 if L.restore(args.node) else 1
        while True:
            L.reclaim_once(force=args.force)
            if not args.loop:
                return 0
            time.sleep(args.loop)
    if args.cmd == "leases":
        print(json.dumps(api("GET", "/leases"), indent=1))
        return 0
    if args.cmd == "serve":
        return cmd_serve(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "wait":
        return cmd_wait(args)
    if args.cmd == "logs":
        return cmd_logs(args)
    if args.cmd == "maint":
        return cmd_maint(args)
    if args.cmd == "heat":
        if args.mode != "status":
            from lb.submit import default_owner
            api("POST", "/heat", {"mode": args.mode, "by": args.by or default_owner(), "reason": args.reason,
                                  **({"seconds": parse_duration(args.duration)} if args.mode == "sprint" else {})})
        d = api("GET", "/heat")
        print(json.dumps(d)) if args.json else heathub.print_view(d)
        return 0
    if args.cmd == "forgive":
        res = api("POST", f"/nodes/{args.node}/forgive", {})
        print(f"{res['node']}: {res['jobs_cleared']} queued job(s) may try it again")
        return 0
    if args.cmd == "kinds":
        return cmd_kinds(args)
    if args.cmd in ("reserve", "release"):
        from lb.submit import default_owner
        body = {"mode": "reserved", "hours": args.hours, "note": args.note or default_owner()} \
            if args.cmd == "reserve" else {"mode": "auto"}
        res = api("POST", f"/daily/{args.node}/mode", body)
        if args.cmd == "reserve":
            print(f"{args.node} reserved until {time.strftime('%a %H:%M', time.localtime(res['until']))}: no new jobs, "
                  f"running ones finish. End it: python3 -m lb.sched release {args.node}")
        else:
            print(f"{args.node}: back to auto")
        return 0
    if args.cmd in ("edit", "move"):
        from lb.submit import default_owner
        body = {"owner": args.owner or default_owner()}
        if args.cmd == "move":
            body["before" if args.before else "after"] = args.before or args.after
        else:
            for f, k in (("name", "name"), ("kind", "kind"), ("group", "group"), ("cpu", "cpu"), ("mem", "mem"),
                         ("est", "est_s"), ("timeout", "timeout_s")):
                if getattr(args, f) is not None:
                    body[k] = getattr(args, f)
            cmd = args.new_command[1:] if args.new_command[:1] == ["--"] else args.new_command
            if cmd:
                body["command"] = cmd
        print(json.dumps(api("PATCH", f"/jobs/{args.id}", body)))
        return 0
    if args.cmd == "cancel":
        if args.group:
            res = api("DELETE", "/jobs?" + urllib.parse.urlencode({"group": args.group}))
            print(f"cancelled {len(res)} job(s) in group {args.group}")
            return 0
        if not args.id:
            raise SystemExit("lb-sched: give a job id or --group")
        print(json.dumps(api("DELETE", f"/jobs/{args.id}")))
        return 0
    if args.cmd == "show":
        print(json.dumps(api("GET", f"/jobs/{args.id}"), indent=1))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
