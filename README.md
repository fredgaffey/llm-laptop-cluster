# llm-laptop-cluster

**A compute cluster made of old laptops, built for LLM coding agents to use.**

Six second-hand laptops live in a closet. Two daily laptops (a Mac and a Linux
gaming laptop) join in when nobody is using them. Claude Code agents on any of
them send heavy work, like test suites, builds, sweeps, evals and GPU training,
to the cluster with one command. They get a report card back telling them how
well they sized the job.

It is a real system that runs every day, not a demo. It is also personal: the
defaults fit one home's machines, and you would adapt it to yours.

```sh
python3 -m lb.submit --push ./myproj --cpu 4000 --mem 3000 --kind myproj-tests --wait -- pytest -n $LB_CPUS
```
```
myproj-tests-3f2a1c: done on possum exit 0 in 2.1m (estimated 2.4m)
report card: memory: booked 3000 MB, peak 1104 MB | cores: booked 4, used 3.7 | time: estimated 2.5m, took 2.1m
  !! MEMORY OVER-BOOKED 2x: booked 3000 MB, used 1104 MB; 1.6 GB sat idle that other jobs needed. Next time --mem 1508
```

## Why

Coding agents are now good at writing code and bad at waiting for it. A laptop
running an agent that runs the test suite four times an hour is mostly idle CPU
on every *other* laptop in the house. This project turns that spare CPU into
one queue that agents can use safely without a human in the loop:

- **Agents size their own jobs, and learn.** Every job ends with a report card:
  memory, cores and time booked vs used. The scheduler also learns each job
  kind's real peak memory after three runs, and books it by itself.
- **Your own work always wins.** Jobs run at the lowest CPU priority. On the
  daily laptops they only start when you have been away 10 minutes. If you
  start your own GPU job, the cluster's GPU job is moved off within seconds.
- **It runs unattended.** The laptops reboot, heal and tidy themselves. A small
  Claude "caretaker" looks for faults and proposes fixes, which you approve
  from your phone.
- **It watches your Claude usage too.** One `curl` (about 25 tokens) tells an
  agent how much of the 5-hour and weekly limits is left, and when the 5-hour
  window will run out at the current pace.

## How it works

```
  agents (Claude Code on the Mac, the Linux laptop, ...)
      |  lb.submit / lb.sched           curl <hub>:7490/u   (usage, one line)
      v
  +--------------------------------------------------------------+
  | hub laptop ("wombat")                                        |
  |  lb-sched   queue, earliest-finish-time placement, learning, |
  |             report cards, alerts, dashboard (PWA), skills    |
  |  Nomad      server: runs the jobs on the laptops             |
  |  lb-ledger  Claude usage readings and pacing                 |
  |  lb-pypi    PyPI cache for the home network                  |
  |  caretaker  Claude (Sonnet) finds faults, proposes fixes     |
  +--------------------------------------------------------------+
      |  Nomad clients pull their work (no SSH into anyone)
      v
  compute laptops: 4-12 cores, 8-16 GB each   +   daily laptops (only while idle)
  every job runs in a systemd scope: MemoryMax, CPUQuota, CPUWeight=1
```

- **Placement is by earliest finish time**, not "least loaded". It counts queue
  wait, the time to copy the job's files, and each laptop's measured speed.
- **Memory is enforced by the kernel.** A job that outgrows its booking is
  frozen to disk with CRIU and resumed on the same laptop with more memory. If
  that laptop can't give enough, it stops with a clear message to resubmit
  bigger, and the report card says so.
- **Machines pull, never push.** The daily laptops ask the hub for work. Nothing
  on the closet laptops can log in to them, so a bad job can't reach your
  personal machines.

## Main pieces

| Path | What it is |
|---|---|
| `lb/sched.py` | The scheduler on the hub: queue, placement, learning, report cards, alerts, HTTP API and dashboard |
| `lb/submit.py` | `python3 -m lb.submit`: queue a command, push a small folder with it, `--wait` |
| `lb/idle.py` | The watcher on the daily laptops: away / active / GPU in use, preempts politely |
| `lb/collect.py`, `lb/metrics*.py`, `lb/macsave.py` | Measurements: collector on each laptop, database on the hub, SQL and reports on :7493, time saved for the Mac, backup |
| `lb/ledger.py`, `lb/usagedb.py` | Claude plan usage: readings, history, pacing advice |
| `lb/caretaker.py`, `lb/proposals.py` | The caretaker, and the propose, approve on dashboard, run flow |
| `lb/skills.py`, `skills/shard-compute/` | The Claude skill agents read, served by the hub with versions and an installer |
| `lb/agents.py`, `lb/agenthook.py`, `lb/agents.html` | Board of every Claude session: what each one is doing, its chat, messages to it |
| `lb/janitor.py`, `lb/rollreboot.py`, `lb/doctor.py` | Disk upkeep, rolling reboots, setup checks |
| `lb/burn.py` | Queue tasks to use the rest of the weekly Claude limit late in the week |
| `setup/*.yml` | Ansible: Nomad, the scheduler, the caretaker, the PyPI cache, BOINC, shared libraries |
| `install-usb/` | Hands-free Ubuntu installer stick that turns a wiped laptop into a cluster node |
| `DESIGN.md`, `ONBOARDING.md`, `NODES.md` | How it was designed and why, adding a laptop, the machines |

Python standard library only, apart from DuckDB for questions to the measurements and the off-the-shelf services
(Nomad, Tailscale, systemd, CRIU, proxpi).

## Using it (agents and people)

```sh
# Is there Claude usage to spare?
curl -s http://<hub>:7490/u
# 5h 28% (resets 4.3h) | week 26% (resets 105h) | 5h full in 110m at 39%/h | OK for new agents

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

# Working on a daily laptop by hand: no new jobs there (running ones finish)
python3 -m lb.sched reserve deb --hours 3 --note "GPU work by hand"
```

Agents learn all of this from one skill. Install or update it from the hub:

```sh
curl -s http://<hub>:7490/skills/install | python3 -
```

The skill also teaches the memory method that the report cards close the loop on:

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
3. Point agents at the hub: install the skill, and add the snippet from
   `curl -s http://<hub>:7490/skills/claude-md` to your `CLAUDE.md`.

The addresses, machine names and tailnet name in this repo are stand-ins
(`100.64.0.x`, `wombat.your-tailnet.ts.net`). Swap in your own.

## Tests

```sh
python3 -m pytest -q tests      # about 420 tests, a few seconds, no network
```

## Status

Running daily on 8 machines (6 in the closet, 2 daily laptops) since December 2026.
Known rough edges: `lb/sched.py` is one large file and is due to be split. The
dashboard and agent board are functional rather than pretty.

## License

MIT. See `LICENSE`.
