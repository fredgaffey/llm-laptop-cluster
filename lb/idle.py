"""lb-idle: the idle watcher on Fred's daily laptops (the Mac and deb).

They take cluster jobs only while Fred is away. Every POLL seconds this asks
how long the keyboard and mouse have been idle and how loaded the machine is,
then:

  away >= idle_after_s (10 min), on AC, RAM/disk/GPU fine
        -> "idle": in the pool. lb-sched may place jobs here.
  Fred comes back while our jobs run
        -> "paused": SIGSTOP every process of every lb-sched job here at once
           (they use no CPU), and the laptop leaves the pool.
  light use (his CPU under heavy_cpu_pct, RAM fine)
        -> stay paused; SIGCONT when he has been away idle_after_s again.
  heavy use (his CPU >= heavy_cpu_pct for heavy_for_s, free RAM or disk under
  the margin, his GPU work starting, on battery) or paused > max_pause_s
        -> "preempting": ask lb-sched to requeue the jobs elsewhere (a
           "preempted" outcome: it doesn't use up an attempt), then end their
           processes here.

Only processes of this node's lb-sched jobs (Nomad job IDs starting "lbs-")
are ever signalled: found from Nomad's allocations here, as the descendants of
each alloc's Nomad executor (plus, on Linux, any process carrying that
NOMAD_ALLOC_ID). Fred's own processes and Nomad itself are never touched.

Idle time: macOS `ioreg -c IOHIDSystem` HIDIdleTime. Linux: GNOME Mutter's
IdleMonitor over D-Bus when a GNOME session runs, else logind's IdleHint of
the seat0 session (the login screen when nobody is logged in), and the newest
keypress on any of the user's terminals (/dev/pts atime, i.e. typing over SSH).

State goes to lb-sched (POST /daily/<node>) every report_s and on change;
`python3 -m lb.sched status` shows it. Thresholds: ~/.config/lb/idle.json
(see DEFAULTS). Testing without waiting for real idleness: write
~/.config/lb/idle-fake.json, e.g. {"idle_s": 900} or {"idle_s": 0, "cpu_pct": 95};
its keys override what is measured (idle_s, cpu_pct, mem_free_gb,
disk_free_gb, gpu, on_ac) and reports are marked fake. Delete it to go back.

Benchmark: the first time the laptop is idle with no jobs and no result yet,
it runs `bench/bench.sh 60` (60 s sustained, not 300), killed if Fred comes
back, and uploads the result to lb-sched for the speed table.

    python3 -m lb.idle              # run (launchd agent / systemd user service)
    python3 -m lb.idle --once       # measure once, print, change nothing
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import dataclasses
import glob
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

from lb.nomad import Nomad
from lb.heat import BATTERY_EVERY_S, battery_health
from lb.power import battery_pct, mem_total_gb, temp_c

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF_DIR = os.path.expanduser("~/.config/lb")
CONFIG = os.path.join(CONF_DIR, "idle.json")
FAKE = os.path.join(CONF_DIR, "idle-fake.json")
STATE_DIR = os.path.expanduser("~/.local/share/lb")
OUR_PREFIX = "lbs-"            # lb-sched's Nomad jobs; nothing else is ever signalled
GPU_PREFIX = "lbs-gpu-"        # ... of which --gpu jobs: never paused for keyboard use

DEFAULTS = {
    "idle_after_s": 600,       # keyboard/mouse idle this long = away: take jobs, resume paused ones
    "poll_s": 2,               # how often to look (a returning user pauses jobs within this)
    "report_s": 10,            # how often to tell lb-sched (and at once on any change)
    "heavy_cpu_pct": 40,       # the user's own CPU use (% of all cores) that counts as heavy...
    "heavy_for_s": 30,         # ...when sustained this long (also: how long a blocker may last)
    "min_free_mem_gb": 4,      # free RAM below this: not available; with jobs here: preempt
    "min_free_disk_gb": 4,     # same for free disk
    "max_pause_s": 1800,       # paused longer than this (user still around): preempt
    "gpu_preempt_s": 10,       # someone else's CUDA work for this long: our GPU job is requeued
    "gpu_hold_s": 900,         # ...and the GPU isn't offered again until it has been free this long
                               # (else a requeued job lands back while his job loads, and they fight)
    "gpu_busy_pct": 10,        # Linux: GPU utilisation at or above this (or any CUDA process
                               # that isn't ours) = the user's GPU work: never take jobs then
    "require_ac": True,        # battery rule: on battery = not available
    "bench_s": 60,             # benchmark length, run once while idle (0 = never)
}


def load_config(path: str = CONFIG) -> dict:
    cfg = dict(DEFAULTS)
    try:
        with open(path) as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log(f"config {path}: {e} (using defaults)")
    return cfg


# ================================================================== policy (pure)
@dataclasses.dataclass
class Obs:
    idle_s: float              # seconds since the last keyboard/mouse input
    cpu_pct: float = 0.0       # busy CPU, % of all cores (our jobs are stopped while it matters)
    mem_free_gb: float = 99.0
    disk_free_gb: float = 99.0
    gpu: str | None = None     # None, or what makes the GPU busy ("python pid 4471, 7.7 GB")
    on_ac: bool = True


@dataclasses.dataclass
class Decision:
    state: str                 # idle | active | blocked | paused | preempting
    available: bool            # lb-sched may place new jobs here
    reason: str
    action: str | None = None  # None | pause | resume | preempt


class Policy:
    """The watcher's state machine. step() is called every poll with what was
    measured and whether any of our jobs are on this laptop."""

    def __init__(self, cfg: dict | None = None):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.paused_since: float | None = None
        self.pressure_since: float | None = None

    @property
    def paused(self) -> bool:
        return self.paused_since is not None

    def blockers(self, o: Obs) -> list[str]:
        c, out = self.cfg, []
        if c["require_ac"] and not o.on_ac:
            out.append("on battery")
        if o.mem_free_gb < c["min_free_mem_gb"]:
            out.append(f"{o.mem_free_gb:.1f} GB RAM free (< {c['min_free_mem_gb']})")
        if o.disk_free_gb < c["min_free_disk_gb"]:
            out.append(f"{o.disk_free_gb:.1f} GB disk free (< {c['min_free_disk_gb']})")
        # (A busy GPU doesn't block CPU jobs: training is GPU-bound. It only keeps
        #  --gpu jobs off; see gpu_ok().)
        return out

    def gpu_ok(self, o: Obs) -> tuple[bool, str]:
        """May a --gpu job run here: no one else's CUDA work, and the machine is fit."""
        why = self.blockers(o)
        if o.gpu:
            why.append(f"GPU busy: {o.gpu}")
        return (not why, "; ".join(why) or "GPU free")

    def step(self, now: float, o: Obs, have_jobs: bool) -> Decision:
        c = self.cfg
        away = o.idle_s >= c["idle_after_s"]
        blocked = self.blockers(o)
        if not have_jobs:
            self.paused_since = self.pressure_since = None
            if blocked:
                return Decision("blocked", False, "; ".join(blocked))
            if not away:
                return Decision("active", False, f"user active (idle {o.idle_s:.0f}s < {c['idle_after_s']}s)")
            return Decision("idle", True, f"user away {o.idle_s:.0f}s")
        if blocked:
            # The machine stopped being fit (low RAM or disk, on battery): give the
            # jobs a little while, then move them elsewhere.
            if self.pressure_since is None:
                self.pressure_since = now
            if now - self.pressure_since >= c["heavy_for_s"]:
                return Decision("preempting", False, f"{'; '.join(blocked)} for {now - self.pressure_since:.0f}s",
                                "preempt")
            return Decision("blocked", False, "; ".join(blocked))
        self.pressure_since = None
        if away:
            return Decision("idle", True, f"user away {o.idle_s:.0f}s, jobs running")
        # The user is back: the jobs keep running. They sit at CPUWeight 1 against the
        # desktop session's 10000 (setup/daily.yml), so the kernel gives Fred's apps
        # the CPU first; nothing is frozen. No new jobs start until he's away again.
        return Decision("active", False, f"user active (idle {o.idle_s:.0f}s): jobs run at the lowest CPU "
                                         "priority, no new ones")

    def preempted(self) -> None:
        """Jobs were taken away: start afresh."""
        self.paused_since = self.pressure_since = None


