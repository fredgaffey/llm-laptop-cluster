#!/bin/bash
# Writes out/lb-ubuntu.iso to the SanDisk Cruzer stick plugged into this Mac.
#   ./flash-mac.sh
# Finds the stick by model and size, shows it, and asks "yes" before erasing.
set -euo pipefail
cd "$(dirname "$0")"
ISO=out/lb-ubuntu.iso
[ -f "$ISO" ] || { echo "no $ISO: run ./build-iso.sh first" >&2; exit 1; }

DISK=""
for d in $(diskutil list external physical | awk '/^\/dev\/disk/{print $1}'); do
  info=$(diskutil info "$d")
  if echo "$info" | grep -qi "Cruzer" && echo "$info" | grep -q "Removable Media: *Removable"; then
    DISK=$d
  fi
done
[ -n "$DISK" ] || { echo "No SanDisk Cruzer stick found. Plugged in?" >&2; diskutil list external physical; exit 1; }

echo "This will ERASE everything on:"
diskutil info "$DISK" | grep -E "Device Node|Media Name|Disk Size|Removable Media|Protocol"
diskutil list "$DISK"
read -rp "Type yes to erase it and write the installer: " ans
[ "$ans" = yes ] || { echo "Cancelled. Nothing written."; exit 1; }

diskutil unmountDisk "$DISK"
RAW=${DISK/disk/rdisk}   # raw device: much faster writes on macOS
echo "Writing (a few minutes; the stick is slow)..."
sudo dd if="$ISO" of="$RAW" bs=4m status=progress
sync
diskutil eject "$DISK" || true
echo "Done. Unplug the stick and boot the laptop from it."
