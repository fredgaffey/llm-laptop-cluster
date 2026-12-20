#!/bin/bash
# Runs ON deb as root, started by flash-usb.sh. Erases the stick only after "yes".
set -euo pipefail
DEV=$1
echo
echo "This will ERASE everything on this stick:"
lsblk -o NAME,SIZE,MODEL,LABEL,FSTYPE "$DEV"
mkdir -p /mnt/lb-check
for p in "$DEV"-part*; do
  [ -b "$p" ] || continue
  if mount -o ro "$p" /mnt/lb-check 2>/dev/null; then
    echo "--- files on $(basename "$p"):"; ls -la /mnt/lb-check | head -40
    umount /mnt/lb-check
  fi
done
rmdir /mnt/lb-check
echo
read -rp "Type yes to erase it and write the installer: " ans
[ "$ans" = yes ] || { echo "Cancelled. Nothing written."; rm -f ~fred/lb-ubuntu.iso; exit 1; }
for p in "$DEV"-part*; do umount "$p" 2>/dev/null || true; done
dd if=~fred/lb-ubuntu.iso of="$DEV" bs=4M status=progress conv=fsync
sync
rm -f ~fred/lb-ubuntu.iso
echo "Done. The stick is ready: unplug it and boot a laptop from it."