def apply_fake(o: Obs, fake: dict) -> Obs:
    for k in ("idle_s", "cpu_pct", "mem_free_gb", "disk_free_gb", "gpu", "on_ac"):
        if k in fake:
            setattr(o, k, fake[k])
    return o


# ================================================================== measuring
def _run(cmd: list[str], timeout: float = 10, env: dict | None = None) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def parse_hid_idle(text: str) -> float | None:
    m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', text)
    return int(m.group(1)) / 1e9 if m else None


def mac_idle_s() -> float:
    v = parse_hid_idle(_run(["ioreg", "-c", "IOHIDSystem", "-d", "4", "-k", "HIDIdleTime"]))
    if v is None:
        v = parse_hid_idle(_run(["ioreg", "-c", "IOHIDSystem"]))
    return 0.0 if v is None else v     # unknown = assume someone is there


def parse_logind(text: str, mono_now_us: int) -> float | None:
    """`loginctl show-session -p IdleHint -p IdleSinceHintMonotonic` -> idle s."""
    kv = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if kv.get("IdleHint") == "no":
        return 0.0
    if kv.get("IdleHint") == "yes":
        since = int(kv.get("IdleSinceHintMonotonic") or 0)
        return max(0.0, (mono_now_us - since) / 1e6) if since else None
    return None


