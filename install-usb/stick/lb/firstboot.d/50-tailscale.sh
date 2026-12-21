# First boot. Installs Tailscale from the copy on the stick (no internet
# needed) as a normal service, then joins with a retrying service, so it joins
# whenever a network appears, even if that's hours later.
T=$(mktemp -d)
tar -xzf /opt/lb-install/tailscale.tgz -C "$T" --strip-components=1
install -m 755 "$T/tailscaled" /usr/sbin/tailscaled
install -m 755 "$T/tailscale" /usr/bin/tailscale
install -m 644 "$T/systemd/tailscaled.service" /etc/systemd/system/tailscaled.service
[ -f /etc/default/tailscaled ] || install -m 644 "$T/systemd/tailscaled.defaults" /etc/default/tailscaled
rm -rf "$T"
systemctl daemon-reload
systemctl enable --now tailscaled

cat > /opt/lb-install/join.sh <<'JOIN'
#!/bin/sh
# Join the tailnet once; the key is then deleted and this service disabled.
KEY=/opt/lb-install/secrets/tailscale.key
[ -f "$KEY" ] || exit 0
tailscale up --auth-key="file:$KEY" --hostname="$(cat /etc/hostname)" --timeout=60s || exit 1
shred -u "$KEY"
systemctl disable lb-join.service
JOIN
chmod 700 /opt/lb-install/join.sh
cat > /etc/systemd/system/lb-join.service <<'UNIT'
[Unit]
Description=Join Tailscale (load balancer), retrying until online
After=tailscaled.service network-online.target
Wants=tailscaled.service

[Service]
Type=oneshot
ExecStart=/opt/lb-install/join.sh
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable lb-join.service
systemctl start --no-block lb-join.service
