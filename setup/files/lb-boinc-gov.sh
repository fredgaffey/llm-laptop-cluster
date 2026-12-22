#!/bin/bash
# lb-boinc-gov: BOINC is filler. Every 10 s it gets only what lb jobs leave over:
#   cores   - not used by ordinary (non-nice) processes, capped at MAX_PCT of the laptop
#   new job - a new Nomad task starts: BOINC pauses HOLD_S so the job can grow
#   memory  - pause when MemAvailable < MIN_AVAIL_MB (paused tasks leave memory:
#             leave_apps_in_memory=0)
#   heat    - pause at HOT_C, resume HOT_C-10
# Writes /run/lb/boinc.json (nice cores, BOINC memory) for lb-screen's report, so the
# scheduler counts BOINC's share as free. Settings: /etc/lb/boinc.conf.
MAX_PCT=70; HOT_C=85; MIN_AVAIL_MB=3072; HOLD_S=120
[ -r /etc/lb/boinc.conf ] && . /etc/lb/boinc.conf
DIR=/var/lib/boinc-client; PREFS=$DIR/global_prefs_override.xml
log() { [ -t 1 ] && echo "$*"; logger -t lb-boinc-gov "$*"; }
bc() { (cd "$DIR" && boinccmd "$@") >/dev/null 2>&1; }
cores=$(nproc); mode=""; pct=""; hold_until=0; hot=0
read_stat() { awk '/^cpu /{print $2+$4+$7+$8+$9, $3, $2+$3+$4+$5+$6+$7+$8+$9}' /proc/stat; }
read -r b0 n0 t0 < <(read_stat); tasks0=$(pgrep -fc "nomad.* executor" || true)
mkdir -p /run/lb
while sleep 10; do
  read -r b1 n1 t1 < <(read_stat); dt=$((t1 - t0)); [ "$dt" -gt 0 ] || dt=1
  busy=$(awk -v b=$((b1-b0)) -v d=$dt -v c=$cores 'BEGIN{printf "%.2f", b/d*c}')
  nice=$(awk -v n=$((n1-n0)) -v d=$dt -v c=$cores 'BEGIN{printf "%.2f", n/d*c}')
  b0=$b1; n0=$n1; t0=$t1
  avail=$(awk '/^MemAvailable/{print int($2/1024)}' /proc/meminfo)
  bmem=$(ps -u boinc -o rss= 2>/dev/null | awk '{s+=$1} END{printf "%.1f", s/1048576}')
  temp=$(cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null | sort -n | tail -1); temp=$(( ${temp:-0} / 1000 ))
  tasks=$(pgrep -fc "nomad.* executor" || true)
  now=$(date +%s)
  [ "$tasks" -gt "$tasks0" ] && { hold_until=$((now + HOLD_S)); log "new lb job: BOINC paused ${HOLD_S}s"; }
  tasks0=$tasks
  if [ "$temp" -ge "$HOT_C" ]; then hot=1; elif [ "$temp" -le $((HOT_C - 10)) ]; then hot=0; fi
  free=$(awk -v c=$cores -v b=$busy 'BEGIN{f=int(c-b-0.5); print (f<0?0:f)}')
  cap=$(( cores * MAX_PCT / 100 )); want=$(( free < cap ? free : cap ))
  why=""
  [ "$hot" = 1 ] && why="hot ${temp}C"
  [ "$now" -lt "$hold_until" ] && why="new lb job"
  [ "$avail" -lt "$MIN_AVAIL_MB" ] && why="low memory ${avail}MB"
  [ "$want" -lt 1 ] && [ -z "$why" ] && why="no free cores"
  if [ -n "$why" ]; then
    [ "$mode" != never ] && { bc --set_run_mode never; mode=never; log "paused: $why"; }
  else
    p=$(( want * 100 / cores ))
    # shrink at once (an lb job needs the cores); grow only after 60 s of room, so
    # system noise doesn't make BOINC restart tasks every tick
    if [ -n "$pct" ] && [ "$p" -gt "$pct" ]; then
      [ "${up_since:-0}" = 0 ] && up_since=$now
      [ $((now - up_since)) -lt 60 ] && p=$pct
    else up_since=0; fi
    if [ "$p" != "$pct" ]; then
      sed -i "s|<max_ncpus_pct>[^<]*</max_ncpus_pct>|<max_ncpus_pct>$p</max_ncpus_pct>|" "$PREFS"
      bc --read_global_prefs_override; pct=$p
    fi
    [ "$mode" != auto ] && { bc --set_run_mode auto; mode=auto; log "running on $want of $cores cores"; }
  fi
  printf '{"nice_cores": %s, "boinc_mem_gb": %s, "boinc_mode": "%s", "at": %s}\n' "$nice" "${bmem:-0}" "$mode" "$now" > /run/lb/boinc.json.tmp
  mv /run/lb/boinc.json.tmp /run/lb/boinc.json
done
