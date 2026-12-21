#!/bin/bash
# Updates the SanDisk installer stick on THIS Mac in place from
# out/lb-ubuntu.iso: rsync rewrites only the blocks that differ, then every
# byte is checked. Asks for your Mac password (sudo) once.
#   ./patch-stick-mac.sh
set -euo pipefail
cd "$(dirname "$0")"
ISO=out/lb-ubuntu.iso
RSYNC=/opt/homebrew/bin/rsync   # macOS's own rsync cannot write to devices
[ -f "$ISO" ] || { echo "no $ISO: run ./build-iso.sh first" >&2; exit 1; }
[ -x "$RSYNC" ] || { echo "need: brew install rsync" >&2; exit 1; }

DISK=""
for d in $(diskutil list external physical | awk '/^\/dev\/disk/{print $1}'); do
  info=$(diskutil info "$d")
  if echo "$info" | grep -qi "Cruzer" && echo "$info" | grep -q "Removable Media: *Removable"; then DISK=$d; fi
done
[ -n "$DISK" ] || { echo "No SanDisk Cruzer stick found on this Mac." >&2; exit 1; }

echo "Updating this stick in place:"
diskutil info "$DISK" | grep -E "Device Node|Media Name|Disk Size"
read -rp "Type yes to continue: " ans
[ "$ans" = yes ] || { echo "Cancelled. Nothing written."; exit 1; }

diskutil unmountDisk "$DISK" >/dev/null
echo "Writing only the changed blocks..."
sudo "$RSYNC" -I --write-devices --no-whole-file --inplace --stats "$ISO" "$DISK" \
  | grep -E "Literal data|Matched data|speedup"
sync
echo "Checking every byte (about 2 minutes)..."
SIZE=$(stat -f %z "$ISO")
if sudo cmp -n "$SIZE" "$ISO" "$DISK"; then
  diskutil eject "$DISK" >/dev/null || true
  echo "Done. The stick matches the new image and is ejected: unplug it."
else
  echo "MISMATCH: the stick does not match. Tell Claude." >&2; exit 1
fi
