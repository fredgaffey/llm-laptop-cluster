#!/bin/bash
# Runs ON deb as root. Updates the installer stick in place from
# ~fred/lb-ubuntu.iso, rewriting only the blocks that differ (rsync delta),
# then checks every byte. Much faster than a full flash after a small change.
#   ssh -t deb sudo bash patch-stick.sh
set -euo pipefail
ID=/dev/disk/by-id/usb-SanDisk_Cruzer_Blade_04008202080425051907-0:0
ISO=~fred/lb-ubuntu.iso
[ -e "$ID" ] || { echo "Stick not found on deb. Plug it into deb and retry." >&2; exit 1; }
DEV=$(readlink -f "$ID")   # the real device: rsync must not replace the by-id symlink
for p in "$DEV"?*; do umount "$p" 2>/dev/null || true; done
echo "Updating $DEV in place (only changed blocks are written)..."
rsync -I --write-devices --no-whole-file --inplace --stats "$ISO" "$DEV" \
  | grep -E "Literal data|Matched data|speedup"
sync
echo "Checking every byte against the image..."
cmp -n "$(stat -c %s "$ISO")" "$ISO" "$DEV" && echo "Done. The stick matches the new image."
