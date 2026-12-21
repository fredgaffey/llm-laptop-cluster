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
            out.append(Decision(job.id, None, ests[0] if ests else None))
            continue
        best = ests[0]
        n = by_name[best.node]
        dur = best.transfer + best.run
        if best.wait == 0.0:
            n.cpu_free -= job.cpu
            n.mem_free -= job.mem
            n.running.append((now + dur, job.cpu, job.mem))
            n.cached |= set(job.needs)
            out.append(Decision(job.id, best.node, best))
        else:
            start = now + best.wait
            n.held.append((start, start + dur, job.cpu, job.mem))
            out.append(Decision(job.id, None, best, held_for=best.node))
    return out


# ------------------------------------------------------------- speed table
def load_speeds(bench_dir: str | None = None) -> dict[str, float]:
    """Speed per laptop from the newest bench/results-*/ run, fleet median = 1.0.

    Uses the sustained all-core rate per core (the last 30 s windows, after
    any thermal throttling) blended with single-core: most agent jobs use one
    to a few cores, so per-core speed is what decides how fast one runs.
    """
    dirs = sorted(glob.glob(os.path.join(bench_dir or os.path.join(REPO, "bench"), "results-*")))
    if not dirs:
        return {}
    raw = {}
    for f in glob.glob(os.path.join(dirs[-1], "*.txt")):
        kv, windows = {}, []
        for line in open(f):
            parts = line.split()
            if not parts:
                continue
            if parts[0].startswith("all_w"):
                m = re.search(r"gbs=([\d.]+)", line)
                if m:
                    windows.append(float(m.group(1)))
            elif len(parts) >= 2:
                kv[parts[0]] = parts[1]
        try:
            one = float(kv["cpu1_gbs"])
            n = int(kv["nproc"])
        except (KeyError, ValueError):
            continue
        tail = windows[len(windows) // 2:] or windows
        per_core = (sum(tail) / len(tail) / n) if tail else one
        raw[kv.get("host", os.path.basename(f)[:-4])] = (one * per_core) ** 0.5
    if not raw:
        return {}
    vals = sorted(raw.values())
    median = vals[len(vals) // 2]
    return {k: round(v / median, 3) for k, v in raw.items()}
