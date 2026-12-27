#!/bin/bash
# lb-boinc-gov: BOINC runs while lb-sched gives this laptop a filler job, on the cores
# that job booked (lb-boinc-run writes them to /var/lib/lb-boinc/want.<pid>). Sharing
# the CPU with anything else is the kernel's job: boinc-client runs at CPUWeight=1
# (setup/boinc.yml), so any other process wins a contested core. This only pauses
# BOINC for what the kernel can't judge: no filler job, low free RAM, heat.
# Settings: /etc/lb/boinc.conf (MAX_PCT, HOT_C).
MAX_PCT=70; HOT_C=85; MIN_AVAIL_MB=3072
[ -r /etc/lb/boinc.conf ] && . /etc/lb/boinc.conf
DIR=/var/lib/boinc-client; PREFS=$DIR/global_prefs_override.xml
log() { [ -t 1 ] && echo "$*"; logger -t lb-boinc-gov "$*"; }
bc() { (cd "$DIR" && boinccmd "$@") >/dev/null 2>&1; }
# Ubuntu ships an empty prefs file, so add the setting when it isn't there yet (without
# this BOINC used every core). Rounded up: BOINC rounds the core count down.
set_pct() {
  if grep -q '<max_ncpus_pct>' "$PREFS"; then
    sed -i "s|<max_ncpus_pct>[^<]*</max_ncpus_pct>|<max_ncpus_pct>$1</max_ncpus_pct>|" "$PREFS"
  else
    sed -i "s|</global_preferences>|<max_ncpus_pct>$1</max_ncpus_pct>\n&|" "$PREFS"
  fi
  grep -q "<max_ncpus_pct>$1</max_ncpus_pct>" "$PREFS" && bc --read_global_prefs_override
}
mkdir -p /run/lb
cores=$(nproc); cap=$(( cores * MAX_PCT / 100 )); mode=""; pct=""; hot=0
while sleep 5; do
  job=0     # cores the filler job booked (files whose writer is still alive)
  for f in /var/lib/lb-boinc/want.*; do
    [ -e "$f" ] || continue
    if kill -0 "${f##*.}" 2>/dev/null; then job=$(( job + $(cat "$f" 2>/dev/null || echo 0) )); else rm -f "$f"; fi
  done
  avail=$(awk '/^MemAvailable/{print int($2/1024)}' /proc/meminfo)
  temp=$(( $(cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null | sort -n | tail -1) / 1000 ))
  if [ "$temp" -ge "$HOT_C" ]; then hot=1; elif [ "$temp" -le $((HOT_C - 10)) ]; then hot=0; fi
  want=$(( job < cap ? job : cap ))
  p=$(( (want * 100 + cores - 1) / cores ))
  if [ "$want" -ge 1 ] && [ "$p" != "$pct" ]; then
    if set_pct "$p"; then pct=$p; log "limit: $want of $cores cores"; fi
  fi
  why=""
  [ "$want" -lt 1 ] && why="no filler job from lb-sched"
  [ "$avail" -lt "$MIN_AVAIL_MB" ] && why="low memory ${avail}MB"
  [ "$hot" = 1 ] && why="hot ${temp}C"
  if [ -n "$why" ]; then
    [ "$mode" != never ] && { bc --set_run_mode never; mode=never; log "paused: $why"; }
  else
    [ "$mode" != auto ] && { bc --set_run_mode auto; mode=auto; log "running on $want of $cores cores"; }
  fi
  bmem=$(ps -u boinc -o rss= 2>/dev/null | awk '{s+=$1} END{printf "%.1f", s/1048576}')
  printf '{"boinc_mem_gb": %s, "boinc_mode": "%s", "at": %s}\n' "${bmem:-0}" "$mode" "$(date +%s)" > /run/lb/boinc.json.tmp
  mv /run/lb/boinc.json.tmp /run/lb/boinc.json
done
