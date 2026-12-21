#!/bin/bash
# Get back on the network by itself. koala's Wi-Fi joined a new mesh point and
# never finished logging in (22 Dec 2026): up, healthy, unreachable, until someone
# pressed its power button. Checks the router every 15 s; while it doesn't answer:
#   1 min  re-join the Wi-Fi           3 min  reload the Wi-Fi driver, re-apply netplan
#   10 min freeze every running lb job to disk (CRIU, as for memory), then reboot
#          (at most once an hour, never within 15 min of boot, so a house-wide
#          outage can't make the laptops reboot over and over)
# Back online after boot: tells lb-sched which jobs it holds snapshots of, and
# lb-sched resumes them here (it holds them up to 20 min for this).
set -u
log() { echo "lb-netwatch: $*"; logger -t lb-netwatch "$*"; }
SNAPS=/home/fred/.cache/lb/snap
freeze_jobs() {   # ask each running job's watcher to snapshot it; wait up to 3 min
  local d n=0
  for d in "$SNAPS"/*/; do
    [ -f "$d/pid" ] && kill -0 "$(cat "$d/pid")" 2>/dev/null || continue
    touch "$d/dumpnow"; n=$((n + 1))
  done
  log "freezing $n job(s) before the reboot"
  for _ in $(seq 90); do
    busy=0
    for d in "$SNAPS"/*/; do
      [ -f "$d/dumpnow" ] && [ ! -f "$d/paused" ] && kill -0 "$(cat "$d/pid" 2>/dev/null)" 2>/dev/null && busy=1
    done
    [ "$busy" = 0 ] && break; sleep 2
  done
  for d in "$SNAPS"/*/; do [ -f "$d/dumpnow" ] && [ -f "$d/paused" ] && log "frozen: $(basename "$d")"; done
}
report_snaps() {  # after a reboot: the jobs frozen here, for lb-sched to resume
  local ids; ids=$(for d in "$SNAPS"/*/; do [ -f "$d/dumpnow" ] && [ -d "$d/img" ] && basename "$d"; done)
  python3 - "$ids" <<'PY'
import json, os, sys, urllib.request
ids = sys.argv[1].split()
name = os.uname().nodename.split(".")[0]
req = urllib.request.Request(f"http://100.79.119.47:7490/inspect/{name}/snapshots",
                             data=json.dumps({"jobs": ids}).encode(),
                             headers={"Content-Type": "application/json"}, method="POST")
print(urllib.request.urlopen(req, timeout=10).read().decode())
PY
}
reported=0
down_since=0; step=0
while sleep 15; do
  gw=$(ip -4 route show default | awk '{print $3; exit}')
  if [ -n "$gw" ] && ping -c1 -W3 "$gw" >/dev/null 2>&1 || ping -c1 -W3 1.1.1.1 >/dev/null 2>&1; then
    [ "$step" -gt 0 ] && log "network back after $(( $(date +%s) - down_since )) s (step $step)"
    if [ "$reported" = 0 ]; then
      r=$(report_snaps 2>&1) && { reported=1; case "$r" in *'"resume": []'*) ;; *) log "lb-sched: $r";; esac; }
    fi
    down_since=0; step=0; continue
  fi
  now=$(date +%s); [ "$down_since" -eq 0 ] && { down_since=$now; log "router not answering"; }
  out=$(( now - down_since ))
  ifc=$(ls /sys/class/net | grep -m1 '^wl')
  if [ "$out" -ge 60 ] && [ "$step" -lt 1 ]; then step=1
    log "down ${out}s: re-joining the Wi-Fi ($ifc)"
    wpa_cli -i "$ifc" reassociate >/dev/null 2>&1; networkctl reconfigure "$ifc" 2>/dev/null
  elif [ "$out" -ge 180 ] && [ "$step" -lt 2 ]; then step=2
    drv=$(basename "$(readlink "/sys/class/net/$ifc/device/driver/module" 2>/dev/null)")
    log "down ${out}s: reloading Wi-Fi driver $drv"
    [ -n "$drv" ] && { modprobe -r "$drv"; sleep 3; modprobe "$drv"; sleep 5; }
    systemctl restart wpa_supplicant 2>/dev/null; netplan apply 2>/dev/null
  elif [ "$out" -ge 600 ] && [ "$step" -lt 3 ]; then step=3
    up=$(cut -d. -f1 /proc/uptime); last=$(stat -c %Y /var/lib/lb-netwatch.reboot 2>/dev/null || echo 0)
    if [ "$up" -ge 900 ] && [ $(( now - last )) -ge 3600 ]; then
      freeze_jobs; log "down ${out}s: rebooting"; touch /var/lib/lb-netwatch.reboot; systemctl reboot
    else log "down ${out}s: would reboot, but booted or rebooted for this recently"; fi
  fi
done
