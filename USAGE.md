# Technical guide

Commands, code layout and setup. The reasons behind the design are in `DESIGN.md`.

## How it works

```
  coding agents and people, on any machine
      |  submit a job, wait for it, read the report card
      v
  +--------------------------------------------------------------+
  | hub laptop                                                   |
  |  lb-sched   queue, placement, learning, report cards,        |
  |             alerts, dashboard for phone and desktop          |
  |  Nomad      starts the jobs on the laptops                   |
  |  extras     package cache, AI plan usage meter, a caretaker  |
  |             agent that finds faults and proposes fixes       |
  +--------------------------------------------------------------+
      |  laptops fetch their work; the hub doesn't log in to them to start it
      v
  compute laptops: 4-12 cores, 8-16 GB each   +   daily laptops (only while idle)
  every job runs in a systemd scope: MemoryMax, CPUQuota, CPUWeight=1
```

## Example

```sh
python3 -m lb.submit --push ./myproj --cpu 4000 --mem 3000 --kind myproj-tests --wait -- pytest -n $LB_CPUS
```
```
myproj-tests-3f2a1c: done on possum exit 0 in 2.1m (estimated 2.4m)
report card: memory: booked 3000 MB, peak 1104 MB | cores: booked 4, used 3.7 | time: estimated 2.5m, took 2.1m
  !! MEMORY OVER-BOOKED 2x: booked 3000 MB, used 1104 MB; 1.6 GB sat idle that other jobs needed. Next time --mem 1508
```

## Main pieces

| Path | What it is |
|---|---|
| `lb/sched.py` | The scheduler on the hub: queue, placement, learning, report cards, alerts, HTTP API and dashboard |
| `lb/submit.py` | `python3 -m lb.submit`: queue a command, push a small folder with it, `--wait` |
| `lb/idle.py` | The watcher on the daily laptops: away / active / GPU in use, preempts politely |
| `lb/collect.py`, `lb/metrics*.py`, `lb/macsave.py` | Measurements: collector on each laptop, database on the hub, SQL and reports on :7493, time saved for the Mac, backup |
| `lb/ledger.py`, `lb/usagedb.py` | AI plan usage: readings, history, pacing advice (made for Claude plans) |
| `lb/caretaker.py`, `lb/proposals.py` | The caretaker, and the propose, approve on dashboard, run flow |
| `lb/skills.py`, `skills/shard-compute/` | The instructions agents read, served by the hub with versions and an installer |
| `lb/agents.py`, `lb/agenthook.py`, `lb/agents.html` | Board of the agent sessions: what each one is doing, its chat, messages to it |
| `lb/janitor.py`, `lb/rollreboot.py`, `lb/doctor.py` | Disk upkeep, rolling reboots, setup checks |
| `lb/burn.py` | Queue tasks to use the rest of a weekly AI plan limit late in the week |
| `setup/*.yml` | Ansible: Nomad, the scheduler, the caretaker, the PyPI cache, BOINC, shared libraries |
| `install-usb/` | Hands-free Ubuntu installer stick that turns a wiped laptop into a cluster node |
| `DESIGN.md`, `ONBOARDING.md`, `NODES.md` | How it was designed and why, adding a laptop, the machines |

Python standard library only, apart from DuckDB for questions to the measurements and the off-the-shelf services
(Nomad, Tailscale, systemd, CRIU, proxpi).

## Using it (agents and people)

```sh
# Queue work, then wait for it (the report card comes at the end)
python3 -m lb.submit --push . --cpu 2000 --kind myproj-tests -- npm test
python3 -m lb.sched wait <id>
python3 -m lb.sched logs <id>

# What the cluster is doing
python3 -m lb.sched status
curl -s http://<hub>:7490/cluster

# Heat limits: normal is easy on the batteries; a sprint runs hotter and ends by itself
python3 -m lb.sched heat status
python3 -m lb.sched heat sprint --for 20h --reason "big render" --by NAME   # at most 2 days, renewable
python3 -m lb.sched heat normal

# How much of the AI plan is left? One line, so it costs an agent about 25 tokens
curl -s http://<hub>:7490/u

# Working on a daily laptop by hand: no new jobs there (running ones finish)
python3 -m lb.sched reserve deb --hours 3 --note "GPU work by hand"
```

Agents learn all of this from one instruction file, `skills/shard-compute/SKILL.md`.
Any agent that can read a file and run a shell command can follow it. The hub also
serves an installer, which puts it in `~/.claude/skills`:

```sh
curl -s http://<hub>:7490/skills/install | python3 -
```

It also teaches agents how to book memory, and the report cards show them how close
they got:

1. Run a small pilot with a padded guess.
2. Read the measured peak on the card.
3. Fit how memory grows with input size from two pilots.
4. Book the prediction plus 25%.

In one live test, two pilots predicted 2,310 MB for the full run, and it peaked at 2,307 MB.

## Setting up your own

Roughly:

1. Put Ubuntu Server and Tailscale on each spare laptop (`install-usb/` makes a
   stick that does this hands-free).
2. List them in `setup/inventory.ini`, then run the playbooks from `setup/`
   (start with `nomad.yml`, then `sched.yml`). `ONBOARDING.md` walks through
   adding a laptop.
3. Point your agents at the hub: give them `skills/shard-compute/SKILL.md`, and add
   a line to their standing instructions saying that heavy work goes to the cluster.

The addresses, names and paths in this repo belong to the home it was built in.
Replace them with your own, starting with `setup/inventory.ini`. The laptops are
meant to sit on a private network such as Tailscale: **don't put the hub on the open
internet.**

## Tests

```sh
python3 -m pytest -q tests      # about 640 tests, under half a minute, no network
```

Known problem: some scheduler tests use a fixed date in December 2026 and fail once
it is more than a week old. That is a fault in the tests, not in the scheduler.

## Known limits

`lb/sched.py` is one large file and is due to be split.
