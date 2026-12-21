# Any wired link added later (phone USB tethering, USB adapter, dock) gets DHCP.
cat > "$TARGET/etc/netplan/90-lb-any-wired.yaml" <<'NETPLAN'
network:
  version: 2
  ethernets:
    any-wired:
      match:
        name: "en*"
      dhcp4: true
      optional: true
NETPLAN
chmod 600 "$TARGET/etc/netplan/90-lb-any-wired.yaml"
