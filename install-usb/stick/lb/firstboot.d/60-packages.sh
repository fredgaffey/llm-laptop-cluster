# First boot. The extra packages, installed once the internet works (the
# install itself never downloads anything). Retries every minute until done.
cat > /etc/systemd/system/lb-packages.service <<'UNIT'
[Unit]
Description=Install load-balancer base packages, retrying until online
After=network-online.target

[Service]
Type=oneshot
Environment=DEBIAN_FRONTEND=noninteractive
ExecStart=/bin/sh -c 'apt-get update && apt-get install -y git-annex rsync jq curl chrony wpasupplicant && systemctl disable lb-packages.service'
Restart=on-failure
RestartSec=60

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable lb-packages.service
systemctl start --no-block lb-packages.service