def linux_idle_s() -> tuple[float, str]:
    """Seconds since the last input, and where that came from."""
    uid = os.getuid()
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=f"unix:path=/run/user/{uid}/bus")
    out = _run(["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
                "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"], timeout=5, env=env)
    m = re.search(r"uint64 (\d+)", out)
    sources: list[tuple[float, str]] = []
    if m:
        sources.append((int(m.group(1)) / 1000, "mutter"))
    else:
        mono_us = int(time.clock_gettime(time.CLOCK_MONOTONIC) * 1e6)
        seat = []
        for line in _run(["loginctl", "list-sessions", "--no-legend"]).splitlines():
            parts = line.split()
            if not parts:
                continue
            info = _run(["loginctl", "show-session", parts[0], "-p", "Seat", "-p", "IdleHint",
                         "-p", "IdleSinceHintMonotonic"])
            if "Seat=seat0" in info:
                v = parse_logind(info, mono_us)
                if v is not None:
                    seat.append(v)
        if seat:
            sources.append((min(seat), "logind seat0"))
    # Typing in a terminal (SSH or local) updates its tty's atime.
    now = time.time()
    ptys = [now - os.stat(p).st_atime for p in glob.glob("/dev/pts/[0-9]*")
            if _owned(p, uid)]
    if ptys:
        sources.append((max(0.0, min(ptys)), "terminal"))
    if not sources:
        return float(_uptime()), "no seat (uptime)"
    return min(sources)


def _owned(path: str, uid: int) -> bool:
    try:
        return os.stat(path).st_uid == uid
    except OSError:
        return False


def _uptime() -> float:
    try:
        return float(open("/proc/uptime").read().split()[0])
    except OSError:
        return 0.0


def idle_s() -> tuple[float, str]:
    if platform.system() == "Darwin":
        return mac_idle_s(), "HIDIdleTime"
    return linux_idle_s()


class CpuMeter:
    """Busy CPU % of all cores since the previous call."""

    def __init__(self):
        self.prev: tuple[float, float] | None = None
        self._host = None

    def ticks(self) -> tuple[float, float]:
        """(busy, total) cumulative ticks."""
        if platform.system() == "Darwin":
            return self._mach_ticks()
        f = [int(x) for x in open("/proc/stat").readline().split()[1:]]
        idle = f[3] + (f[4] if len(f) > 4 else 0)
        return float(sum(f) - idle), float(sum(f))

    def _mach_ticks(self) -> tuple[float, float]:
        lib = ctypes.CDLL(ctypes.util.find_library("System"))
        if self._host is None:
            lib.mach_host_self.restype = ctypes.c_uint
            self._host = lib.mach_host_self()
        info = (ctypes.c_uint * 4)()          # user, system, idle, nice (HOST_CPU_LOAD_INFO)
        count = ctypes.c_uint(4)
        if lib.host_statistics(self._host, 3, ctypes.byref(info), ctypes.byref(count)) != 0:
            raise OSError("host_statistics failed")
        user, sys_, idle, nice = info
        return float(user + sys_ + nice), float(user + sys_ + idle + nice)

    def pct(self) -> float:
        try:
            cur = self.ticks()
        except (OSError, ValueError, AttributeError):
            return 0.0
        prev, self.prev = self.prev, cur
        if prev is None or cur[1] <= prev[1]:
            return 0.0
        return round(100 * (cur[0] - prev[0]) / (cur[1] - prev[1]), 1)


