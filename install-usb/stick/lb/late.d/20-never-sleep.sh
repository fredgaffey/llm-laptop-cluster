# A compute laptop never sleeps, lid shut or not. (Same as `systemctl mask`.)
for t in sleep suspend hibernate hybrid-sleep; do
  ln -sf /dev/null "$TARGET/etc/systemd/system/$t.target"
done
mkdir -p "$TARGET/etc/systemd/logind.conf.d"
printf '[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\nHandleLidSwitchDocked=ignore\n' \
  > "$TARGET/etc/systemd/logind.conf.d/lb-lid.conf"
