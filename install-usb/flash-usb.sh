#!/bin/bash
# Writes out/lb-ubuntu.iso to the SanDisk stick plugged into deb.
#   ./flash-usb.sh
# Shows the stick's contents and asks you to type "yes" before erasing.
# Asks for deb's sudo password once.
set -euo pipefail
cd "$(dirname "$0")"
HOST=${HOST:-deb}
# By serial number, never /dev/sdX: those letters change between plugs.
DEV=${DEV:-/dev/disk/by-id/usb-SanDisk_Cruzer_Blade_04008202080425051907-0:0}
ISO=out/lb-ubuntu.iso
[ -f "$ISO" ] || { echo "no $ISO: run ./build-iso.sh first" >&2; exit 1; }
ssh "$HOST" "test -b '$DEV'" || { echo "stick not found on $HOST ($DEV)" >&2; exit 1; }

echo "Copying the image to $HOST..."
rsync -t --progress "$ISO" flash-remote.sh "$HOST:"

# stdin stays your terminal, so sudo's password prompt and the "yes" work.
ssh -t "$HOST" "sudo bash ~/flash-remote.sh '$DEV'; rm -f ~/flash-remote.sh"
