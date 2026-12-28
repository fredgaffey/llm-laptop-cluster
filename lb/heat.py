#!/usr/bin/env python3
"""lb-heat: keep a compute laptop at a target CPU temperature, gently, to slow battery wear.

Runs on each compute laptop as an ordinary user (setup/heat.yml). Every 5 s it reads the
CPU temperature; when the 30-second average is over target it lowers the CPU's top speed
a step at a time, and gives it back slowly once cool. It never touches a job. The only
root part is setup/files/lb-heat-cap (sudo): "set 40..100" or "reset", nothing else.

The hub (lb/heathub.py) says which mode it is (normal, or sprint until a set time) and
this laptop's target; with the hub away the last answer is kept, and a sprint still ends
on time. systemd resets the cap whenever this stops, crashes or hangs (ExecStopPost,
WatchdogSec); a reboot clears it too. Turbo switches set elsewhere (emu, possum) are left alone.

One file, standard library only: it is copied to /usr/local/bin/lb-heat.
battery_health() here is also used by lb/idle.py on deb and the Mac.
"""
from __future__ import annotations

import glob
import json
import os
import platform
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request

HELPER = "/usr/local/sbin/lb-heat-cap"
TICK_S = 5.0
REPORT_S = 15.0
BATTERY_EVERY_S = 6 * 3600     # the hub keeps one row a day; the day's last reading wins
TAU_S = 30.0                   # smoothing: a 2-second turbo spike says nothing about the battery
STEP_GAP_S = 15.0              # least time between two steps down (let the last one show)
RAISE_AFTER_S = 60.0           # ... and before giving speed back
OVER_C, UNDER_C = 2, 4         # hysteresis: act above target+2, relax below target-4
CEILING_C = 95                 # hard limit in every mode, fixed here: straight to the floor speed
MIN_FLOOR = 40                 # the helper refuses less


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _int(path: str) -> int | None:
    try:
        return int(_read(path) or "")
    except ValueError:
        return None


# ------------------------------------------------------------------ sensors
def read_temp(root: str = "/sys") -> float | None:
    """Hottest believable thermal zone: the same reading as the hub's temp_c history."""
    best = None
    for f in glob.glob(f"{root}/class/thermal/thermal_zone*/temp"):
        v = _int(f)
        if v is not None and 5000 <= v <= 125000:
            best = max(best or 0.0, v / 1000)
    return best


def effective_pct(root: str = "/sys") -> int:
    """The CPU's top speed now as % of what it may do uncapped (the lowest core group),
    rounded down to a step the CPU has (emu knows only 1.4, 1.7 and 2.375 GHz)."""
    cpu = f"{root}/devices/system/cpu"
    no_turbo = _read(f"{cpu}/intel_pstate/no_turbo") == "1"
    out = 100
    for p in glob.glob(f"{cpu}/cpufreq/policy[0-9]*"):
        top, cur = _int(f"{p}/cpuinfo_max_freq"), _int(f"{p}/scaling_max_freq")
        if not top or not cur:
            continue
        base = _int(f"{p}/base_frequency")
        if no_turbo and base:
            top = min(top, base)
        steps = [int(x) for x in (_read(f"{p}/scaling_available_frequencies") or "").split() if x.isdigit()]
        cur = max([s for s in steps if s <= cur] or [min(steps)]) if steps else cur
        out = min(out, round(100 * cur / top))
    return max(1, min(100, out))


def battery_health(root: str = "/sys") -> dict | None:
    """Full charge against design, cycles, charge %, charge limit, the battery's own
    temperature where it has a sensor. Raw readings: the hub judges which to believe."""
    if platform.system() == "Darwin" and root == "/sys":
        try:
            return parse_ioreg(subprocess.run(["ioreg", "-rn", "AppleSmartBattery"], capture_output=True,
                                              text=True, timeout=10).stdout)
        except (OSError, subprocess.SubprocessError):
            return None
    for d in sorted(glob.glob(f"{root}/class/power_supply/BAT*")):
        unit = "energy" if os.path.exists(f"{d}/energy_full") else "charge"
        t = _int(f"{d}/temp")
        out = {"full": _int(f"{d}/{unit}_full"), "design": _int(f"{d}/{unit}_full_design"),
               "cycles": _int(f"{d}/cycle_count"), "charge_pct": _int(f"{d}/capacity"),
               "battery_temp_c": t / 10 if t else None, "limit": "unknown"}
        end = _int(f"{d}/charge_control_end_threshold")
        types = _read(f"{d}/charge_types") or ""
        status = _read(f"{d}/status")
        if end is not None:
            out["limit"] = f"on ({end}%)" if end < 100 else "off"
        elif "[" in types:
            out["limit"] = "on (long life)" if "[Long_Life]" in types else "off"
        elif status == "Not charging" and (out["charge_pct"] or 100) <= 90:
            out["limit"] = f"probably on (holding at {out['charge_pct']}%)"      # set in the BIOS
        elif status == "Full" and (out["charge_pct"] or 0) >= 98:
            out["limit"] = "off"
        return out
    return None


def parse_ioreg(text: str) -> dict | None:
    def num(key):
        m = re.search(rf'^\s*"{key}" = (\d+)\s*$', text, re.M)
        return int(m.group(1)) if m else None
    design = num("DesignCapacity")
    if not design:
        return None
    t = num("Temperature")
    cur, full = num("AppleRawCurrentCapacity"), num("AppleRawMaxCapacity")
    return {"full": full, "design": design, "cycles": num("CycleCount"),
            "charge_pct": min(100, round(100 * cur / full)) if cur and full else None,
            "battery_temp_c": round(t / 100, 1) if t else None, "limit": "unknown"}


