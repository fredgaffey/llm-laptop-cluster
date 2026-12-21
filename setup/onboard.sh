#!/bin/bash
# Usage: setup/onboard.sh NAME TS_IP "model comment"
# Adds NAME to inventory.ini (if missing) and runs site, ssh-mesh, nomad, wired.
set -euo pipefail
cd "$(dirname "$0")"
name=$1; ip=$2; comment=${3:-}
if ! grep -q "^$name " inventory.ini; then
  python3 - "$name" "$ip" "$comment" <<'PY'
import sys
n,ip,c=sys.argv[1:4]
s=open('inventory.ini').read()
s=s.replace("\n\n[mac]",f"\n{n} ansible_host={ip} role=compute   # {c}\n\n[mac]",1)
open('inventory.ini','w').write(s)
PY
fi
vars=$(mktemp); trap 'rm -f "$vars"' EXIT
printf 'ansible_become_password: %s\n' "${ANSIBLE_BECOME_PASS:-password}" > "$vars"
computes=$(ansible-inventory -i inventory.ini --list | python3 -c '
import json,sys
h=json.load(sys.stdin)["_meta"]["hostvars"]
print(",".join(k for k,v in h.items() if v.get("role")=="compute"))')
ansible-playbook site.yml --limit "$name" -e @"$vars"
ansible-playbook ssh-mesh.yml --limit "$computes,freds-macbook-pro" -e @"$vars"
ansible-playbook nomad.yml --limit "$name" -e @"$vars"
ansible-playbook wired.yml --limit "$name" -e @"$vars"
echo "Done. Update NODES.md and commit."
