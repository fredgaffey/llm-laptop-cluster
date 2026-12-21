#!/bin/bash
# Builds out/stick/: the files for the stick's CIDATA partition.
#   ./make-config.sh            (asks for the new-laptop login password)
# Inputs: stick/ (templates + scripts), ~/.ssh/id_ed25519.pub, and optional
# secrets/wifi.txt (line 1 name, line 2 password), secrets/tailscale.key.
# Copy the result onto the stick with ./add-config-partition.sh (first time)
# or just drag the files onto the CIDATA drive in Finder afterwards.
set -euo pipefail
cd "$(dirname "$0")"
OUT=${OUT:-out/stick}
if [ -n "${LB_PASSWORD_HASH:-}" ]; then HASH=$LB_PASSWORD_HASH; else
  read -rsp "Password for user fred on the new laptops: " PW; echo
  read -rsp "Again: " PW2; echo
  [ "$PW" = "$PW2" ] || { echo "passwords differ" >&2; exit 1; }
  HASH=$(printf '%s' "$PW" | openssl passwd -6 -stdin); unset PW PW2
fi
rm -rf "$OUT"; mkdir -p "$OUT"
cp stick/meta-data "$OUT/"
cp -R stick/lb "$OUT/lb"
mkdir -p "$OUT/lb/secrets"
if [ -z "${NO_TAILSCALE:-}" ] && [ -f secrets/tailscale.key ]; then cp secrets/tailscale.key "$OUT/lb/secrets/"; fi

HASH="$HASH" PUBKEY="$(cat ~/.ssh/id_ed25519.pub)" OUT="$OUT" python3 - <<'PY'
import json, os, pathlib
t = pathlib.Path("stick/user-data.in").read_text()
# No Wi-Fi details: stop once on the network screen. With them: automatic.
net = "  interactive-sections:\n    - network\n"
wifi = pathlib.Path("secrets/wifi.txt")
if wifi.exists():
    ssid, pw = [l.strip() for l in wifi.read_text().splitlines()[:2]]
    if "WIFI-NAME-HERE" in ssid or "WIFI-PASSWORD-HERE" in pw:
        raise SystemExit("secrets/wifi.txt still has the placeholder lines")
    net = ("  network:\n    version: 2\n"
           "    ethernets:\n      any-wired:\n        match: {name: \"en*\"}\n"
           "        dhcp4: true\n        optional: true\n"
           "    # LB-WIFI-BEGIN\n"
           "    wifis:\n      LB_WIFI_IFACE:\n"
           "        dhcp4: true\n        optional: true\n"
           f"        access-points:\n          {json.dumps(ssid)}:\n"
           f"            password: {json.dumps(pw)}\n"
           "    # LB-WIFI-END\n")
t = (t.replace("@@NETWORK@@\n", net)
      .replace("@@PASSWORD_HASH@@", os.environ["HASH"])
      .replace("@@SSH_PUBKEY@@", os.environ["PUBKEY"]))
pathlib.Path(os.environ["OUT"], "user-data").write_text(t)
PY
echo "Built $OUT:"; (cd "$OUT" && find . -type f | sort | sed 's/^\.\//  /')
