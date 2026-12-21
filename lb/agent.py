"""lb-agent: report this machine's load to the ledger every 15 s.

    python3 -m lb.agent [--ledger http://100.72.212.111:7480] [--name deb]

Sends CPU load, memory, disk, GPU, and AC/battery state. Reads the ledger
token from ~/.config/lb/ledger.token. Stdlib only; macOS and Linux.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
import urllib.request

from lb.power import on_ac

INTERVAL = 15
DEFAULT_LEDGER = "http://100.72.212.111:7480"


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def memory() -> tuple[int, int]:
    """(total, available) bytes."""
    if platform.system() == "Darwin":
        total = int(_run(["sysctl", "-n", "hw.memsize"]) or 0)
        vm = _run(["vm_stat"])
        page = int(re.search(r"page size of (\d+)", vm).group(1)) if "page size" in vm else 16384
        pages = {k: int(v) for k, v in re.findall(r"Pages (free|inactive|speculative|purgeable):\s+(\d+)", vm)}
        return total, page * sum(pages.values())
    info = {}
    for line in open("/proc/meminfo"):
        k, v = line.split(":", 1)
        info[k] = int(v.split()[0]) * 1024
    return info.get("MemTotal", 0), info.get("MemAvailable", 0)


def cpu_pct() -> float | None:
    """Busy CPU % over about one second, across all cores (0-100)."""
    if platform.system() == "Darwin":
        out = _run(["top", "-l", "2", "-n", "0", "-s", "1"])
        idle = re.findall(r"CPU usage:.*?([\d.]+)% idle", out)
        return round(100 - float(idle[-1]), 1) if idle else None
    def stat():
        f = [int(x) for x in open("/proc/stat").readline().split()[1:]]
        return sum(f), f[3] + f[4]  # total, idle + iowait
    t1, i1 = stat(); time.sleep(1); t2, i2 = stat()
    return round(100 * (1 - (i2 - i1) / max(1, t2 - t1)), 1)


def battery_pct() -> int | None:
    if platform.system() == "Darwin":
        m = re.search(r"(\d+)%", _run(["pmset", "-g", "batt"]))
        return int(m.group(1)) if m else None
    for p in ("/sys/class/power_supply/BAT0/capacity", "/sys/class/power_supply/BAT1/capacity"):
        if os.path.exists(p):
            return int(open(p).read().strip())
    return None


def gpus() -> list[dict]:
    if not shutil.which("nvidia-smi"):
        return []
    out = _run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits"])
    res = []
    for line in out.strip().splitlines():
        name, util, used, total, temp = [x.strip() for x in line.split(",")]
        res.append({"name": name, "util_pct": int(util), "mem_used_mb": int(used),
                    "mem_total_mb": int(total), "temp_c": int(temp)})
    return res


def snapshot(name: str) -> dict:
    total, avail = memory()
    du = shutil.disk_usage("/" if platform.system() != "Darwin" else "/System/Volumes/Data")
    load1, load5, load15 = os.getloadavg()
    return {
        "name": name, "os": platform.system(), "cpus": os.cpu_count(),
        "cpu_pct": cpu_pct(), "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "mem_total": total, "mem_avail": avail,
        "disk_total": du.total, "disk_free": du.free,
        "on_ac": on_ac(), "battery_pct": battery_pct(), "gpus": gpus(),
        "sent_at": time.time(),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="lb-agent")
    ap.add_argument("--ledger", default=os.environ.get("LB_LEDGER", DEFAULT_LEDGER))
    ap.add_argument("--name", default=os.environ.get("LB_NODE") or socket.gethostname().split(".")[0])
    ap.add_argument("--once", action="store_true", help="print one snapshot and exit")
    args = ap.parse_args(argv)
    if args.once:
        print(json.dumps(snapshot(args.name), indent=1))
        return 0
    token = open(os.path.expanduser("~/.config/lb/ledger.token")).read().strip()
    while True:
        try:
            body = json.dumps(snapshot(args.name)).encode()
            req = urllib.request.Request(args.ledger.rstrip("/") + "/nodes/report", data=body, method="POST",
                                         headers={"X-LB-Token": token, "Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:  # ledger restarting, network blip: try again next round
            print(time.strftime("%H:%M:%S"), "report failed:", e, flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    raise SystemExit(main())