# ------------------------------------------------------------------ control
class Settings:
    """What the hub last said, kept within limits it can't override."""

    def __init__(self):
        self.normal, self.sprint, self.floor = 75, 90, 45
        self.sprint_ends = 0.0          # this machine's monotonic clock

    def update(self, reply: dict, now: float) -> None:
        def num(key, old, lo, hi):
            try:
                return max(lo, min(hi, int(reply[key])))
            except (KeyError, TypeError, ValueError):
                return old
        self.normal = num("target", self.normal, 55, 90)
        self.sprint = num("sprint_target", self.sprint, 55, 92)
        self.floor = num("floor", self.floor, MIN_FLOOR, 100)
        self.sprint_ends = now + num("sprint_left_s", 0, 0, 14 * 86400)

    def target(self, now: float) -> int:
        return self.sprint if now < self.sprint_ends else self.normal


class Controller:
    """Temperature in, speed cap (% of top speed) out."""

    def __init__(self):
        self.cap = 100
        self.smooth: float | None = None
        self.at: float | None = None
        self.changed = float("-inf")
        self.at_ceiling = 0
        self.blind_since: float | None = None

    def _to(self, cap: int, now: float, floor: int) -> None:
        cap = max(floor, min(100, cap))
        if cap != self.cap:
            self.cap, self.changed = cap, now

    def step(self, now: float, temp: float | None, target: int, floor: int) -> int:
        if temp is None:                # no sensor: don't hold a cap on nothing (firmware still protects)
            self.blind_since = now if self.blind_since is None else self.blind_since
            if now - self.blind_since > 60:
                self._to(100, now, floor)
            return self.cap
        self.blind_since = None
        dt = 0.0 if self.at is None else max(0.0, now - self.at)
        self.smooth = temp if self.smooth is None else self.smooth + (temp - self.smooth) * min(1.0, dt / TAU_S)
        self.at = now
        self.at_ceiling = self.at_ceiling + 1 if temp >= CEILING_C else 0
        if self.at_ceiling >= 2:
            self._to(floor, now, floor)
            self.changed = now          # and stay there while it lasts
        elif self.smooth > target + OVER_C and temp > self.smooth - 1:      # hot, and not already cooling
            far = self.smooth > target + 8
            if now - self.changed >= (STEP_GAP_S if far else 2 * STEP_GAP_S):
                self._to(self.cap - (10 if far else 3), now, floor)
        elif self.smooth < target - UNDER_C and now - self.changed >= RAISE_AFTER_S:
            self._to(self.cap + (10 if self.smooth < target - 12 else 2), now, floor)
        return self.cap


# ------------------------------------------------------------------ service
def log(*a) -> None:
    print(*a, flush=True)


def helper(*args: str) -> bool:
    try:
        r = subprocess.run(["sudo", "-n", HELPER, *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        log("cap helper:", e)
        return False
    if r.returncode:
        log("cap helper failed:", r.stderr.strip()[:200])
    return r.returncode == 0


def alive() -> None:
    """systemd watchdog: hung for WatchdogSec = killed, cap reset, restarted."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if addr:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.sendto(b"WATCHDOG=1", "\0" + addr[1:] if addr[0] == "@" else addr)
        except OSError:
            pass


def post(url: str, body: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=3) as r:
        return json.loads(r.read())


class Agent:
    def __init__(self, url: str, node: str, root: str = "/sys", run=helper, send=post):
        self.url, self.node, self.root, self.run, self.send = url, node, root, run, send
        self.settings, self.ctl = Settings(), Controller()
        self.applied = 100
        self.checked = self.last_report = self.last_battery = float("-inf")

    def apply(self, cap: int) -> None:
        if self.run(*(("reset",) if cap == 100 else ("set", str(cap)))):
            log(f"cap {self.applied}% -> {cap}% at {self.ctl.smooth or 0:.0f} C")
            self.applied = cap

    def tick(self, now: float) -> None:
        temp = read_temp(self.root)
        cap = self.ctl.step(now, temp, self.settings.target(now), self.settings.floor)
        if cap != self.applied:
            self.apply(cap)
        elif now - self.checked > 60:           # someone or something undid it (resume from sleep)
            self.checked = now
            if cap < 100 and effective_pct(self.root) > cap + 1:
                self.apply(cap)
        if now - self.last_report >= REPORT_S:
            self.last_report = now
            self.report(now, temp)

    def report(self, now: float, temp: float | None) -> None:
        body = {"temp_c": temp, "smooth_c": self.ctl.smooth, "cap_pct": effective_pct(self.root),
                "at_floor": self.applied <= self.settings.floor}
        battery = battery_health(self.root) if now - self.last_battery >= BATTERY_EVERY_S else None
        if battery:
            body["battery"] = battery
        try:
            self.settings.update(self.send(f"{self.url}/heat/{self.node}", body), now)
            if battery:
                self.last_battery = now
        except Exception:                       # hub away: carry on with what it last said
            pass


def main() -> int:
    url = os.environ.get("LB_SCHED_URL")
    if not url:
        raise SystemExit("lb-heat: set LB_SCHED_URL")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    a = Agent(url, os.environ.get("LB_NODE") or socket.gethostname().split(".")[0])
    a.run("reset")
    try:
        while True:
            a.tick(time.monotonic())
            alive()
            time.sleep(TICK_S)
    finally:
        a.run("reset")


if __name__ == "__main__":
    sys.exit(main())
