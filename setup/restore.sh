#!/bin/bash
# Usage: setup/restore.sh NAME
# Puts a compute laptop back the way setup/ makes it, after a whole-laptop
# lease (lb/lease.py runs this). The onboarding plays (all.yml, then ssh-mesh). Never reboots. Become password from ANSIBLE_BECOME_PASS (default:
# password), via a temp file, never on the command line.
#
# TODO(reinstall): for WIPE, first reinstall from the laptop's USB stick
# (sudo efibootmgr --bootnext <stick> && reboot; it comes back as itself),
# wait for Tailscale, then run this.
set -euo pipefail
cd "$(dirname "$0")"
name=$1
grep -q "^$name .*role=compute" inventory.ini || { echo "$name is not a compute laptop in inventory.ini" >&2; exit 2; }
vars=$(umask 077; mktemp); trap 'rm -f "$vars"' EXIT
printf 'ansible_become_password: %s\n' "${ANSIBLE_BECOME_PASS:-password}" > "$vars"
computes=$(ansible-inventory -i inventory.ini --list | python3 -c '
import json,sys
h=json.load(sys.stdin)["_meta"]["hostvars"]
print(",".join(k for k,v in h.items() if v.get("role")=="compute"))')
# all.yml = site, nomad, wired, libs, screen, sched, ledger, backup (everything a
# fresh install lacks). ssh-mesh needs every compute laptop in view, so it is
# skipped there (tag "mesh") and run here with the full list.
ansible-playbook all.yml --skip-tags mesh --limit "$name" -e @"$vars"
ansible-playbook ssh-mesh.yml --limit "$computes,freds-macbook-pro" -e @"$vars"
