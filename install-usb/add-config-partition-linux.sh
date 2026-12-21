#!/bin/bash
# Linux (deb) version of add-config-partition.sh: puts the CIDATA partition on
# the SanDisk installer stick and copies the config files onto it.
#   sudo bash add-config-partition-linux.sh /path/to/stick-files
# Replaces any partition after the installer's own two (e.g. the 25 GB one the
# live system leaves behind) with a 512 MB FAT32 "CIDATA" partition. The
# installer partitions (1 and 2) are never touched.
set -euo pipefail
SRC=${1:?usage: $0 /path/to/stick-files}
ID=/dev/disk/by-id/usb-SanDisk_Cruzer_Blade_04008202080425051907-0:0
[ -e "$ID" ] || { echo "Stick not found ($ID)." >&2; exit 1; }
DEV=$(readlink -f "$ID")
[ -f "$SRC/user-data" ] || { echo "no $SRC/user-data" >&2; exit 1; }
for p in "$DEV"?*; do umount "$p" 2>/dev/null || true; done
cidata=$(sgdisk -p "$DEV" | awk '$NF=="CIDATA"{print $1}')
if [ -z "$cidata" ]; then
  for n in $(sgdisk -p "$DEV" | awk '$1 ~ /^[0-9]+$/ && $1 > 2 {print $1}'); do
    echo "removing old partition $n"; sgdisk -d "$n" "$DEV" >/dev/null
  done
  sgdisk -e "$DEV" >/dev/null
  sgdisk -n 3:0:+512M -t 3:0700 -c 3:CIDATA "$DEV" >/dev/null
  partprobe "$DEV"; udevadm settle
  wipefs -a "${DEV}3" >/dev/null 2>&1 || true
  mkfs.vfat -F 32 -n CIDATA "${DEV}3" >/dev/null
  cidata=3
  echo "created CIDATA as partition 3"
fi
M=$(mktemp -d); mount "${DEV}${cidata}" "$M"
rm -rf "${M:?}/lb" "$M/user-data" "$M/meta-data"
cp -r "$SRC/." "$M/"
sync; ( cd "$M" && find . -type f | sort | sed 's/^\.\//  /' ); df -h "$M" | tail -1
umount "$M"; rmdir "$M"
sgdisk -p "$DEV" | tail -4
echo "Done: CIDATA updated on $DEV."
