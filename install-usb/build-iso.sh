#!/bin/bash
# Builds out/lb-ubuntu.iso: the Ubuntu 24.04 server ISO plus our autoinstall.
# One ISO works for every compute laptop.
#
#   ./build-iso.sh ~/Downloads/ubuntu-24.04.x-live-server-amd64.iso
#
# Needs: xorriso (brew install xorriso), openssl 3+.
# Secrets live in install-usb/secrets/ (git-ignored):
#   tailscale.key  a Tailscale auth key: reusable, pre-approved, expiring
#   wifi.txt       optional: line 1 SSID, line 2 password (else use ethernet)
# You are asked for fred's login password; only its hash goes on the ISO.
set -euo pipefail
cd "$(dirname "$0")"
SRC=${1:?usage: build-iso.sh <ubuntu-24.04-live-server-amd64.iso>}
[ -f secrets/tailscale.key ] || echo "No secrets/tailscale.key: new laptops will need \"sudo tailscale up\" once." >&2
command -v xorriso >/dev/null || { echo "need xorriso: brew install xorriso" >&2; exit 1; }

read -rsp "Password for user fred on the new laptops: " PW; echo
read -rsp "Again: " PW2; echo
[ "$PW" = "$PW2" ] || { echo "passwords differ" >&2; exit 1; }
HASH=$(printf '%s' "$PW" | openssl passwd -6 -stdin); unset PW PW2

mkdir -p out/stage/lb
if [ -f secrets/tailscale.key ]; then cp secrets/tailscale.key out/stage/lb/tailscale.key; fi

# Fill the template. Python keeps quoting safe for any SSID or password.
HASH="$HASH" PUBKEY="$(cat ~/.ssh/id_ed25519.pub)" python3 - <<'EOF'
import os, json, pathlib
t = pathlib.Path("autoinstall.yaml.in").read_text()
# No Wi-Fi details: stop once on the network screen so Wi-Fi can be chosen
# and typed at the laptop. With them: fully automatic.
net = ("  interactive-sections:\n    - network\n")
wifi = pathlib.Path("secrets/wifi.txt")
if wifi.exists():
    ssid, pw = [l.strip() for l in wifi.read_text().splitlines()[:2]]
    if "WIFI-NAME-HERE" in ssid or "WIFI-PASSWORD-HERE" in pw:
        raise SystemExit("secrets/wifi.txt still has the placeholder lines")
    net = ("  network:\n    version: 2\n    wifis:\n      all-wlan:\n"
           "        match: {name: \"wl*\"}\n        dhcp4: true\n"
           f"        access-points:\n          {json.dumps(ssid)}:\n"
           f"            password: {json.dumps(pw)}\n")
t = (t.replace("@@NETWORK@@\n", net)
      .replace("@@PASSWORD_HASH@@", os.environ["HASH"])
      .replace("@@SSH_PUBKEY@@", os.environ["PUBKEY"]))
pathlib.Path("out/stage/autoinstall.yaml").write_text(t)
EOF

# Add our two files to the ISO and keep it bootable (BIOS and UEFI).
rm -f out/lb-ubuntu.iso
xorriso -indev "$SRC" -outdev out/lb-ubuntu.iso \
  -map out/stage/autoinstall.yaml /autoinstall.yaml \
  -map out/stage/lb /lb \
  -boot_image any replay
rm -rf out/stage
echo
echo "Built out/lb-ubuntu.iso."
[ -f secrets/tailscale.key ] && echo "It contains your Tailscale key: keep the stick safe."
echo "Flash it with ./flash-usb.sh"
