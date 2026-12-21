#!/bin/bash
# Adds the editable CIDATA partition to the installer stick on THIS Mac (once),
# then copies out/stick/ onto it. Run ./make-config.sh first.
#   ./add-config-partition.sh
# Afterwards the stick shows up in Finder as "CIDATA": edit user-data or the
# scripts in lb/ directly, or re-run make-config.sh and this script to refresh.
# The installer reads CIDATA's user-data in preference to the settings built
# into the image. Asks for your Mac password (sudo).
set -euo pipefail
cd "$(dirname "$0")"
SRC=out/stick
SGDISK=/opt/homebrew/bin/sgdisk   # brew install gptfdisk
[ -f "$SRC/user-data" ] || { echo "no $SRC/user-data: run ./make-config.sh first" >&2; exit 1; }
[ -x "$SGDISK" ] || { echo "need: brew install gptfdisk" >&2; exit 1; }

DISK=""
for d in $(diskutil list external physical | awk '/^\/dev\/disk/{print $1}'); do
  info=$(diskutil info "$d")
  if echo "$info" | grep -qi "Cruzer" && echo "$info" | grep -q "Removable Media: *Removable"; then DISK=$d; fi
done
[ -n "$DISK" ] || { echo "No SanDisk Cruzer stick found on this Mac." >&2; exit 1; }

diskutil list "$DISK"
cidata_part() { sudo "$SGDISK" -p "$DISK" </dev/null 2>/dev/null | awk '$NF=="CIDATA"{print $1}'; }
PART=$(cidata_part || true)
if [ -z "$PART" ]; then
  read -rp "Add a 512 MB CIDATA partition after the installer (installer untouched)? Type yes: " ans
  [ "$ans" = yes ] || { echo "Cancelled."; exit 1; }
  diskutil unmountDisk "$DISK" >/dev/null
  # The image's partition table ends where the image ends: move its backup copy
  # to the real end of the stick so the free space after the installer is usable.
  sudo "$SGDISK" -e "$DISK" </dev/null >/dev/null
  sudo "$SGDISK" -n 0:0:+512M -t 0:0700 -c 0:CIDATA "$DISK" </dev/null >/dev/null
  PART=$(cidata_part)
  diskutil unmountDisk "$DISK" >/dev/null 2>&1 || true
  sudo newfs_msdos -F 32 -v CIDATA "/dev/r${DISK#/dev/}s$PART" >/dev/null
  echo "Added CIDATA as partition $PART."
fi
diskutil mount "${DISK}s$PART" >/dev/null
VOL=$(diskutil info "${DISK}s$PART" | awk -F': *' '/Mount Point/{print $2}')
[ -d "$VOL" ] || { echo "could not mount CIDATA" >&2; exit 1; }
rm -rf "${VOL:?}/lb" "$VOL/user-data" "$VOL/meta-data"
cp -R "$SRC/." "$VOL/"
dot_clean -m "$VOL" 2>/dev/null || true   # no macOS ._ files on the stick
echo "Copied $SRC onto $VOL:"; (cd "$VOL" && find . -type f ! -name '._*' | sort | sed 's/^\.\//  /')
diskutil eject "$DISK" >/dev/null && echo "Done. Stick ejected: unplug it."
