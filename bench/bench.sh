#!/bin/bash
# Per-laptop benchmark for the scheduler's speed model. Prints "key value" lines.
#   bench.sh [sustain_seconds]   (default 300)
# CPU: openssl sha256 (GB/s), 1 core and all cores; all-core repeated in 30 s
# windows for the whole run so thermal throttling shows. Python: a pure-Python
# loop (most agent jobs are Python/Node). Disk: 1 GB direct write and read.
T=${1:-300}
n=$(nproc)
gbs() { awk '{print $NF}' | sed 's/k$//' | awk '{printf "%.2f", $1/1e6}'; }
temp() { cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null | sort -n | tail -1 | awk '{printf "%d", $1/1000}'; }
mhz() { awk '/MHz/{s+=$4;c++} END{printf "%d", s/c}' /proc/cpuinfo; }
echo "host $(hostname)"; echo "nproc $n"; echo "mem_gb $(free -g | awk '/Mem/{print $2}')"
echo "load_before $(cut -d' ' -f1 /proc/loadavg)"
echo "on_ac $(cat /sys/class/power_supply/A*/online 2>/dev/null | head -1)"
echo "cpu1_gbs $(openssl speed -seconds 5 -bytes 16384 sha256 2>/dev/null | tail -1 | gbs)"
echo "py1_mops $(python3 -c 'import time;t=time.perf_counter();s=0
for i in range(20_000_000): s+=i*i%7
print(round(20/(time.perf_counter()-t),2))')"
end=$((SECONDS+T)); w=0
while [ $SECONDS -lt $end ]; do
  v=$(openssl speed -multi $n -seconds 30 -bytes 16384 sha256 2>/dev/null | tail -1 | gbs)
  echo "all_w$w gbs=$v temp=$(temp) mhz=$(mhz) load=$(cut -d' ' -f1 /proc/loadavg)"; w=$((w+1))
done
mkdir -p ~/work; f=~/work/.bench.$$
echo "disk_write_mbs $(dd if=/dev/zero of=$f bs=1M count=1024 oflag=direct conv=fdatasync 2>&1 | awk '/copied/{print $(NF-1)}')"
echo "disk_read_mbs $(dd if=$f of=/dev/null bs=1M iflag=direct 2>&1 | awk '/copied/{print $(NF-1)}')"
rm -f $f; echo "disk_free_gb $(df -BG ~ | awk 'NR==2{print $4+0}')"
echo "done 1"