def mem_free_gb() -> float:
    """RAM that could be had without pressure. macOS: the kernel's own "memory
    free percentage" (kern.memorystatus_level, what memory_pressure prints) of
    hw.memsize, since vm_stat's free+inactive undercounts a busy cache. Linux:
    MemAvailable."""
    try:
        if platform.system() == "Darwin":
            level = int(_run(["sysctl", "-n", "kern.memorystatus_level"]).strip())
            return level / 100 * int(_run(["sysctl", "-n", "hw.memsize"]).strip()) / 1e9
        from lb.agent import memory
        return memory()[1] / 1e9
    except Exception:
        return 99.0


def disk_free_gb() -> float:
    root = "/System/Volumes/Data" if platform.system() == "Darwin" else os.path.expanduser("~")
    return shutil.disk_usage(root).free / 1e9


_gpu_cache: tuple[float, str | None] = (0.0, None)


_GPU_STATS = {"at": 0.0, "val": None}


def gpu_stats(max_age: float = 10.0):
    """NVIDIA GPU use for the dashboard: {util, mem_used_gb, mem_total_gb, temp_c,
    power_w, name}, or None (no NVIDIA GPU, e.g. the Mac). Cached max_age s."""
    now = time.time()
    if now - _GPU_STATS["at"] < max_age:
        return _GPU_STATS["val"]
    _GPU_STATS["at"] = now
    val = None
    if shutil.which("nvidia-smi"):
        out = _run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,name",
                    "--format=csv,noheader,nounits"], timeout=15)
        try:
            f = [x.strip() for x in out.splitlines()[0].split(",")]
            val = {"util": int(float(f[0])), "mem_used_gb": round(float(f[1]) / 1024, 1),
                   "mem_total_gb": round(float(f[2]) / 1024, 1), "temp_c": int(float(f[3])),
                   "power_w": round(float(f[4])) if f[4] not in ("[N/A]", "N/A") else None, "name": f[5]}
        except (IndexError, ValueError):
            val = None
    _GPU_STATS["val"] = val
    return val


def fmt_ago(s: float) -> str:
    return f"{int(s)}s ago" if s < 120 else f"{int(s // 60)} min ago"


def gpu_busy(cfg: dict, ours: set[int], max_age: float = 10.0) -> str | None:
    """What keeps the NVIDIA GPU busy, if anything: a CUDA process that isn't
    one of our jobs, or utilisation >= gpu_busy_pct with no job of ours on it.
    nvidia-smi is slowish: asked at most every max_age seconds."""
    global _gpu_cache
    if time.time() - _gpu_cache[0] < max_age:
        return _gpu_cache[1]
    v = _gpu_busy(cfg, ours)
    _gpu_cache = (time.time(), v)
    return v


def _gpu_busy(cfg: dict, ours: set[int]) -> str | None:
    if not shutil.which("nvidia-smi"):
        return None
    apps = _run(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
                 "--format=csv,noheader,nounits"], timeout=15)
    theirs, mine = [], 0
    for line in apps.strip().splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        if int(parts[0]) in ours:
            mine += 1
        else:
            theirs.append(f"{os.path.basename(parts[1])} pid {parts[0]}, {int(parts[2] or 0) / 1024:.1f} GB")
    if theirs:
        return "; ".join(theirs[:3])
    util = _run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"], timeout=15)
    try:
        u = max(int(x) for x in util.split())
    except ValueError:
        return None
    if u >= cfg["gpu_busy_pct"] and not mine:
        return f"utilisation {u}%"
    return None


