#!/bin/bash
# Get back on the network by itself. koala's Wi-Fi joined a new mesh point and
# never finished logging in (22 Dec 2026): up, healthy, unreachable, until someone
# pressed its power button. Checks the router every 15 s; while it doesn't answer:
#   1 min  re-join the Wi-Fi           3 min  reload the Wi-Fi driver, re-apply netplan
#   1.5 min onwards: join the rescue hotspot lb-rescue if another laptop offers it
#          (lb-peerwatch); try the home Wi-Fi again every 5 min while on it
#   10 min freeze every running lb job to disk (CRIU, as for memory), then reboot
#          (at most once an hour, never within 15 min of boot, so a house-wide
#          outage can't make the laptops reboot over and over)
# Back online after boot: tells lb-sched which jobs it holds snapshots of, and
# lb-sched resumes them here (it holds them up to 20 min for this).
set -u
log() { [ -t 1 ] && echo "lb-netwatch: $*"; logger -t lb-netwatch "$*"; }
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
# Rescue hotspot (lb-peerwatch on another laptop starts it when this one goes
# missing): join it rather than reboot, and keep trying the home Wi-Fi meanwhile.
PSK_FILE=/etc/lb/rescue.psk
W() { wpa_cli -i "$(ls /sys/class/net | grep -m1 '^wl')" "$@" 2>/dev/null; }
ssid_now() { W status | sed -n 's/^ssid=//p'; }
home_id() { W list_networks | awk -F'\t' 'NR>1 && $2!="lb-rescue"{print $1; exit}'; }
rescue_id() {
  local id; id=$(W list_networks | awk -F'\t' '$2=="lb-rescue"{print $1; exit}')
  if [ -z "$id" ] && [ -r "$PSK_FILE" ]; then
    id=$(W add_network | tail -1)
    W set_network "$id" ssid '"lb-rescue"' >/dev/null
    W set_network "$id" psk "\"$(cat "$PSK_FILE")\"" >/dev/null
    W set_network "$id" scan_ssid 1 >/dev/null
  fi
  echo "$id"
}
try_rescue() {   # join lb-rescue if some laptop is offering it
  W scan >/dev/null; sleep 4
  W scan_results | grep -q 'lb-rescue$' || return 1
  local id; id=$(rescue_id); [ -n "$id" ] || return 1
  log "joining the rescue hotspot lb-rescue"; W select_network "$id" >/dev/null; sleep 15
  [ "$(ssid_now)" = lb-rescue ]
}
try_home() {     # from the rescue hotspot back to the home Wi-Fi; stay there if it works
  local h; h=$(home_id); [ -n "$h" ] || return 1
  log "trying the home Wi-Fi again"; W select_network "$h" >/dev/null; W enable_network all >/dev/null; sleep 25
  local gw; gw=$(ip -4 route show default | awk '{print $3; exit}')
  if [ "$(ssid_now)" != lb-rescue ] && [ -n "$(ssid_now)" ] && ping -c1 -W3 "$gw" >/dev/null 2>&1; then
    log "back on the home Wi-Fi ($(ssid_now))"; W disable_network "$(rescue_id)" >/dev/null; return 0
  fi
  log "home Wi-Fi still not working: back to the rescue hotspot"; W select_network "$(rescue_id)" >/dev/null; return 1
}
unblock() {      # a soft radio block (airplane mode) cuts a headless laptop off: never keep one
  local r
  for r in /sys/class/rfkill/rfkill*; do
    [ "$(cat "$r/type" 2>/dev/null)" = wlan ] && [ "$(cat "$r/soft" 2>/dev/null)" = 1 ] || continue
    echo 0 >"$r/soft" && log "Wi-Fi was blocked (rfkill/airplane mode): unblocked"
  done
}
wifi_up() {      # radio on, interface up, the netplan Wi-Fi service (re)started, DHCP again
  local i=$1
  unblock; ip link set "$i" up 2>/dev/null
  systemctl restart "netplan-wpa-$i.service" 2>/dev/null || systemctl restart wpa_supplicant 2>/dev/null
  sleep 8; networkctl reconfigure "$i" 2>/dev/null
}
home_tried=0
reported=0
down_since=0; step=0
while sleep 15; do
  unblock
  # Wi-Fi power saving stays off (a driver reload or re-join turns it back on)
  for w in $(ls /sys/class/net | grep '^wl'); do
    iw dev "$w" get power_save 2>/dev/null | grep -q ': on' && iw dev "$w" set power_save off 2>/dev/null \
      && log "Wi-Fi power saving was back on ($w): off again"
  done
  gw=$(ip -4 route show default | awk '{print $3; exit}')
  if [ -n "$gw" ] && ping -c1 -W3 "$gw" >/dev/null 2>&1 || ping -c1 -W3 1.1.1.1 >/dev/null 2>&1; then
    if [ "$(ssid_now)" = lb-rescue ] && [ $(( $(date +%s) - home_tried )) -ge 300 ]; then
      home_tried=$(date +%s); try_home
    fi
    [ "$step" -gt 0 ] && log "network back after $(( $(date +%s) - down_since )) s (step $step)"
    if [ "$reported" = 0 ]; then
      r=$(report_snaps 2>&1) && { reported=1; case "$r" in *'"resume": []'*) ;; *) log "lb-sched: $r";; esac; }
    fi
    down_since=0; step=0; continue
  fi
  now=$(date +%s); [ "$down_since" -eq 0 ] && { down_since=$now; log "router not answering"; }
  out=$(( now - down_since ))
  ifc=$(ls /sys/class/net | grep -m1 '^wl')
  if [ "$out" -ge 90 ] && [ "$out" -lt 600 ] && try_rescue; then
    home_tried=$(date +%s); continue              # online through another laptop; retry home in 5 min
  fi
  if [ "$out" -ge 60 ] && [ "$step" -lt 1 ]; then step=1
    log "down ${out}s: re-joining the Wi-Fi ($ifc)"
    wifi_up "$ifc"
  elif [ "$out" -ge 180 ] && [ "$step" -lt 2 ]; then step=2
    drv=$(basename "$(readlink "/sys/class/net/$ifc/device/driver/module" 2>/dev/null)")
    log "down ${out}s: reloading Wi-Fi driver $drv"
    [ -n "$drv" ] && { modprobe -r "$drv"; sleep 3; modprobe "$drv"; sleep 5; }
    # the reload removes the interface: the Wi-Fi service stops with it (possum,
    # 22 Dec 2026: left with no Wi-Fi at all). Bring both back.
    ifc=$(ls /sys/class/net | grep -m1 '^wl'); [ -n "$ifc" ] && wifi_up "$ifc"
    netplan apply 2>/dev/null
  elif [ "$out" -ge 600 ] && [ "$step" -lt 3 ]; then step=3
    up=$(cut -d. -f1 /proc/uptime); last=$(stat -c %Y /var/lib/lb-netwatch.reboot 2>/dev/null || echo 0)
    home=$(W list_networks | awk -F'\t' 'NR==2{print $2}')
    unblock; ip link set "$ifc" up 2>/dev/null
    seen=$(iw dev "$ifc" scan 2>/dev/null | grep -c '^\s*SSID:')
    # Only my own working radio can say the home Wi-Fi is gone: if it sees no network
    # at all, the fault is here (possum's blocked radio "saw" an outage), so reboot.
    if [ -n "$home" ] && [ "${seen:-0}" -gt 0 ] && ! iw dev "$ifc" scan 2>/dev/null | grep -qF "SSID: $home"; then
      # The home Wi-Fi isn't on the air at all: the router is down for everyone.
      # A reboot fixes nothing; jobs keep running; wait for it.
      log "down ${out}s: home Wi-Fi '$home' not on the air - house-wide outage, not rebooting"; step=2
      down_since=$(( now - 300 ))               # look again in ~5 min
    elif [ "$up" -ge 900 ] && [ $(( now - last )) -ge 3600 ]; then
      freeze_jobs; log "down ${out}s: rebooting"; touch /var/lib/lb-netwatch.reboot; systemctl reboot
    else log "down ${out}s: would reboot, but booted or rebooted for this recently"; fi
  fi
done
