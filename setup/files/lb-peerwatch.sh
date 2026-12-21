#!/bin/bash
# Rescue hotspot for a laptop that lost the home Wi-Fi (koala, 22 Dec 2026).
# Every compute laptop pings the others. When one has been unreachable for 90 s,
# the first helper in HELPERS that is itself online starts a WPA2 hotspot
# "lb-rescue" beside its own Wi-Fi connection (same radio, its current channel),
# hands out 10.77.0.x and NATs it onto its own connection. The stranded laptop's
# lb-netwatch joins it; Tailscale, Nomad and its jobs carry on through the helper.
# The hotspot stops once nobody is missing and nobody has used it for 10 min.
# Several (even all) missing while my own router answers: host anyway, they may
# all be stuck on the Wi-Fi. My own router dead: lb-netwatch's job, not mine.
#   lb-peerwatch            the watch loop (systemd)
#   lb-peerwatch start|stop by hand
set -u
CONF=/etc/lb/peerwatch.conf; . "$CONF"          # PEERS="name=ip ..." HELPERS="a b c" PSK_FILE=...
ME=$(hostname -s); IF=$(ls /sys/class/net | grep -m1 '^wl'); AP=lbap0
log() { [ -t 1 ] && echo "lb-peerwatch: $*"; logger -t lb-peerwatch "$*"; }
ap_up() { [ -d /sys/class/net/$AP ] && pgrep -f "hostapd.*lb-rescue" >/dev/null; }
start_ap() {
  ap_up && return 0
  ch=$(iw dev "$IF" info | awk '/channel/{print $2; exit}')
  [ -n "$ch" ] || { log "not on Wi-Fi myself: no hotspot"; return 1; }
  # Intel cards may not *start* a network on 5 GHz (regulatory "no-IR"), but run
  # two channels at once: host on 2.4 GHz channel 6 unless our own link is 2.4 GHz.
  [ "$ch" -gt 14 ] && ch=6
  mode=g
  mac=$(cat /sys/class/net/"$IF"/address)       # own address, marked locally administered
  mac=$(printf '%02x' $(( 0x${mac%%:*} | 0x02 )))${mac#??}
  iw dev "$IF" interface add $AP type __ap addr "$mac" 2>/dev/null
  install -m 600 /dev/null /run/lb-rescue.conf
  cat >/run/lb-rescue.conf <<C
interface=$AP
driver=nl80211
ssid=lb-rescue
country_code=AU
hw_mode=$mode
channel=$ch
ieee80211n=1
wmm_enabled=1
auth_algs=1
wpa=2
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
wpa_passphrase=$(cat "$PSK_FILE")
C
  hostapd -B -P /run/lb-rescue.pid /run/lb-rescue.conf >/run/lb-rescue.log 2>&1; sleep 5
  if iw dev $AP info 2>/dev/null | grep -q "ssid lb-rescue"; then
    networkctl reload 2>/dev/null; networkctl reconfigure $AP 2>/dev/null
    log "hotspot lb-rescue up on channel $ch (for: ${1:-by hand})"
  else
    log "hotspot failed: $(journalctl -t hostapd -n 3 --no-pager -q -o cat | tr '\n' ' ')"; stop_ap quiet; return 1
  fi
}
stop_ap() {
  [ -f /run/lb-rescue.pid ] && kill "$(cat /run/lb-rescue.pid)" 2>/dev/null
  pkill -f "hostapd.*lb-rescue" 2>/dev/null; rm -f /run/lb-rescue.pid
  iw dev $AP del 2>/dev/null
  [ "${1:-}" = quiet ] || log "hotspot stopped"
}
case "${1:-}" in start) start_ap "by hand"; exit;; stop) stop_ap; exit;; esac

declare -A gone cool; idle_since=0; ap_since=0; served=0
while sleep 15; do
  now=$(date +%s)
  gw=$(ip -4 route show dev "$IF" default 2>/dev/null | awk '{print $3; exit}')
  if ! { [ -n "$gw" ] && ping -c1 -W3 "$gw" >/dev/null 2>&1; }; then
    continue                                    # I'm the one in trouble: lb-netwatch's job
  fi
  missing=(); seen=()
  for p in $PEERS; do
    n=${p%%=*}; ip=${p#*=}; [ "$n" = "$ME" ] && continue
    if ping -c1 -W3 "$ip" >/dev/null 2>&1; then gone[$n]=0; seen+=("$n")
    else [ "${gone[$n]:-0}" -eq 0 ] && gone[$n]=$now
      # gone 90 s, and not just given up on (a laptop that left the house, like
      # deb, gets one 15-min try, then none for 2 h)
      [ $(( now - gone[$n] )) -ge 90 ] && [ $(( now - ${cool[$n]:-0} )) -ge 7200 ] && missing+=("$n"); fi
  done
  # Lead helper: the first in HELPERS that is online (me, or one I can reach).
  lead=""; for h in $HELPERS; do
    if [ "$h" = "$ME" ] || printf '%s\n' "${seen[@]}" | grep -qx "$h"; then lead=$h; break; fi
  done
  if ap_up && [ "$served" = 0 ] && [ "$ap_since" -gt 0 ] && [ $(( now - ap_since )) -ge 900 ] \
     && [ "$(iw dev $AP station dump 2>/dev/null | grep -c ^Station)" -eq 0 ]; then
    for n in "${missing[@]}"; do cool[$n]=$now; done
    log "nobody joined in 15 min (${missing[*]}): stopping; not again for them for 2 h"
    stop_ap; ap_since=0; continue
  fi
  if [ ${#missing[@]} -gt 0 ] && [ "$lead" = "$ME" ]; then
    ap_up || { start_ap "${missing[*]}" && ap_since=$now && served=0; }; idle_since=0
    [ "$(iw dev $AP station dump 2>/dev/null | grep -c ^Station)" -gt 0 ] && served=1
  elif ap_up; then
    users=$(iw dev $AP station dump 2>/dev/null | grep -c ^Station)
    if [ "$users" -gt 0 ] || [ ${#missing[@]} -gt 0 ]; then idle_since=0
    else [ "$idle_since" -eq 0 ] && idle_since=$now
      [ $(( now - idle_since )) -ge 600 ] && { stop_ap; idle_since=0; ap_since=0; }
    fi
  fi
done
