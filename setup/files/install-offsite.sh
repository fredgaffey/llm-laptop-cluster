#!/bin/bash
# Mac: install the hourly off-site backup (lb/offsite.py). Safe to run again. Then: python3 -m lb.offsite add ...
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); repo=$(cd "$here/../.." && pwd); share=~/.local/share/lb
app="$share/Cluster Backup.app"; plist=~/Library/LaunchAgents/lb.offsite.plist
mkdir -p "$app/Contents/MacOS"
swiftc -O "$here/file-uploaded.swift" -o "$share/file-uploaded"
cc -O2 "$here/lb-offsite-launcher.c" -o "$app/Contents/MacOS/launcher"
cat > "$app/Contents/Info.plist" <<P
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>CFBundleExecutable</key><string>launcher</string>
  <key>CFBundleIdentifier</key><string>lb.offsite</string>
  <key>CFBundleName</key><string>Cluster Backup</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSUIElement</key><true/>
  <key>NSFileProviderDomainUsageDescription</key><string>Saves encrypted cluster backups to your OneDrive.</string>
</dict></plist>
P
codesign -f -s - "$app"
cat > "$plist" <<P
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>lb.offsite</string>
  <key>ProgramArguments</key><array><string>$app/Contents/MacOS/launcher</string></array>
  <key>AssociatedBundleIdentifiers</key><string>lb.offsite</string>
  <key>WorkingDirectory</key><string>$repo</string>
  <key>EnvironmentVariables</key><dict>
    <key>PYTHONPATH</key><string>$repo</string>
    <key>PYTHONDONTWRITEBYTECODE</key><string>1</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>3600</integer>
  <key>Nice</key><integer>10</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/lb-offsite.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/lb-offsite.log</string>
</dict></plist>
P
launchctl bootout "gui/$(id -u)/lb.offsite" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "installed; log: ~/Library/Logs/lb-offsite.log"
