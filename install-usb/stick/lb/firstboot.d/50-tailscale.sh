# Runs once on the first boot (network is up). Installs Tailscale and joins
# with lb/secrets/tailscale.key if the stick had one; then deletes the key.
curl -fsSL https://tailscale.com/install.sh | sh
KEY=/opt/lb-install/secrets/tailscale.key
if [ -f "$KEY" ]; then
  tailscale up --auth-key="file:$KEY" --hostname="$(cat /etc/hostname)"
  shred -u "$KEY"
fi
