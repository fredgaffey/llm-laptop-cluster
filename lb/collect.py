#!/usr/bin/env python3
"""lb-collect: one reading of everything a laptop can measure, every 15 s, sent to the
measurement database on wombat (lb/metricsdb.py) in batches of 5 minutes.

Runs as an ordinary user (setup/metrics.yml), reads /proc and /sys, starts one short
command a minute (iw) and, on deb, nvidia-smi. Never records command lines, file names,
Wi-Fi names or addresses: only the numbers in FIELDS. While the hub answers nothing is
written to this laptop's disk; when it doesn't, readings wait in STATE (10-minute files,
90 days at most) and are sent in order later. Every reading has a sequence number, so one
sent twice is stored once.

    lb-collect                    run (needs LB_METRICS_URL)
    lb-collect --bench 200        take 200 readings back to back, print the cost of one
    lb-collect --print 40         print 40 readings, one JSON line each (15 s apart)

One file, standard library only: copied to /usr/local/bin/lb-collect.
"""
from __future__ import annotations

import glob
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import zlib

EVERY_S = 15
SLOW_S = 60                 # Wi-Fi, NVMe temperature, latency, battery detail, free space
SEND_S = 300
SPOOL_ROWS = 40             # rows per spool file (10 minutes)
SPOOL_MAX = 90 * 144        # files kept while the hub is away: 90 days
SMART = "/run/lb-smart/nvme.json"      # written by the root timer lb-smart (smartctl)

# name: (unit, what it is). Order = column order. Everything is per laptop.
FIELDS = {
    "cpu_pct": ("%", "CPU busy, all threads"), "cpu_user_pct": ("%", "in programs (niced ones included)"),
    "cpu_sys_pct": ("%", "in the kernel"), "cpu_iowait_pct": ("%", "idle, waiting for disk"),
    "cpu_p_pct": ("%", "busy, performance cores"), "cpu_e_pct": ("%", "busy, efficiency cores"),
    "mhz_busy": ("MHz", "clock, weighted by how busy each thread is"), "mhz_max": ("MHz", "fastest thread now"),
    "cap_mhz": ("MHz", "speed limit in force on the fastest cores"),
    "load1": ("", "1-minute load average"), "procs_running": ("", "runnable threads now"),
    "temp_c": ("C", "hottest zone (as in load_samples)"), "temp_pkg_c": ("C", "CPU package"),
    "temp_core_max_c": ("C", "hottest core"), "temp_nvme_c": ("C", "SSD"), "temp_gpu_c": ("C", "graphics"),
    "temp_board_c": ("C", "hottest board sensor (SEN*)"), "fan_rpm": ("rpm", "fastest fan"),
    "throttle_pkg_ms": ("ms", "time the CPU was held back by heat or power, since the last reading"),
    "throttle_pkg_n": ("", "throttle events since the last reading"),
    "pkg_j": ("J", "CPU package energy since the last reading"), "core_j": ("J", "cores"),
    "uncore_j": ("J", "integrated graphics"), "dram_j": ("J", "memory"), "psys_j": ("J", "whole platform"),
    "gpu_w": ("W", "graphics power"), "gpu_pct": ("%", "graphics busy"), "gpu_mem_mb": ("MB", "graphics memory used"),
    "bat_w": ("W", "battery power: + charging, - discharging"), "bat_v": ("V", "battery voltage"),
    "bat_pct": ("%", "battery charge"), "bat_full": ("Wh or Ah", "battery full charge"),
    "bat_design": ("Wh or Ah", "battery capacity when new"), "bat_cycles": ("", "battery cycles (0 = not counted)"),
    "on_ac": ("0/1", "charger connected"),
    "mem_used_mb": ("MB", "memory in use (total - available)"), "mem_cached_mb": ("MB", "page cache"),
    "swap_used_mb": ("MB", "swap in use"), "swap_in_mb": ("MB", "read back from swap"), "swap_out_mb": ("MB", "written to swap"),
    "psi_cpu_pct": ("%", "time something waited for CPU"), "psi_io_pct": ("%", "... for disk"),
    "psi_mem_pct": ("%", "... for memory"),
    "disk_read_mb": ("MB", "read since the last reading"), "disk_write_mb": ("MB", "written since the last reading"),
    "disk_read_n": ("", "reads"), "disk_write_n": ("", "writes"), "disk_read_ms": ("ms", "average time per read"),
    "disk_write_ms": ("ms", "average time per write"), "disk_busy_pct": ("%", "time the disk was busy"),
    "disk_free_gb": ("GB", "free on /"),
    "net_rx_mb": ("MB", "received on the home network"), "net_tx_mb": ("MB", "sent"),
    "ts_rx_mb": ("MB", "received over Tailscale"), "ts_tx_mb": ("MB", "sent over Tailscale"),
    "net_err_n": ("", "network errors and drops"),
    "wifi_dbm": ("dBm", "Wi-Fi signal"), "wifi_tx_mbit": ("Mbit/s", "Wi-Fi link speed, sending"),
    "wifi_rx_mbit": ("Mbit/s", "... receiving"), "wifi_retry_n": ("", "Wi-Fi retries"), "wifi_fail_n": ("", "Wi-Fi sends given up"),
    "lat_hub_ms": ("ms", "time to connect to wombat"), "lat_router_ms": ("ms", "... the router"),
    "lat_nas_ms": ("ms", "... the NAS"),
    "ssd_written_gb": ("GB", "SSD: written in its life"), "ssd_read_gb": ("GB", "SSD: read in its life"),
    "ssd_used_pct": ("%", "SSD: rated life used"), "ssd_spare_pct": ("%", "SSD: spare blocks left"),
    "ssd_media_err_n": ("", "SSD: media errors in its life"), "ssd_unsafe_n": ("", "SSD: power losses in its life"),
    "ssd_hours": ("h", "SSD: hours powered on"),
    "self_cpu_ms": ("ms", "CPU time this collector used since the last reading"),
}


