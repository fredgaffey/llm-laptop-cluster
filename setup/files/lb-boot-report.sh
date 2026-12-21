#!/bin/bash
# Runs once at boot: tells lb-sched this laptop started, and why the last run
# ended if the kernel left a panic message (pstore). Read it at
# http://100.79.119.47:7490/cluster -> machines[].last_boot
P=/var/lib/systemd/pstore
sleep 20   # let systemd-pstore move the crash record out of firmware first
panic=""
latest=$(find "$P" -type f -newer /var/lib/lb-boot-report.last 2>/dev/null | sort | tail -1)
[ -z "$latest" ] && [ ! -e /var/lib/lb-boot-report.last ] && latest=$(find "$P" -type f 2>/dev/null | sort | tail -1)
[ -n "$latest" ] && panic=$(grep -aE "Kernel panic|BUG:|Oops|watchdog|RIP:|Call Trace" "$latest" | head -30)
prev=$(journalctl --list-boots -q --no-pager 2>/dev/null | tail -2 | head -1 | awk '{print $1}')
clean=$(journalctl -b "$prev" -q --no-pager -n 400 2>/dev/null | grep -cE "Reached target (Reboot|Power-Off|System Power Off|System Reboot)|systemd-shutdown")
python3 - "$panic" "$clean" <<'PY'
import json, os, sys, time, urllib.request
panic, clean = sys.argv[1], sys.argv[2]
body = {"booted": time.time(), "previous_shutdown": "clean" if clean != "0" else "crash or power loss",
        "panic": panic or None}
name = os.uname().nodename.split(".")[0]
req = urllib.request.Request(f"http://100.79.119.47:7490/inspect/{name}/boot", data=json.dumps(body).encode(),
                             headers={"Content-Type": "application/json"}, method="POST")
for _ in range(20):
    try:
        urllib.request.urlopen(req, timeout=5).read(); break
    except Exception:
        time.sleep(15)
PY
touch /var/lib/lb-boot-report.last
