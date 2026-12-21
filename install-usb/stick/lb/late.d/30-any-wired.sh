# Wired links, same as setup/wired.yml (keep the two in step).
# A USB gigabit adapter (r8152) beats Wi-Fi (metric 600); anything else wired
# (phone USB tether, dock) works but never takes the default route from Wi-Fi.
# With no Wi-Fi up, the tether is still the only route, so it is used.
cat > "$TARGET/etc/netplan/90-lb-any-wired.yaml" <<'NETPLAN'
# Managed by load_balancer/setup/wired.yml
network:
  version: 2
  ethernets:
    a-usb-gigabit:
      match:
        driver: r8152
      dhcp4: true
      dhcp6: false
      optional: true
      dhcp4-overrides:
        route-metric: 100
    z-other-wired:
      match:
        name: "en*"
      dhcp4: true
      dhcp6: false
      optional: true
      dhcp4-overrides:
        route-metric: 700
NETPLAN
chmod 600 "$TARGET/etc/netplan/90-lb-any-wired.yaml"
