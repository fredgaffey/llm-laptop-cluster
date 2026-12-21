# Machines

## Naming convention

New machines are named after **Australian animals**.

1. One common word, easy to say and spell (voice typing gets it right).
2. Each name starts with a different sound from the others in use.
3. No job in the name: what a machine does lives in `setup/inventory.ini`.
4. Put a sticker with the name on the laptop.

Existing machines keep their names (`deb`, `freds-macbook-pro`): too much
already refers to them.

Next names, in order: **wombat, possum, dingo**, then koala, emu, numbat,
bilby, platypus, kangaroo, galah. Skip hard spellings (quokka, echidna).

## In use

| Name | Hardware | OS | Role | Notes |
|---|---|---|---|---|
| deb | Lenovo Legion 5 16IRX9: i9-14900HX (32 threads), RTX 4070 8 GB, 32 GB RAM, 1 TB NVMe | Ubuntu 24.04 | daily + hub | Idle-only Nomad client (lb.idle); never while its GPU trains |
| freds-macbook-pro | MacBook Pro, Apple M5 (10 cores), 32 GB | macOS (arm64) | daily | Idle-only Nomad client, opt-in jobs only (`--os darwin/any`); hostname freds-mac |

## Reserved

| Name | Status |
|---|---|
| wombat | next new laptop |
| possum | |
| dingo | |

## Adding a laptop

1. Boot it from the install stick and type "yes". It installs Ubuntu and
   joins Tailscale as `lb-<serial>`.
2. Add it to `setup/inventory.ini`, under `[linux]`:
   `wombat ansible_host=lb-xxxxxx role=compute`
3. Run `ansible-playbook site.yml --limit wombat --ask-become-pass`
   (the become password is `password` the first time).
4. Copy `setup/secrets/passwords/wombat` into your password manager, then
   delete the file. Change `ansible_host` to `wombat` and move the name
   from Reserved to In use above.

## Install gotchas (learned on wombat, 2026-12-21)

- **Intel Optane / RST laptops (HP, Dell):** set BIOS storage mode to **AHCI**, not
  RAID/RST, before installing. Otherwise Linux's mdadm claims the disk (isw_raid_member)
  and the installer fails with "Device or resource busy" wiping it. Remote fix from the
  installer shell: `mdadm --stop /dev/md12X; mdadm --zero-superblock /dev/nvmeXn1;
  wipefs -a /dev/nvmeXn1`, then `snap restart subiquity` and type yes again.
- Check RAM slots (`sudo dmidecode -t 17`): a free SODIMM slot is the cheapest upgrade;
  agents are RAM-bound (~300-500 MB each), and two sticks also give dual-channel.
- HP consumer laptops: no battery charge limit from Linux; enable "Adaptive Battery
  Optimizer" in BIOS (Esc, F10, Configuration).

| Name | Model | CPU | RAM | Disk | Notes |
|---|---|---|---|---|---|
| possum | HP Envy x360 14-fc0xxx | Core Ultra 7 155U 12c/14t | 16 GB LPDDR5-6400, soldered | 512 GB | Tailscale 100.111.23.3; ~4x wombat (sha256 multi) |
| dingo | HP Pavilion Plus 14-ew0xxx | i7-1355U 10c/12t | 16 GB | Samsung 512 GB | Tailscale 100.66.184.53; first install from the CIDATA stick |
| wombat | HP Pavilion x360 14-dw0xxx | i5-1035G1 4c/8t, 15 W (PL1 17 W, PL2 40 W) | 8 GB DDR4-3200, 1 slot free (max 32) | 512 GB SSD + 27 GB Optane (free) | Tailscale 100.79.119.47; 98 °C at full load |
| koala | HP Pavilion x360 14-ek1xxx | i5-1335U 10c/12t | 16 GB | | Tailscale 100.79.54.115 |
| emu | HP ENVY x360 15-ee0xxx | Ryzen 5 4500U 6c/6t | 8 GB | | Tailscale 100.100.38.118; Wi-Fi needed wpasupplicant installing |
| numbat | HP ENVY x360 13-bf0xxx | i5-1230U 10c/12t | 16 GB | | Tailscale 100.74.135.79; Wi-Fi needed wpasupplicant installing |

See ONBOARDING.md for adding a laptop. Nomad server: wombat (100.79.119.47:4646, ACL token in /etc/nomad-acl/ on wombat).
