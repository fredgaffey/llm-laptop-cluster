"""Mac pop-ups for cluster alerts (laptop down, on battery, hot, disk full).

Polls the scheduler's /alerts each minute and shows a macOS notification when
an alert starts, again every hour while it lasts, and once when it clears.
Run by launchd (lb.alerts); state in ~/.cache/lb/alerts-seen.json.

    python3 -m lb.alertwatch            # loop
    python3 -m lb.alertwatch --once     # one check (testing)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

URL = os.environ.get("LB_SCHED_URL", "http://100.79.119.47:7490") + "/alerts"
STATE = os.path.expanduser("~/.cache/lb/alerts-seen.json")
REMIND_S = 3600
UNREACHABLE_S = 10 * 60      # the scheduler itself silent this long is an alert too


def notify(title: str, text: str, sound: str = "Sosumi") -> None:
    script = f"display notification {json.dumps(text)} with title {json.dumps(title)} sound name {json.dumps(sound)}"
    subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)


def load() -> dict:
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE + ".tmp", "w") as f:
        json.dump(st, f)
    os.replace(STATE + ".tmp", STATE)


def check(st: dict, now: float) -> dict:
    open_ = st.setdefault("open", {})
    try:
        with urllib.request.urlopen(URL, timeout=10) as r:
            alerts = json.loads(r.read()).get("alerts", [])
        st["last_ok"] = now
        if st.pop("sched_down", None):
            notify("✅ Scheduler back", "wombat's scheduler is answering again.", "Glass")
    except Exception as e:
        if now - st.get("last_ok", now) > UNREACHABLE_S and not st.get("sched_down"):
            st["sched_down"] = now
            notify("⚠️ Scheduler unreachable", f"wombat's scheduler hasn't answered for 10 min ({e}). "
                   "Is wombat on? Is Tailscale on?")
        st.setdefault("last_ok", now)
        return st
    # The NAS copy of the backups (lb.nas-backup) needs the Mac docked: nag after 3 days.
    try:
        last = os.path.getmtime(os.path.expanduser("~/.cache/lb/nas-backup-day"))
    except OSError:
        last = st.setdefault("nas_since", now)
    if now - last > 3 * 86400:
        alerts.append({"node": "NAS", "kind": "backup", "level": "warning",
                       "text": f"No NAS backup of the cluster/usage databases for {int((now - last) // 86400)} days: "
                               "dock the Mac so /Volumes/GaffeyShared mounts."})
    cur = {f"{a['node']}:{a['kind']}": a for a in alerts}
    for k, a in cur.items():
        last = open_.get(k)
        if last is None or now - last > REMIND_S:
            title = ("⚠️ " if a.get("level") == "critical" else "") + f"{a['node']}: " + \
                    ("needs you" if a.get("level") == "critical" else "check soon")
            notify(title, a["text"])
            open_[k] = now
    for k in list(open_):
        if k not in cur:
            notify("✅ Fixed", f"{k.split(':')[0]} is OK again ({k.split(':')[1]}).", "Glass")
            del open_[k]
    return st


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    while True:
        save(check(load(), time.time()))
        if args.once:
            return
        time.sleep(60)


if __name__ == "__main__":
    sys.exit(main())