def observe(cfg: dict, cpu: CpuMeter, ours: set[int]) -> tuple[Obs, str]:
    from lb.power import on_ac
    idle, src = idle_s()
    try:
        ac = on_ac()
    except Exception:
        ac = True
    return Obs(idle_s=round(idle, 1), cpu_pct=cpu.pct(), mem_free_gb=round(mem_free_gb(), 1),
               disk_free_gb=round(disk_free_gb(), 1), gpu=gpu_busy(cfg, ours), on_ac=ac), src


# ================================================================== our processes
def ps_table() -> list[tuple[int, int, int, str]]:
    """(pid, ppid, uid, command) of every process."""
    out = _run(["ps", "-A", "-ww", "-o", "pid=,ppid=,uid=,command="])
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) >= 3 and parts[0].isdigit():
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3] if len(parts) > 3 else ""))
    return rows


def descendants(rows: list[tuple[int, int, int, str]], roots: set[int]) -> set[int]:
    kids: dict[int, list[int]] = {}
    for pid, ppid, _, _ in rows:
        kids.setdefault(ppid, []).append(pid)
    out, todo = set(), list(roots)
    while todo:
        for k in kids.get(todo.pop(), []):
            if k not in out:
                out.add(k)
                todo.append(k)
    return out


def job_pids(alloc_ids: list[str], rows: list[tuple[int, int, int, str]] | None = None,
             uid: int | None = None, environ_scan: bool | None = None) -> set[int]:
    """Processes belonging to these Nomad allocs: descendants of each alloc's
    executor (its command line names the alloc's folder), never a Nomad process
    itself, only the user's own; plus on Linux any process whose environment
    carries NOMAD_ALLOC_ID=<one of them> (catches double-forked daemons)."""
    if not alloc_ids:
        return set()
    rows = ps_table() if rows is None else rows
    uid = os.getuid() if uid is None else uid
    nomadish = {pid for pid, _, _, cmd in rows if _is_nomad(cmd)}
    roots = {pid for pid, _, _, cmd in rows if pid in nomadish and any(a in cmd for a in alloc_ids)}
    pids = descendants(rows, roots)
    if environ_scan if environ_scan is not None else platform.system() == "Linux":
        needles = [f"NOMAD_ALLOC_ID={a}".encode() for a in alloc_ids]
        for pid, _, puid, _ in rows:
            if puid != uid or pid in pids:
                continue
            try:
                env = open(f"/proc/{pid}/environ", "rb").read()
            except OSError:
                continue
            if any(n + b"\0" in env + b"\0" for n in needles):
                pids.add(pid)
    mine = {pid for pid, _, puid, _ in rows if puid == uid}
    return (pids & mine) - nomadish - {os.getpid()}


def _is_nomad(cmd: str) -> bool:
    first = cmd.split(None, 1)[0] if cmd else ""
    return os.path.basename(first) == "nomad"


def signal_all(pids: set[int], sig: int) -> int:
    n = 0
    for p in pids:
        try:
            os.kill(p, sig)
            n += 1
        except (ProcessLookupError, PermissionError):
            pass
    return n


