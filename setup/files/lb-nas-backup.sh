#!/bin/bash
# Copy wombat's nightly lb backups (scheduler + Claude usage DBs) to the NAS.
# Run hourly by launchd (lb.nas-backup) on the Mac: does nothing unless the NAS
# share is mounted, and at most one copy per day. Keeps 90 days on the NAS.
set -euo pipefail
NAS=/Volumes/GaffeyShared/Fred/lb-backups
STAMP=~/.cache/lb/nas-backup-day
[ -d /Volumes/GaffeyShared/Fred ] || exit 0
[ "$(cat "$STAMP" 2>/dev/null)" = "$(date +%F)" ] && exit 0
mkdir -p "$NAS"
rsync -a --timeout=60 -e "ssh -o BatchMode=yes -o ConnectTimeout=10" \
  wombat:/var/backups/lb/ "$NAS/" 2>/dev/null \
  || rsync -a --timeout=60 -e "ssh -o BatchMode=yes -o ConnectTimeout=10" deb:backups/lb/ "$NAS/"
find "$NAS" -type f -mtime +90 -delete
date +%F > "$STAMP"
date -u +%s > "$NAS/.last-copy"
echo "$(date) copied to $NAS: $(ls "$NAS" | wc -l | tr -d ' ') files"
