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
| deb | Lenovo Legion 5 16IRX9: i9-14900HX (32 threads), RTX 4070 8 GB, 32 GB RAM, 1 TB NVMe | Ubuntu 24.04 | daily + hub | Disk 100% full (2026-12-21) |
| freds-macbook-pro | MacBook Pro | macOS | daily | |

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
