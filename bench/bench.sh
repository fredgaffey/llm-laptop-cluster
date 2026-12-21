#!/bin/bash
# Per-laptop benchmark for the scheduler's speed model. Prints "key value" lines.
#   bench.sh [sustain_seconds]   (default 300)
# CPU: openssl sha256 (GB/s), 1 core and all cores; all-core repeated in 30 s
# windows for the whole run so thermal throttling shows. Python: a pure-Python
# loop (most agent jobs are Python/Node). Disk: 1 GB direct write and read.
# macOS too (the Mac, benchmarked by its idle watcher with T=60): Homebrew's
# OpenSSL 3 (the system LibreSSL lacks -seconds), sysctl for cores/RAM/load,
# no temperature/MHz, and no O_DIRECT for dd (written then synced instead).
# LB_BENCH_HOST overrides the host name (the Nomad node name).
T=${1:-300}
OPENSSL=openssl
if [ "$(uname -s)" = Darwin ]; then
  MAC=1; n=$(sysctl -n hw.ncpu)
  for o in /opt/homebrew/bin/openssl /opt/homebrew/opt/openssl@3/bin/openssl; do [ -x $o ] && OPENSSL=$o && break; done
else
  MAC=; n=$(nproc)
fi
gbs() { awk '{print $NF}' | sed 's/k$//' | awk '{printf "%.2f", $1/1e6}'; }
temp() { [ -n "$MAC" ] && return; cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null | sort -n | tail -1 | awk '{printf "%d", $1/1000}'; }
mhz() { [ -n "$MAC" ] && return; awk '/MHz/{s+=$4;c++} END{printf "%d", s/c}' /proc/cpuinfo; }
load1() { if [ -n "$MAC" ]; then sysctl -n vm.loadavg | awk '{print $2}'; else cut -d' ' -f1 /proc/loadavg; fi; }
echo "host ${LB_BENCH_HOST:-$(hostname)}"; echo "nproc $n"
if [ -n "$MAC" ]; then echo "mem_gb $(( $(sysctl -n hw.memsize) / 1073741824 ))"; else echo "mem_gb $(free -g | awk '/Mem/{print $2}')"; fi
echo "load_before $(load1)"
echo "sustain_s $T"
if [ -n "$MAC" ]; then echo "on_ac $(pmset -g batt | head -1 | grep -q 'AC Power' && echo 1 || echo 0)"
else echo "on_ac $(cat /sys/class/power_supply/A*/online 2>/dev/null | head -1)"; fi
echo "cpu1_gbs $($OPENSSL speed -seconds 5 -bytes 16384 sha256 2>/dev/null | tail -1 | gbs)"
echo "py1_mops $(python3 -c 'import time;t=time.perf_counter();s=0
for i in range(20_000_000): s+=i*i%7
print(round(20/(time.perf_counter()-t),2))')"
end=$((SECONDS+T)); w=0
while [ $SECONDS -lt $end ]; do
  v=$($OPENSSL speed -multi $n -seconds 30 -bytes 16384 sha256 2>/dev/null | tail -1 | gbs)
  echo "all_w$w gbs=$v temp=$(temp) mhz=$(mhz) load=$(load1)"; w=$((w+1))
done
mkdir -p ~/work; f=~/work/.bench.$$
if [ -n "$MAC" ]; then
  t0=$(date +%s); dd if=/dev/zero of=$f bs=1m count=1024 2>/dev/null; sync; t1=$(date +%s)
  echo "disk_write_mbs $(( 1024 / ( (t1 - t0) > 0 ? (t1 - t0) : 1 ) ))"
  echo "disk_read_mbs $(dd if=$f of=/dev/null bs=1m 2>&1 | awk '/transferred/{gsub(/[(]/,"",$(NF-1)); printf "%d", $(NF-1)/1e6}')"
  rm -f $f; echo "disk_free_gb $(df -g ~ | awk 'NR==2{print $4+0}')"
else
  echo "disk_write_mbs $(dd if=/dev/zero of=$f bs=1M count=1024 oflag=direct conv=fdatasync 2>&1 | awk '/copied/{print $(NF-1)}')"
  echo "disk_read_mbs $(dd if=$f of=/dev/null bs=1M iflag=direct 2>&1 | awk '/copied/{print $(NF-1)}')"
  rm -f $f; echo "disk_free_gb $(df -BG ~ | awk 'NR==2{print $4+0}')"
fi
echo "done 1"