# ================================================================== service
def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class Watcher:
    def __init__(self, node: str, cfg: dict, nomad: Nomad, sched_url: str):
        self.node, self.cfg, self.nomad, self.sched_url = node, cfg, nomad, sched_url.rstrip("/")
        self.policy = Policy(cfg)
        self.cpu = CpuMeter()
        self.node_id: str | None = None
        self.paused_pids: set[int] = set()
        self.last_report = 0.0
        self.last_sent: tuple | None = None
        self.caffeinate: subprocess.Popen | None = None
        self.bench: subprocess.Popen | None = None
        self.bench_out = os.path.join(STATE_DIR, f"bench-{node}.txt")
        self.last_preempt_try = 0.0
        self.first = True
        self.gpu_allocs: list[str] = []
        self.gpu_pressure_since: float | None = None
        self.gpu_busy_at = 0.0         # last time someone else used the GPU (see gpu_hold_s)
        self.gpu_state = (True, "")

    # ---- Nomad
    def our_allocs(self) -> list[str]:
        if self.node_id is None:
            for n in self.nomad._req("GET", "/v1/nodes") or []:
                if n.get("Name") == self.node:
                    self.node_id = n["ID"]
            if self.node_id is None:
                return []
        allocs = self.nomad._req("GET", f"/v1/node/{self.node_id}/allocations") or []
        ours = [a for a in allocs if str(a.get("JobID", "")).startswith(OUR_PREFIX)
                and a.get("ClientStatus") in ("pending", "running")]
        self.gpu_allocs = [a["ID"] for a in ours if str(a.get("JobID", "")).startswith(GPU_PREFIX)]
        return [a["ID"] for a in ours if not str(a.get("JobID", "")).startswith(GPU_PREFIX)]

    # ---- lb-sched
    def post(self, path: str, body: dict, timeout: float = 10) -> dict:
        req = urllib.request.Request(self.sched_url + path, data=json.dumps(body).encode(), method="POST")
        req.add_header("X-Nomad-Token", self.nomad.token)
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")

    # ---- one round
    def tick(self, now: float) -> Decision:
        try:
            allocs = self.our_allocs()
        except Exception as e:
            log(f"Nomad: {e}")
            allocs = None                      # unknown: keep whatever we did last time
        pids = job_pids(allocs) if allocs else set()            # CPU jobs: paused for the user
        gpids = job_pids(self.gpu_allocs) if self.gpu_allocs else set()   # GPU jobs: never paused
        o, src = observe(self.cfg, self.cpu, pids | gpids)
        fake = read_fake()
        if fake:
            apply_fake(o, fake)
        if getattr(self, "mode", "auto") == "on":
            # Fred switched this laptop "on" (dashboard): treat him as away, so jobs aren't
            # paused for keyboard use. Heat, battery, low memory and his GPU work still count.
            o.idle_s = max(o.idle_s, self.cfg["idle_after_s"] + 1)
        have_jobs = bool(allocs) or (allocs is None and self.policy.paused)
        d = self.policy.step(now, o, have_jobs)
        if d.action == "pause" or (d.state in ("paused", "preempting") and pids - self.paused_pids):
            # (new processes of a paused job, or a job that landed just as the user came back)
            new = pids - self.paused_pids if d.action != "pause" else pids
            signal_all(new, signal.SIGSTOP)
            self.paused_pids |= pids
            if d.action == "pause":
                log(f"pause: {len(pids)} processes of {len(allocs or [])} jobs stopped ({d.reason})")
        elif self.first and pids:
            # Started (or restarted) while our jobs sat stopped (older versions froze
            # them for keyboard use): let them go on.
            signal_all(pids, signal.SIGCONT)
        elif d.action == "resume":
            signal_all(self.paused_pids | pids, signal.SIGCONT)
            log(f"resume: {len(self.paused_pids | pids)} processes continued ({d.reason})")
            self.paused_pids = set()
        if d.action == "preempt" and now - self.last_preempt_try >= self.cfg["report_s"]:
            self.last_preempt_try = now
            self.preempt(allocs or [], pids, d.reason)
        self.gpu_tick(now, o, gpids)
        if not have_jobs:
            self.paused_pids = set()
        self.first = False
        self.keep_awake(d.state == "idle" and have_jobs)
        self.maybe_bench(d, have_jobs, now)
        self.report(now, d, o, src, allocs or [], bool(fake))
        return d

    def gpu_tick(self, now: float, o: Obs, gpids: set[int]) -> None:
        """GPU jobs ignore the keyboard. They're requeued only when the GPU is wanted
        by someone else (a CUDA process that isn't ours) or the machine is unfit."""
        ok, why = self.policy.gpu_ok(o)
        if o.gpu:
            self.gpu_busy_at = now
        hold = self.cfg["gpu_hold_s"] - (now - self.gpu_busy_at)
        # Offer the GPU only after it has stayed free a while; our running job isn't affected.
        self.gpu_state = (ok and hold <= 0, why if not ok else
                          f"GPU was in use by someone else {fmt_ago(now - self.gpu_busy_at)}; offered again in "
                          f"{int(hold // 60) + 1} min" if hold > 0 else why)
        if ok or not self.gpu_allocs:
            self.gpu_pressure_since = None
            return
        if self.gpu_pressure_since is None:
            self.gpu_pressure_since = now
        limit = self.cfg["gpu_preempt_s"] if o.gpu else self.cfg["heavy_for_s"]
        if now - self.gpu_pressure_since >= limit and now - self.last_preempt_try >= self.cfg["report_s"]:
            self.last_preempt_try = now
            self.preempt(self.gpu_allocs, gpids, why, which="gpu")
            self.gpu_pressure_since = None

    def preempt(self, allocs: list[str], pids: set[int], reason: str, which: str = "cpu") -> None:
        if which == "gpu":
            self.gpu_busy_at = time.time()
        try:
            res = self.post(f"/daily/{self.node}/preempt", {"reason": reason, "which": which})
        except Exception as e:
            log(f"preempt: lb-sched unreachable ({e}); jobs stay paused, retrying")
            return
        log(f"preempt: lb-sched requeued {res.get('requeued')} ({reason})")
        # lb-sched has purged the Nomad jobs; make sure nothing of theirs lingers.
        signal_all(pids, signal.SIGTERM)
        signal_all(pids, signal.SIGCONT)
        deadline = time.time() + 10
        while time.time() < deadline and any(_alive(p) for p in pids):
            time.sleep(0.5)
        left = {p for p in pids if _alive(p)}
        if left:
            signal_all(left, signal.SIGKILL)
            log(f"preempt: killed {len(left)} leftover processes")
        if which != "gpu":
            self.paused_pids = set()
            self.policy.preempted()

    def report(self, now: float, d: Decision, o: Obs, src: str, allocs: list[str], fake: bool) -> None:
        key = (d.state, d.available, self.gpu_state[0])
        if key == self.last_sent and now - self.last_report < self.cfg["report_s"]:
            return
        body = {"state": d.state, "available": d.available, "reason": d.reason,
                "idle_s": o.idle_s, "idle_source": src, "cpu_pct": o.cpu_pct,
                "mem_free_gb": o.mem_free_gb, "disk_free_gb": o.disk_free_gb, "gpu": o.gpu,
                "on_ac": o.on_ac, "jobs": allocs, "fake": fake, "os": platform.system().lower(),
                "gpu_stats": gpu_stats(), "load1": round(o.cpu_pct / 100 * (os.cpu_count() or 1), 2),   # busy cores, measured
                # (not os.getloadavg(): on macOS it counts waiting threads, so an idle Mac read 7 of 10)
                "battery": battery_pct(), "temp_c": temp_c(),
                "mem_total_gb": mem_total_gb(),
                "gpu_ok": self.gpu_state[0], "gpu_why": self.gpu_state[1], "gpu_jobs": self.gpu_allocs,
                "paused_s": round(now - self.policy.paused_since) if self.policy.paused else None}
        health = battery_health() if now - getattr(self, "battery_sent", 0) >= BATTERY_EVERY_S else None
        if health:
            body["battery_health"] = health
        try:
            res = self.post(f"/daily/{self.node}", body)
            if health:
                self.battery_sent = now
            mode = res.get("mode", "auto") if isinstance(res, dict) else "auto"
            if mode != getattr(self, "mode", "auto"):
                log(f"mode from lb-sched: {mode}")
                self.last_sent = None           # report the new state straight away
            self.mode = mode
            self.last_report, self.last_sent = now, key
        except Exception as e:
            if now - self.last_report > 60:
                log(f"report to lb-sched failed: {e}")
                self.last_report = now
        if key != getattr(self, "_logged", None):
            self._logged = key
            log(f"{d.state}{' (fake)' if fake else ''}: {d.reason}")

    def keep_awake(self, on: bool) -> None:
        """macOS: no idle sleep while jobs run here (caffeinate -i)."""
        if platform.system() != "Darwin":
            return
        running = self.caffeinate is not None and self.caffeinate.poll() is None
        if on and not running:
            self.caffeinate = subprocess.Popen(["caffeinate", "-i"])
        elif not on and running:
            self.caffeinate.terminate()
            self.caffeinate = None

    def maybe_bench(self, d: Decision, have_jobs: bool, now: float) -> None:
        """Run bench.sh once while idle; stop it if the user comes back."""
        if self.bench is not None:
            if self.bench.poll() is None:
                if d.state != "idle" or have_jobs:
                    self.bench.kill()
                    self.bench.wait()
                    self.bench = None
                    log("bench: user back or a job arrived, stopped (will retry next idle)")
                return
            ok = self.bench.returncode == 0
            self.bench = None
            text = open(self.bench_out + ".part").read() if os.path.exists(self.bench_out + ".part") else ""
            if ok and "done 1" in text:
                os.replace(self.bench_out + ".part", self.bench_out)
                try:
                    res = self.post(f"/bench/{self.node}", {"text": text}, timeout=20)
                    log(f"bench: done, uploaded, speed {res.get('speed')}")
                except Exception as e:
                    log(f"bench: done, upload failed ({e}); kept in {self.bench_out}")
            return
        if (self.cfg["bench_s"] <= 0 or d.state != "idle" or have_jobs or read_fake()
                or os.path.exists(self.bench_out)):
            return
        os.makedirs(STATE_DIR, exist_ok=True)
        env = dict(os.environ, LB_BENCH_HOST=self.node)
        out = open(self.bench_out + ".part", "w")
        self.bench = subprocess.Popen(["nice", "-n", "5", "bash", os.path.join(REPO, "bench", "bench.sh"),
                                       str(int(self.cfg["bench_s"]))], stdout=out,
                                      stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        log(f"bench: started ({self.cfg['bench_s']} s sustained) while idle")

    def run(self) -> None:
        log(f"lb-idle on {self.node}: idle after {self.cfg['idle_after_s']}s, "
            f"lb-sched {self.sched_url}, Nomad {self.nomad.addr}")
        while True:
            t = time.time()
            try:
                self.tick(t)
            except Exception as e:      # keep watching through blips
                log(f"error: {e!r}")
            time.sleep(max(0.2, self.cfg["poll_s"] - (time.time() - t)))

    def shutdown(self, *_):
        # Never leave jobs frozen behind us: they'd hold resources forever.
        if self.paused_pids:
            signal_all(self.paused_pids, signal.SIGCONT)
            log(f"exit: continued {len(self.paused_pids)} paused processes")
        if self.bench is not None and self.bench.poll() is None:
            self.bench.kill()
        self.keep_awake(False)
        # Tell the hub this was on purpose (systemctl stop, or shutting down), so it shows
        # "stopped" instead of "watcher silent" and nobody restarts it by mistake.
        try:
            self.post(f"/daily/{self.node}", {"state": "stopped", "available": False,
                                               "reason": "lb-idle stopped on purpose (systemctl --user stop "
                                                         "lb-idle); start it to rejoin"}, timeout=5)
        except Exception:
            pass
        sys.exit(0)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_fake() -> dict | None:
    try:
        with open(FAKE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def default_node() -> str:
    return os.environ.get("LB_NODE") or socket.gethostname().split(".")[0].lower()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-idle", description="idle watcher for a daily laptop")
    ap.add_argument("--node", default=default_node(), help="this laptop's Nomad node name")
    ap.add_argument("--once", action="store_true", help="measure once and print; change nothing")
    args = ap.parse_args(argv)
    cfg = load_config()
    if args.once:
        cpu = CpuMeter()
        cpu.pct()
        time.sleep(1)
        o, src = observe(cfg, cpu, set())
        fake = read_fake()
        if fake:
            apply_fake(o, fake)
        d = Policy(cfg).step(time.time(), o, False)
        print(json.dumps({"node": args.node, "idle_source": src, "fake": fake,
                          **dataclasses.asdict(o), **dataclasses.asdict(d)}, indent=1))
        return 0
    from lb.sched import sched_url
    w = Watcher(args.node, cfg, Nomad(), sched_url())
    signal.signal(signal.SIGTERM, w.shutdown)
    signal.signal(signal.SIGINT, w.shutdown)
    w.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
