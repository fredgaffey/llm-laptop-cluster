# Runs in the installer after the system is installed. $TARGET is the new
# system's root. Unique name from the serial number, e.g. lb-8f3k2a.
SER=$(tr -cd 'A-Za-z0-9' < /sys/class/dmi/id/product_serial | tail -c 6 | tr '[:upper:]' '[:lower:]')
[ -n "$SER" ] || SER=$(tr -cd 0-9a-f < /proc/sys/kernel/random/uuid | head -c 6)
echo "lb-$SER" > "$TARGET/etc/hostname"
sed -i "s/lb-node/lb-$SER/g" "$TARGET/etc/hosts"