def rd(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None


def num(path: str) -> int | None:
    try:
        return int(rd(path) or "")
    except ValueError:
        return None


def r(v, n: int = 1):
    """Rounded to what the sensor is good for: fewer digits store smaller."""
    if v is None:
        return None
    v = round(v, n)
    return int(v) if v == int(v) else v


def cpulist(text: str | None) -> set[int]:
    out: set[int] = set()
    for part in (text or "").split(","):
        a, _, b = part.partition("-")
        if a.isdigit():
            out |= set(range(int(a), int(b or a) + 1))
    return out


class Collector:
    def __init__(self, root: str = "", hub: tuple | None = None, nas: tuple | None = None, smart: str = SMART, run=None):
        self.root, self.hub, self.nas, self.smart = root, hub, nas, smart
        self.run = run or self._run
        self.old: dict = {}
        self.t = None
        self.slow_at = self.smart_at = float("-inf")
        self.find()

    @staticmethod
    def _run(*cmd: str) -> str:
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    # -------------------------------------------------------- what this laptop has
    def find(self) -> None:
        R, sy = self.root, f"{self.root}/sys"
        cpu = f"{sy}/devices/system/cpu"
        n = [int(p.rsplit("cpu", 1)[1]) for p in glob.glob(f"{cpu}/cpu[0-9]*")]
        self.freq = {i: p for i in n if os.path.exists(p := f"{cpu}/cpu{i}/cpufreq/scaling_cur_freq")}
        self.caps = glob.glob(f"{cpu}/cpufreq/policy[0-9]*/scaling_max_freq")
        self.p, self.e = (cpulist(rd(f"{sy}/devices/{k}/cpus")) for k in ("cpu_core", "cpu_atom"))
        self.throttle = [f"{cpu}/cpu{n[0]}/thermal_throttle"] if n and os.path.isdir(f"{cpu}/cpu{n[0]}/thermal_throttle") else []
        self.zones = [(rd(f"{z}/type") or "", f"{z}/temp") for z in glob.glob(f"{sy}/class/thermal/thermal_zone*")]
        self.hw: dict[str, str] = {rd(f"{h}/name") or h: h for h in glob.glob(f"{sy}/class/hwmon/hwmon*")}
        self.pkg_t, self.core_t = [], []
        for name in ("coretemp", "k10temp"):
            for f in glob.glob(f"{self.hw.get(name, '-')}/temp*_input"):
                label = rd(f[:-5] + "label") or ""
                (self.core_t if label.startswith("Core") else self.pkg_t).append(f)
        self.fans = [f for h in self.hw.values() for f in glob.glob(f"{h}/fan*_input")]
        self.rapl = {}
        for z in glob.glob(f"{sy}/class/powercap/intel-rapl:*"):
            kind = {"package-0": "pkg_j", "core": "core_j", "uncore": "uncore_j", "dram": "dram_j", "psys": "psys_j"}.get(rd(f"{z}/name") or "")
            if kind and num(f"{z}/energy_uj") is not None:
                self.rapl[kind] = (f"{z}/energy_uj", num(f"{z}/max_energy_range_uj") or 0)
        self.bat = next(iter(sorted(glob.glob(f"{sy}/class/power_supply/BAT*"))), None)
        self.ac = [p for s in glob.glob(f"{sy}/class/power_supply/*") if (rd(f"{s}/type") in ("Mains", "USB")) and os.path.exists(p := f"{s}/online")]
        self.disks = [d for d in (os.path.basename(p) for p in glob.glob(f"{sy}/block/*")) if re.fullmatch(r"nvme\d+n\d+|sd[a-z]|mmcblk\d", d)]
        self.wifi = next((os.path.basename(os.path.dirname(p)) for p in glob.glob(f"{sy}/class/net/*/wireless")), None)
        self.nvidia = next((p for p in glob.glob(f"{sy}/bus/pci/drivers/nvidia/0*/power/runtime_status")), None)
        self.stat_path = f"{R}/proc/stat"

    # -------------------------------------------------------- helpers
    def delta(self, key: str, v, wrap: int = 0):
        """Growth of a counter since the last reading; None the first time or after a reset."""
        old, self.old[key] = self.old.get(key), v
        if old is None or v is None:
            return None
        return v - old if v >= old else (v + wrap - old if wrap else None)

    @staticmethod
    def deg(paths) -> float | None:
        v = [x / 1000 for p in paths if (x := num(p)) is not None and 5000 <= x <= 125000]
        return r(max(v)) if v else None

    @staticmethod
    def connect_ms(addr: tuple | None) -> float | None:
        """Time to open a TCP connection; a refusal is an answer too. (Ping needs root here.)"""
        if not addr:
            return None
        t = time.perf_counter()
        try:
            socket.create_connection(addr, timeout=1).close()
        except ConnectionRefusedError:
            pass
        except OSError:
            return None
        return r((time.perf_counter() - t) * 1000)

    def router(self) -> tuple | None:
        for line in (rd(f"{self.root}/proc/net/route") or "").splitlines()[1:]:
            f = line.split()
            if f[1] == "00000000" and int(f[3], 16) & 2:
                return (socket.inet_ntoa(bytes.fromhex(f[2])[::-1]), 53)
        return None

    # -------------------------------------------------------- one reading
    def read(self, now: float) -> dict:
        R, o = self.root, {}
        dt = now - self.t if self.t is not None else None
        self.t = now
        d = self.delta
        # CPU
        busy: dict[int, float] = {}
        for line in (rd(self.stat_path) or "").splitlines():
            f = line.split()
            if f[0].startswith("cpu"):
                v = [int(x) for x in f[1:9]]
                tot, idle = sum(v), v[3] + v[4]
                dtot, didle = d(f[0], tot), d(f[0] + "i", idle)
                if f[0] == "cpu":
                    parts = [d("cu", v[0] + v[1]), d("cs", v[2] + v[5] + v[6]), d("cw", v[4])]
                    if dtot:
                        o["cpu_pct"] = r(100 * max(0, dtot - (didle or 0)) / dtot)
                        for k, x in zip(("cpu_user_pct", "cpu_sys_pct", "cpu_iowait_pct"), parts):
                            o[k] = r(100 * max(0, x or 0) / dtot)
                elif dtot:
                    busy[int(f[0][3:])] = max(0.0, 1 - (didle or 0) / dtot)
            elif f[0] == "procs_running":
                o["procs_running"] = int(f[1])
        for k, cpus in (("cpu_p_pct", self.p), ("cpu_e_pct", self.e)):
            v = [busy[i] for i in cpus if i in busy]
            if v:
                o[k] = r(100 * sum(v) / len(v))
        mhz = {i: x / 1000 for i, p in self.freq.items() if (x := num(p))}
        if mhz:
            o["mhz_max"] = r(max(mhz.values()), 0)
            w = sum(busy.get(i, 0) for i in mhz)
            if w > 0.05:
                o["mhz_busy"] = r(sum(m * busy.get(i, 0) for i, m in mhz.items()) / w, 0)
        cap = [x for p in self.caps if (x := num(p))]
        o["cap_mhz"] = r(max(cap) / 1000, 0) if cap else None
        o["load1"] = float((rd(f"{R}/proc/loadavg") or "0").split()[0])
        # heat
        o["temp_c"] = self.deg(p for _, p in self.zones)
        o["temp_pkg_c"], o["temp_core_max_c"] = self.deg(self.pkg_t), self.deg(self.core_t)
        o["temp_board_c"] = self.deg(p for t, p in self.zones if t.startswith("SEN"))
        if "amdgpu" in self.hw:
            h = self.hw["amdgpu"]
            o["temp_gpu_c"], x = self.deg([f"{h}/temp1_input"]), num(f"{h}/power1_input")
            o["gpu_w"] = r(x / 1e6) if x is not None else None
        fan = max((num(f) or 0 for f in self.fans), default=0)
        o["fan_rpm"] = fan or None              # the HP laptops always say 0: not a reading
        for t in self.throttle:
            o["throttle_pkg_ms"] = d("tms", num(f"{t}/package_throttle_total_time_ms"))
            o["throttle_pkg_n"] = d("tn", num(f"{t}/package_throttle_count"))
        # power
        for k, (p, wrap) in self.rapl.items():
            x = d(k, num(p), wrap)
            o[k] = r(x / 1e6) if x is not None else None
        if self.bat:
            b = self.bat
            v, i, w = num(f"{b}/voltage_now"), num(f"{b}/current_now"), num(f"{b}/power_now")
            w = w / 1e6 if w is not None else v * i / 1e12 if v and i is not None else None
            o["bat_w"] = r(-abs(w) if rd(f"{b}/status") == "Discharging" else abs(w)) if w is not None else None
            o["bat_v"], o["bat_pct"] = r(v / 1e6, 2) if v else None, num(f"{b}/capacity")
        o["on_ac"] = int(any(rd(p) == "1" for p in self.ac)) if self.ac else None
        # memory
        m = {k: int(x.split()[0]) / 1024 for k, _, x in (ln.partition(":") for ln in (rd(f"{R}/proc/meminfo") or "").splitlines()) if x.strip()}
        if "MemTotal" in m:
            o["mem_used_mb"], o["mem_cached_mb"] = r(m["MemTotal"] - m.get("MemAvailable", 0), 0), r(m.get("Cached", 0), 0)
            o["swap_used_mb"] = r(m.get("SwapTotal", 0) - m.get("SwapFree", 0), 0)
        for ln in (rd(f"{R}/proc/vmstat") or "").splitlines():
            if ln.startswith(("pswpin ", "pswpout ")):
                k, x = ln.split()
                x = d(k, int(x))
                o["swap_in_mb" if k == "pswpin" else "swap_out_mb"] = r(x * 4 / 1024) if x is not None else None
        for k in ("cpu", "io", "memory"):
            q = re.search(r"some .*total=(\d+)", rd(f"{R}/proc/pressure/{k}") or "")
            x = d("psi" + k, int(q.group(1))) if q else None
            o[f"psi_{'mem' if k == 'memory' else k}_pct"] = r(min(100, x / 1e4 / dt)) if x is not None and dt else None
        # disk
        s = [0] * 7
        for ln in (rd(f"{R}/proc/diskstats") or "").splitlines():
            f = ln.split()
            if f[2] in self.disks:
                s = [a + int(b) for a, b in zip(s, (f[3], f[5], f[6], f[7], f[9], f[10], f[12]))]
        rn, rs, rt, wn, ws, wt, bt = (d(f"dk{i}", x) for i, x in enumerate(s))
        if rn is not None and None not in (rs, rt, wn, ws, wt, bt):
            o.update(disk_read_n=rn, disk_write_n=wn, disk_read_mb=r(rs / 2048, 2), disk_write_mb=r(ws / 2048, 2),
                     disk_read_ms=r(rt / rn, 2) if rn else None, disk_write_ms=r(wt / wn, 2) if wn else None,
                     disk_busy_pct=r(min(100, bt / 10 / dt)) if dt else None)
        # network: the real card(s), and Tailscale on its own (it is inside the first)
        rx = tx = er = trx = ttx = 0
        for ln in (rd(f"{R}/proc/net/dev") or "").splitlines()[2:]:
            name, _, f = ln.partition(":")
            f, name = f.split(), name.strip()
            if name.startswith("tailscale"):
                trx, ttx = trx + int(f[0]), ttx + int(f[8])
            elif name.startswith(("wl", "en", "eth")):
                rx, tx, er = rx + int(f[0]), tx + int(f[8]), er + sum(int(f[i]) for i in (2, 3, 10, 11))
        for k, v in (("net_rx_mb", rx), ("net_tx_mb", tx), ("ts_rx_mb", trx), ("ts_tx_mb", ttx)):
            x = d(k, v)
            o[k] = r(x / 1e6, 2) if x is not None else None
        o["net_err_n"] = d("ner", er)
        if now - self.slow_at >= SLOW_S - 1:
            self.slow_at = now
            self.read_slow(now, o)
        t = os.times()
        x = d("self", t.user + t.system + t.children_user + t.children_system)
        o["self_cpu_ms"] = r(x * 1000, 0) if x is not None else None
        return {k: v for k, v in o.items() if v is not None}

    def read_slow(self, now: float, o: dict) -> None:
        d = self.delta
        o["temp_nvme_c"] = self.deg(glob.glob(f"{self.root}/sys/class/nvme/nvme*/hwmon*/temp1_input")
                                    + glob.glob(f"{self.root}/sys/class/nvme/nvme*/device/hwmon/hwmon*/temp1_input"))
        try:
            v = os.statvfs(self.root or "/")
            o["disk_free_gb"] = r(v.f_bavail * v.f_frsize / 1e9)
        except OSError:
            pass
        if self.bat:
            b, k = self.bat, "energy" if os.path.exists(f"{self.bat}/energy_full") else "charge"
            for name, x in (("bat_full", num(f"{b}/{k}_full")), ("bat_design", num(f"{b}/{k}_full_design"))):
                o[name] = r(x / 1e6, 3) if x else None
            o["bat_cycles"] = num(f"{b}/cycle_count")
        if self.wifi:
            t = self.run("iw", "dev", self.wifi, "station", "dump")
            g = lambda pat: float(q.group(1)) if (q := re.search(pat, t)) else None
            o["wifi_dbm"], o["wifi_tx_mbit"] = r(g(r"signal:\s+(-?\d+)"), 0), r(g(r"tx bitrate:\s+([\d.]+)"))
            o["wifi_rx_mbit"] = r(g(r"rx bitrate:\s+([\d.]+)"))
            o["wifi_retry_n"], o["wifi_fail_n"] = d("wr", r(g(r"tx retries:\s+(\d+)"), 0)), d("wf", r(g(r"tx failed:\s+(\d+)"), 0))
        o["lat_hub_ms"], o["lat_router_ms"] = self.connect_ms(self.hub), self.connect_ms(self.router())
        o["lat_nas_ms"] = self.connect_ms(self.nas)
        if self.nvidia and rd(self.nvidia) == "active":     # never wake a sleeping graphics card
            f = self.run("nvidia-smi", "--query-gpu=temperature.gpu,power.draw,utilization.gpu,memory.used", "--format=csv,noheader,nounits").split(",")
            for k, x in zip(("temp_gpu_c", "gpu_w", "gpu_pct", "gpu_mem_mb"), f):
                try:
                    o[k] = r(float(x))
                except ValueError:
                    pass
        try:                                    # SSD health: new only when the root timer wrote it
            at = os.stat(self.smart).st_mtime
            if at != self.smart_at:
                self.smart_at = at
                o.update(parse_smart(rd(self.smart) or ""))
        except (OSError, ValueError):
            pass


def parse_smart(text: str) -> dict:
    """smartctl -j -A output, one JSON document per drive: the most-written drive's."""
    best, dec, i = {}, json.JSONDecoder(), 0
    while i < len(text):
        if text[i] != "{":
            i += 1
            continue
        doc, i = dec.raw_decode(text, i)
        h = doc.get("nvme_smart_health_information_log") or {}
        g = lambda k: h.get(k) if isinstance(h.get(k), int) else None
        if g("data_units_written") is None:
            continue
        s = {"ssd_written_gb": r(g("data_units_written") * 512000 / 1e9), "ssd_read_gb": r((g("data_units_read") or 0) * 512000 / 1e9),
             "ssd_used_pct": g("percentage_used"), "ssd_spare_pct": g("available_spare"), "ssd_media_err_n": g("media_errors"),
             "ssd_unsafe_n": g("unsafe_shutdowns"), "ssd_hours": g("power_on_hours")}
        if s["ssd_written_gb"] >= best.get("ssd_written_gb", -1):
            best = {k: v for k, v in s.items() if v is not None}
    return best


# ------------------------------------------------------------------ sending
def pack(node: str, boot: float, rows: list, tests: list = ()) -> bytes:
    """Column names once, then rows: small, and the hub checks every name and number."""
    cols = [c for c in FIELDS if any(c in x[2] for x in rows)]
    return zlib.compress(json.dumps({"v": 1, "node": node, "boot": boot, "now": time.time(), "cols": cols, "tests": list(tests),
                                     "rows": [[s, t, *(v.get(c) for c in cols)] for s, t, v in rows]},
                                    separators=(",", ":")).encode(), 9)


def post(url: str, data: bytes) -> dict:
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/octet-stream"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as f:
        return json.loads(f.read())


class Sender:
    """Rows wait in memory; they reach the disk only when the hub is away or we stop."""

    def __init__(self, url: str, node: str, state: str, boot: float, send=post):
        self.url, self.node, self.state, self.boot, self.send = f"{url}/ingest/{node}", node, state, boot, send
        self.rows: list = []
        self.tests: list = []           # speed test results, sent with the next readings
        self.asked: dict | None = None  # a speed test the hub wants
        self.seq = max([0] + [int(os.path.basename(f).split(".")[0]) for f in self.files()])
        self.next = time.monotonic() + SEND_S

    def files(self) -> list[str]:
        return sorted(glob.glob(f"{self.state}/[0-9]*.z"))

    def add(self, ts: float, values: dict) -> None:
        # Rises for ever, also over a restart or a clock set back: what the hub tells repeats by.
        self.seq = max(self.seq + 1, int(ts * 10))
        self.rows.append([self.seq, round(ts), values])

    def spool(self) -> None:
        while self.rows:
            part, self.rows = self.rows[:SPOOL_ROWS], self.rows[SPOOL_ROWS:]
            path = f"{self.state}/{part[-1][0]:015d}.z"
            with open(path + ".tmp", "wb") as f:
                f.write(pack(self.node, self.boot, part, self.tests))
                self.tests = []
                f.flush()
                os.fsync(f.fileno())
            os.replace(path + ".tmp", path)
        for f in self.files()[:-SPOOL_MAX]:
            os.unlink(f)

    def flush(self) -> bool:
        """Oldest first, so the hub can drop anything it already has by number."""
        try:
            for f in self.files():
                with open(f, "rb") as h:
                    self.send(self.url, h.read())
                os.unlink(f)
            while self.rows:
                part = self.rows[:240]
                res = self.send(self.url, pack(self.node, self.boot, part, self.tests))
                del self.rows[:len(part)]
                self.tests, self.asked = [], (res or {}).get("test")
            return True
        except Exception:
            if len(self.rows) >= SPOOL_ROWS:
                self.spool()
            return False

    def tick(self) -> None:
        now = time.monotonic()
        if now >= self.next:
            self.next = now + SEND_S
            self.flush()


# ------------------------------------------------------------------ speed tests
# The hub asks (lb/metricsapi.py: seldom, one at a time, both ends quiet); this end still says no
# unless it is on the home network and idle. Each is a few MB and stops after TEST_S.
TEST_PORT, TEST_S = 7494, 8.0
NET_BYTES, DISK_BYTES = 4 << 20, 32 << 20
INTERNET = "https://speed.cloudflare.com/__down?bytes=%d" % NET_BYTES


def peers() -> dict[str, str]:
    return dict(x.split("=", 1) for x in os.environ.get("LB_PEERS", "").split(",") if "=" in x)


def test_allowed(c: Collector, last: dict) -> bool:
    """Only behind the home router named at install (never a phone's hotspot or any other
    network), on the charger, and idle."""
    home, gw = os.environ.get("LB_HOME_ROUTER"), c.router()
    return bool(home and gw and gw[0] == home and last.get("on_ac") != 0 and last.get("cpu_pct", 100) < 15
                and last.get("net_rx_mb", 9) + last.get("net_tx_mb", 9) < 3)


def drain(read, limit: int) -> float:
    """MB/s of a download, over at most TEST_S seconds."""
    t0, n = time.perf_counter(), 0
    while n < limit and time.perf_counter() - t0 < TEST_S:
        b = read(65536)
        if not b:
            break
        n += len(b)
    return n


def run_test(t: dict, state: str) -> list:
    kind, now = t.get("kind"), round(time.time())
    out = []
    t0 = time.perf_counter()
    if kind == "net" and t.get("peer") in peers():
        with socket.create_connection((peers()[t["peer"]], TEST_PORT), timeout=TEST_S) as s:
            first = s.recv(1)                       # the clock starts with the first byte
            t0 = time.perf_counter()
            n = drain(s.recv, NET_BYTES) if first else 0
        out = [[now, "net", t["peer"], n / 1e6 / (time.perf_counter() - t0), n]]
    elif kind == "internet":
        with urllib.request.urlopen(urllib.request.Request(INTERNET, headers={"User-Agent": "speedtest"}), timeout=TEST_S) as f:
            t0 = time.perf_counter()
            n = drain(f.read, NET_BYTES)
        out = [[now, "internet", "", n / 1e6 / (time.perf_counter() - t0), n]]
    elif kind == "disk":
        path, block = f"{state}/speed.tmp", os.urandom(1 << 20)
        try:
            with open(path, "wb") as f:
                for _ in range(DISK_BYTES >> 20):
                    f.write(block)
                f.flush()
                os.fsync(f.fileno())
                w = time.perf_counter() - t0
                os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            t0 = time.perf_counter()
            with open(path, "rb", buffering=0) as f:
                n = drain(f.read, DISK_BYTES)
            out = [[now, "disk_write", "", DISK_BYTES / 1e6 / w, DISK_BYTES], [now, "disk_read", "", n / 1e6 / (time.perf_counter() - t0), n]]
        finally:
            if os.path.exists(path):
                os.unlink(path)
    return [[a, b, c, round(v, 2), n] for a, b, c, v, n in out if n >= 1 << 20]


def answer_tests(ip: str) -> None:
    """The other end: NET_BYTES to a known laptop, one at a time, at most one a minute."""
    srv = socket.create_server((ip, TEST_PORT), backlog=1)
    last = float("-inf")
    while True:
        s, addr = srv.accept()
        with s:
            if addr[0] in peers().values() and time.monotonic() - last > 60:
                last = time.monotonic()
                s.settimeout(TEST_S)
                try:
                    s.sendall(os.urandom(NET_BYTES + 1))
                except OSError:
                    pass


def boot_time() -> float:
    return round(time.time() - float((rd("/proc/uptime") or "0").split()[0]))


def main(argv: list[str]) -> int:
    host = lambda k, port: (os.environ[k], port) if os.environ.get(k) else None
    c = Collector(hub=host("LB_HUB_IP", 7490), nas=host("LB_NAS_IP", 445))
    if argv[:1] in (["--bench"], ["--print"]):
        n = int(argv[1])
        c.read(time.time())
        t0, w0 = os.times(), time.time()
        for _ in range(n):
            if argv[0] == "--print":
                time.sleep(max(0.0, EVERY_S - (time.time() % EVERY_S)))
                print(json.dumps([round(time.time()), c.read(time.time())]), flush=True)
            else:
                time.sleep(0.02)
                c.slow_at = time.time() if _ % 4 else 0
                c.read(time.time())
        t = os.times()
        cpu = sum(t[:4]) - sum(t0[:4])
        print(f"{n} readings: {1000 * cpu / n:.1f} ms CPU each = {100 * cpu / n / EVERY_S:.3f}% of one core at one per {EVERY_S} s; "
              f"{(time.time() - w0) / n * 1000:.0f} ms each", file=sys.stderr)
        return 0
    s = Sender(os.environ["LB_METRICS_URL"], os.environ.get("LB_NODE") or socket.gethostname().split(".")[0],
               os.environ.get("STATE_DIRECTORY", "/var/lib/lb-collect"), boot_time())
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if os.environ.get("LB_HOME_ROUTER") and s.node in peers():
        import threading

        def serve():
            while True:
                try:
                    answer_tests(peers()[s.node])
                except OSError:         # Tailscale not up yet
                    time.sleep(60)
        threading.Thread(target=serve, daemon=True).start()
    try:
        while True:
            time.sleep(EVERY_S - time.time() % EVERY_S)
            now = time.time()
            last = c.read(now)
            s.add(now, last)
            s.tick()
            if s.asked:
                t, s.asked = s.asked, None
                try:
                    s.tests += run_test(t, s.state) if test_allowed(c, last) else []
                except (OSError, ZeroDivisionError):
                    pass
    finally:
        s.flush() or s.spool()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
