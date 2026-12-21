#!/bin/sh
# Remote-access helper for the Ubuntu installer. Started in the background by
# the first early-command, before anything else can fail. It:
#   1. lets Claude's SSH key in as root (the installer runs sshd),
#   2. brings up Tailscale from the copy on this stick (no download) as an
#      ephemeral node "lb-setup-<serial>" with Tailscale SSH on, retrying until
#      some network (Wi-Fi, phone tether, cable) works,
#   3. restarts the Wi-Fi service whenever it failed because wpa_supplicant
#      was not ready yet (the 203/EXEC race seen on possum).
# Log: /var/log/lb-helper.log
exec >>/var/log/lb-helper.log 2>&1
set -u
LB=/run/lb
echo "$(date) helper start"

SER=$(tr -cd 'A-Za-z0-9' < /sys/class/dmi/id/product_serial 2>/dev/null | tail -c 6 | tr '[:upper:]' '[:lower:]')
[ -n "$SER" ] || SER=$(tr -cd 0-9a-f < /proc/sys/kernel/random/uuid | head -c 6)
NAME="lb-setup-$SER"

# 1. SSH key for root (sshd allows root by key, never by password).
if [ -f "$LB/authorized_keys" ]; then
  mkdir -p /root/.ssh && chmod 700 /root/.ssh
  cat "$LB/authorized_keys" >> /root/.ssh/authorized_keys
  chmod 600 /root/.ssh/authorized_keys
fi

# 2. Tailscale, in memory only: the node disappears from the tailnet by itself
#    once this installer stops.
# Not under /run: it is mounted noexec in the installer.
TS=/var/lib/lb-ts
SOCK=$TS/tailscaled.sock
ts_up=0
if [ -f "$LB/tailscale.tgz" ] && [ -f "$LB/secrets/tailscale.key" ]; then
  mkdir -p "$TS"
  tar -xzf "$LB/tailscale.tgz" -C "$TS" --strip-components=1
  "$TS/tailscaled" --state=mem: --socket="$SOCK" --statedir="$TS/state" >"$TS/tailscaled.log" 2>&1 &
else
  echo "no tailscale.tgz or key on the stick: skipping Tailscale"
  ts_up=1
fi

# Keep working for the life of the installer.
while :; do
  # 3. Wi-Fi race: a netplan-wpa unit that failed before wpa_supplicant existed.
  if command -v wpa_supplicant >/dev/null 2>&1; then
    for u in $(systemctl list-units --failed --plain --no-legend 'netplan-wpa-*' 2>/dev/null | awk '{print $1}'); do
      echo "$(date) restarting $u"
      systemctl restart "$u"
    done
  fi
  if [ "$ts_up" = 0 ]; then
    if "$TS/tailscale" --socket="$SOCK" up --auth-key="file:$LB/secrets/tailscale.key" \
         --ssh --hostname="$NAME" --timeout=30s; then
      echo "$(date) tailscale up as $NAME: $("$TS/tailscale" --socket="$SOCK" ip -4)"
      ts_up=1
      echo "$NAME" > /run/lb-setup-name
    fi
  fi
  sleep 20
done
