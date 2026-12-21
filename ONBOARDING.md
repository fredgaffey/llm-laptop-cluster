# Adding a laptop

Plays live in `setup/`. The laptop must be on Tailscale (appears as `lb-xxxxxx`).

1. Pick the next name from NODES.md (e.g. `numbat`). On the laptop (or over ssh):
   `sudo hostnamectl set-hostname numbat && sudo tailscale set --hostname=numbat`
2. Add one line to `setup/inventory.ini` under `[linux]`:
   `numbat ansible_host=<tailscale-ip> role=compute   # model, CPU, RAM`
3. Put the become password in a temp vars file (never on the command line):
   `printf 'ansible_become_password: password\n' > /tmp/b.yml` (delete after).
4. Run, from `setup/` (`-e @/tmp/b.yml` on each):
   - `ansible-playbook all.yml --skip-tags mesh --limit numbat`   (site, nomad, wired, libs,
     screen, sched, ledger, backup: everything a freshly installed laptop lacks; the
     USB installer itself runs no playbooks, so this step is what makes a fresh install
     match the fleet)
   - `ansible-playbook ssh-mesh.yml --limit <all compute hosts + freds-macbook-pro>`
     (needs every compute host in `--limit` so the key lists are complete; deb is
     left out on purpose, so it won't know the new name)
5. Check: `ssh wombat` then
   `NOMAD_ADDR=http://100.79.119.47:4646 NOMAD_TOKEN=$(sudo jq -r .SecretID /etc/nomad-acl/bootstrap.json) nomad node status`
6. Benchmark it for the scheduler's speed table (about 6 min of full CPU; run it while
   the laptop is otherwise idle, lid as it will normally be):
   `d=bench/results-$(date +%Y%m%d-%H%M); mkdir -p $d; ssh numbat 'bash -s' < bench/bench.sh > $d/numbat.txt`
   then copy it to the hub: `ansible-playbook setup/sched.yml -e @/tmp/b.yml` (the hub
   uses each laptop's newest finished run; until then the laptop counts as speed 1.0).
   `python3 -m lb.sched status` should list it.
7. Update NODES.md, commit.

`setup/onboard.sh NAME TS_IP "comment"` does steps 2-4 for you (it asks for no
password on the command line: it reads `ANSIBLE_BECOME_PASS` from the environment,
default `password`).

## Daily laptops (deb, the Mac): idle-only workers

Not for new compute laptops. `role=daily` in inventory.ini, then
`ansible-playbook nomad.yml --limit deb -e @/tmp/b.yml` (apt Nomad client, `lb-idle`
systemd user service) or `ansible-playbook nomad.yml --limit freds-macbook-pro` (no sudo:
Nomad binary in ~/.local/bin, launchd agents `lb.nomad` and `lb.idle`). The watcher runs
from the repo copy (`~/random_stuff/load_balancer`), so rsync the repo to deb after
changing lb/. No manual benchmark: the watcher runs `bench.sh 60` itself the first time
the laptop is idle and uploads it. Thresholds: `~/.config/lb/idle.json` (DESIGN.md,
"Daily laptops"). Logs: `journalctl --user -u lb-idle` on deb, `~/Library/Logs/lb-idle.log`
and `lb-nomad.log` on the Mac.

## Notes
- The scheduler (lb-sched) runs on the Nomad server laptop; re-run `setup/sched.yml`
  after changing lb/ or bench/. If the server laptop ever moves, run that play for the
  new one (its sched.db in /var/lib/lb-sched holds the queue, history and leases). It is backed up nightly (setup/backup.yml);
  see setup/RESTORE-wombat-db.md.
- After a whole-laptop lease, `setup/restore.sh NAME` re-runs these plays on one laptop (all.yml + ssh-mesh)
  (`python3 -m lb.sched reclaim` / `restore NAME` do it for you).
- Nomad server: the node with `nomad_server=true` (wombat). Clients find it via
  `nomad_server_ip` in inventory.ini. ACL token: `/etc/nomad-acl/bootstrap.json` on wombat (root).
- Wired: r8152 USB gigabit gets metric 100 (beats Wi-Fi 600); any other wired link
  (phone USB tether) gets metric 700, so it never becomes the default route over Wi-Fi.
- Wi-Fi netplan (`50-cloud-init.yaml`) is never touched by these plays.
