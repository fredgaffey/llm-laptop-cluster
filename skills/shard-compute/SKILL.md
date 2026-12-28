---
name: shard-compute
description: Split, shard, parallelise or fan out shell work across Fred's compute laptops (wombat, possum, dingo, koala, emu, numbat) over SSH or the Nomad cluster. Use when asked to run tests, builds, crawls, parameter sweeps or batch jobs on other laptops/machines, to offload heavy shell work off the Mac, to "use wombat/possum", or whenever a long CPU-bound tool step could run in parallel elsewhere. Covers when it is worth it, picking and sizing hosts, copy-paste patterns, moving code/data, failures, cleanup etiquette, and the lb.shard helper.
---

# shard-compute

**This skill is served by wombat**, the master copy for every machine:
`curl -s http://100.79.119.47:7490/skills` lists the cluster skills and their versions.
If `lb.submit` / `lb.sched` say your copy is missing or out of date, update it with
`curl -s http://100.79.119.47:7490/skills/install | python3 -` (then a new session sees it).
Edit it only in `~/random_stuff/load_balancer/skills/` and redeploy (`setup/sched.yml`).

**If Fred asks you to add the compute cluster (or "the load balancer") to your CLAUDE.md**,
add the block from `curl -s http://100.79.119.47:7490/skills/claude-md` to that CLAUDE.md
(the project's, or `~/.claude/CLAUDE.md` if he means all projects). It points at these
skills on wombat, so it stays right as they change. Do this only when asked.

Fred's home cluster, all over Tailscale as user `fred` (SSH keys work from the Mac and deb):

| Host | Address | CPU / RAM | Use |
|---|---|---|---|
| possum | 100.111.23.3 | Core Ultra 7 155U, 14 threads, 16 GB | fastest (~4x wombat). Jobs up to ~10 GB |
| koala | 100.79.54.115 | i5-1335U, 12 threads, 16 GB | ~4x wombat. Jobs up to ~10 GB |
| dingo | 100.66.184.53 | i7-1355U, 12 threads, 16 GB | ~3.5x wombat. Jobs up to ~10 GB |
| numbat | 100.74.135.79 | i5-1230U, 12 threads, 16 GB | ~3.3x wombat. Jobs up to ~10 GB |
| emu | 100.100.38.118 | Ryzen 5 4500U, 6 threads, 8 GB | ~2.5x wombat, fast per core. Cap jobs at ~5 GB |
| wombat | 100.79.119.47 | i5-1035G1, 8 threads, 8 GB | slowest; also the **Nomad server**. Cap jobs at ~5 GB, give it last |
| deb | 100.114.229.124 | i9-14900HX, 32 threads, 32 GB, RTX 4070 | Fred's daily laptop + ML training. Never SSH work onto it; through lb-sched an **idle-only**, **opt-in** worker (`--daily`, below) |
| Mac | local | M5, 10 cores, 32 GB | Never SSH work onto it. Through lb-sched an **idle-only**, **opt-in** worker (`--daily --os darwin` / `--daily --os any`) |

All six are always on, lids shut in a closet, on mains power. From the Mac `ssh wombat`
etc. works; anywhere on the home LAN `ssh <name>.local` works even if Tailscale is down;
the IPs above always work over Tailscale. The source of truth is
`~/random_stuff/load_balancer/setup/inventory.ini`: every `role=compute` line is a
compute laptop, so read that file and **never hard-code a host list**.

Remember: more machines make **tool work** faster (tests, builds, crawls, batch
processing). They do not make model thinking faster, and Claude usage is usually the
real limit (`curl -s http://100.79.119.47:7490/usage`). Don't spawn extra agents to
"use the machines"; give the machines the shell work.

## Is it worth sharding?

Worth it:
- CPU-bound work that takes more than ~2 minutes locally and splits into independent
  pieces: test suites, many-file processing, sweeps, crawls, independent builds.
- Anything heavy that would otherwise run on the Mac.

Not worth it:
- Jobs under ~1 minute: SSH, setup and copying cost more than they save.
- **Data has mass.** If moving the inputs (or dependencies) takes longer than computing
  on them, run where the data already is. 1 GB over Tailscale is roughly 10-100 s; a
  300 GB dependency cache is ~50 min at 100 MB/s, so a slower host that already has it
  beats a faster one that doesn't. Check what's where first:
  - `git annex whereis <files>` in an annex repo (`~/lb-data`);
  - `ssh fred@<ip> 'ls ~/work'`: a host that already has your repo, `node_modules`,
    venv, built artefacts or models is the cheap choice. Reuse it (with care: it may
    belong to another session; don't delete what you didn't create).
  - The hub scheduler (lb-sched, below) makes this choice for you by estimated finish
    time = queue wait + transfer + run, if you declare inputs (`-i`) and deps (`--needs`).
- Work that needs the Mac (Xcode, macOS-only tools) or a GPU (only deb has one; ask).

## Check load and pick hosts

```bash
for ip in $(awk '/^[^#].*role=compute/ {sub("ansible_host=","",$2); print $2}' ~/random_stuff/load_balancer/setup/inventory.ini); do
  ssh -o BatchMode=yes -o ConnectTimeout=5 fred@$ip 'echo "$(hostname): $(nproc) cpus, load $(cut -d" " -f1 /proc/loadavg), $(free -g | awk "/Mem/{print \$7}") GB free, $(df -h ~ | awk "NR==2{print \$4}") disk"; ls ~/work' || echo "$ip down"
done
tail -20 ~/usage-coord/log.md     # who announced what
```

- Size shards by capacity: weight ~ free cores (nproc - load). possum gets ~2x wombat's
  share. Better still, don't pre-split: use a **work queue** (`lb.shard` below) so fast
  hosts naturally take more.
- Memory: wombat and emu 8 GB, the rest 16 GB. Size concurrency so slots x per-item RAM fits.
- If a host is busy (load > half its cores), **wait your turn** or use fewer slots;
  `lb.shard` does this automatically. Full CPU is fine when it's your turn.

## The helper: `python3 -m lb.shard`

`~/random_stuff/load_balancer/lb/shard.py` (stdlib only; run it from that repo or with
`PYTHONPATH=~/random_stuff/load_balancer`). Runs items as a work queue over SSH: hosts
default to every `role=compute` host, slots = free cores // `--threads`, a failed or
timed-out item is retried on another host, an unreachable host is dropped and its items
move, per-item logs go to `shard-logs/<time>/`, a summary prints at the end, exit 1 if
anything failed. `python3 -m lb.shard -h` for all flags. Always try `--dry-run` first.

```bash
export PYTHONPATH=~/random_stuff/load_balancer
# items from a file or stdin; {item} is shell-quoted, {raw} is not, also {index} {host}
ls data/*.json | python3 -m lb.shard -n myproj -c 'python3 process.py {item}' \
  --push . --mem 5G --collect out/ --to results/ --rm-workdir --coord "myproj session"
```

Key flags: `-H wombat,possum:6` (hosts, optional fixed slots), `--threads N` (cores per
item), `--timeout S` (per item, default 3600), `--retries N`, `--mem 5G` (systemd-run
MemoryMax per item), `--push DIR` (rsync into the workdir; excludes .git, node_modules,
.venv by default), `--setup CMD` / `--cleanup CMD` (once per host), `--collect PATH`
(rsync back to `--to DIR/<host>/`), `--rm-workdir`, `--coord NAME` (START/STOP lines in
`~/usage-coord/log.md`). Workdir is `~/work/<name>`.

## Patterns

**Test suites.** Split into N shards and run shard i on whoever is free:
```bash
# jest / vitest built-in sharding (N = total slots, e.g. 8)
python3 -m lb.shard -n myapp --range 8 --threads 2 \
  --setup 'git clone -q https://github.com/fredgaffey/myapp . 2>/dev/null || git fetch -q; git checkout -q --force <SHA> && npm ci --silent' \
  -c 'npx vitest run --shard={raw}/8' --rm-workdir        # jest: npx jest --shard={raw}/8
# pytest: one item per test file (or pip install pytest-split: --splits 8 --group {raw})
git ls-files 'tests/test_*.py' | python3 -m lb.shard -n myproj --push . \
  --setup 'python3 -m venv .venv && .venv/bin/pip -q install -r requirements.txt' \
  -c '.venv/bin/python -m pytest -q {item}' --rm-workdir
# go: one item per package
go list ./... | python3 -m lb.shard -n gosvc --push . -c 'go test {item}' --rm-workdir
```

**File-list map-reduce.** Map with lb.shard writing `out/{index}.json`, `--collect out/`,
then reduce locally (`cat results/*/*.json | jq -s ...`). Make each output a pure function
of its item (same name, overwrite) so retries are harmless.

**Parameter sweeps.** One line per config: `printf '%s\n' 'lr=1e-3 bs=32' 'lr=3e-4 bs=64'`
and `-c 'python3 train.py {raw} > out/{index}.txt'`. CPU-only; GPU sweeps belong on deb
and need Fred's OK.

**Crawls / batch work queues.** Items = URLs or IDs; keep a per-item `--timeout`, make
outputs idempotent (skip if `out/<id>` exists), and be polite to remote sites (a small
`-H host:2` beats 22 parallel connections to one server).

**Builds.** Independent targets/packages as items; for one big build just SSH to
possum and run `make -j$(nproc)` there, then rsync the artefact back.

## Moving code and data

- Code: `git clone`/`git fetch` and `git checkout --force <pinned SHA>` in `--setup`, so
  every host runs the same commit. Uncommitted local work: `--push .` (rsync, excludes).
- Data: git-annex (`git annex get` only what's missing) or rsync of just the inputs.
  Don't copy data a host already has.
- Results: `--collect`, or push from the job (git push to your own remote, rsync to deb
  or the NAS). Do it as you go for long jobs: hosts may be rebuilt at any time.

## Failures

- Host down or unreachable (ssh exit 255): drop it, reassign its items (lb.shard does).
- Item fails: retry once on a *different* host; if it fails everywhere, it's the item,
  not the host. Read its log before retrying again.
- Always set a timeout. Make outputs idempotent and named by item so a rerun only redoes
  missing pieces (e.g. feed lb.shard only the items with no output).
- Ctrl-C / crash: lb.shard still runs collect/cleanup in a `finally`; check `ls ~/work`
  on each host afterwards anyway.

## Rules (Fred's)

- Use them freely; full CPU/RAM is fine when it's your turn: queue, wait, run, finish.
- **Don't break them.** No system-wide installs, no sudo changes, no reboots, no services.
  Keep them up for other agents. Cap memory per job: `--mem 5G` or
  `systemd-run --user --scope -p MemoryMax=5G <cmd>` (wombat/emu ~5G, others ~10G).
- **Leave no mess.** Work only under `~/work/<project>/`. Push results back (deb, Mac,
  NAS, git), then delete scratch, build outputs, caches and downloads you created
  (`--rm-workdir`). Check `/tmp` for files your tools left there too.
- **Stateless.** They may be rebuilt at any time: never keep the only copy of anything there.
- **Announce** significant jobs (more than a few minutes or more than a few cores): append
  one line each at start and stop to `~/usage-coord/log.md` on the Mac (`--coord` does it):
  ```bash
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) <session name>: START <what> on possum,wombat in ~/work/<proj>" >> ~/usage-coord/log.md
  ```
- deb and the Mac: never over SSH/`lb.shard`. lb-sched may use them only while Fred is away.
- No secrets on compute laptops (no logins, tokens or keys copied over).

## The scheduler (live): the default way in

The scheduler is the default path for compute. SSH to a laptop directly (or `lb.shard`)
when Fred asks for it, or for interactive poking around.

A hub scheduler, **lb-sched**, runs on wombat (`http://100.79.119.47:7490`, Tailscale
only) on top of Nomad. **Agents only enqueue; the hub picks the laptop** with the earliest
estimated finish = queue wait + moving missing data/deps + run time there (learned per job
kind and laptop, scaled by benchmark speed, slowed by load Nomad can't see). Nomad then
runs and isolates the job. Use it for queues of independent jobs that should survive your
session; use `lb.shard` (SSH) for interactive fan-out where you want results back now.

```bash
cd ~/random_stuff/load_balancer     # token: ~/.config/lb/nomad.token (picked up automatically)
python3 -m lb.submit -n mytests --kind myproj-vitest --est 300 --cpu 2000 --mem 4096 \
    --needs myproj-node_modules@<lockfile-hash>:1.2G \
    -- bash -c 'cd ~/work/myproj && npx vitest run --shard=3/8'
python3 -m lb.sched wait <id>      # blocks; prints exit code + stdout tail (exit code = job's)
python3 -m lb.sched status         # queue, running, per-laptop load, leases
python3 -m lb.sched show <id>      # JSON: estimates per laptop, attempt_log, why it went where
python3 -m lb.sched cancel <id>
python3 -m lb.sched logs <id> [--stderr] [-f] [--attempt N]   # FULL output; -f streams while running
python3 -m lb.sched edit <id> [--mem MB --cpu N --est S --kind K --group G] [-- new command]  # queued only, keeps id
python3 -m lb.sched move <id> --before <id2>    # (or --after) reorder YOUR queued jobs; don't cancel+resubmit
```
`edit`/`move` act only on your own queued jobs (owner as lb.submit works it out, or
`--owner`); same-priority jobs run oldest first, and `move` changes that place.

**Claude work for later (burn queue):** tasks that can wait for spare weekly usage go in
`python3 -m lb.burn add "full task description" --dir ~/repo` (the folder must exist on
**deb**: the runner there starts Opus-plans/Sonnet-does agents in a git worktree late in
the week, only in usage Fred isn't using). `python3 -m lb.burn list` shows the queue.

Your own code: `--push DIR` sends a small folder (<=600 KB packed; skips .git,
node_modules, venvs) inside the job; the command runs in a fresh copy of it on whichever
laptop, deleted afterwards, so **print results to stdout** and read them with `logs`:
```bash
python3 -m lb.submit --push ./sim --cpu 2000 --est 120 --group sweep1 -- python3 run.py --L 300
```

Host-specific bug or repro: `--node LAPTOP` runs only there (it waits for that laptop;
`status` says why). Use it for debugging only: normal work should let the scheduler choose.

Timing-sensitive work (perf budgets, benchmarks): `--perf`. possum, dingo, numbat and
koala are hybrid (4 fast P-core threads + slow E-cores); `--perf` pins the job to the
P-core threads there (ask `--cpu 4000` or less). stderr's first line says where it ran.

GPU work: `--gpu` (deb's RTX 4070, 8 GB): one GPU job at a time, placed only while no
one else's CUDA process is on the GPU, never paused for keyboard use, requeued
(no attempt used) when Fred's own GPU work starts. Make it resume from checkpoints.

Batches: give every piece the same `--group NAME`, then
`lb.sched wait --group NAME --json` (one JSON line per job as it ends: id, state, exit,
node, run_s, attempts), `status --group NAME`, `cancel --group NAME`.
`status --owner X --kind Y --limit N` filters; `lb.sched kinds [--kind Y]` shows learned
run times per laptop.
- **Name every job so Fred can read the queue: `-n PROJECT-TASK-PART`.** Say which project, what it
  does, and which piece: `relift-check-structs-2of8`, `hbc2js-hunt-loops-3of30`, `lb-replay-24dec-2of4`.
  Spell words out. No private abbreviations (`plc`, `sad`, `t1`), bare `bash` or `python3`, raw
  timestamps or commit hashes. Pieces are `2of8`, not just `2`. Always set `--group` for a batch.
  `--kind` is `PROJECT-TASK` with no piece number, round or date, or nothing is learned from
  earlier runs. `lb.submit` prints a `naming:` hint when a name is unclear: fix it from the next job on.
- `--kind`: name the *sort* of work consistently (e.g. `hbc2js-tests`), so run times are
  learned; `--est` seconds on an average laptop for a new kind. `--wait` on submit =
  submit + wait.
- **Priority: leave it at the default (0).** Only set `--priority` (1..100, higher first)
  when Fred has said this work is important or urgent; never raise it on your own
  judgement. Priority beats fair share.
- **Fair share:** within a priority, the owner who has used least CPU recently (decaying,
  half-life 1 h) goes first, so a light user isn't stuck behind a heavy batch. Owner =
  `--owner`, else `$LB_OWNER`, else the git repo you submit from, else the hostname. Keep
  it stable per project (e.g. `hbc2js`).
- `--needs KEY:BYTES` (repeatable): a dependency the job uses (node_modules, venv, model,
  built VM), keyed by content hash. Laptops that already hold KEY skip the transfer, so the
  job goes where its data is. `-i PATH` for git-annex inputs works the same way.
- `--cpu` is cores x 1000 (`--cpu 4000` = 4 cores, on any laptop), `--mem` MB: ask for
  what you need. **The job is capped at the cores it asked for** (systemd CPUQuota), so
  `make -j$(nproc)` or a 14-process pool just runs slower instead of starving other jobs.
  Ask for more cores, or pass `--no-cpu-limit` to let it use whatever is free (fine: all
  agents here are Fred's, so heavy use is OK, just say so with the flag).
- Jobs run as `fred` in `~/work` (or `~/lb-data` with `-i`). The words after `--` are
  run as a command, not parsed by a shell: for `;`, `&&`, pipes, `cd`, redirects or
  `$VARS`, wrap it: `-- bash -c 'cd ~/work/x && make | tail'`.
- **Installed on every compute laptop** (setup/libs.yml): gcc/clang/cmake/ninja, Go,
  Rust (`~/.cargo/bin`), Java 17, Node 22 + pnpm, ffmpeg, ImageMagick, tesseract, pandoc,
  GNU parallel, and a shared Python venv first on a job's PATH: numpy, scipy, pandas,
  polars, scikit-learn, numba, **torch (CPU)**, transformers, faster-whisper,
  onnxruntime, ultralytics, OpenCV, librosa, pymavlink, Flask, SQLAlchemy, Playwright, ...
  No GPU on the laptops. Anything else: install it in the job (`uv pip install` into a
  venv in your work dir) or bring it with `--push`.
- **Retries:** a non-zero exit is the job's own result and is **not** retried (a failing
  test is an answer). Only infrastructure failures are retried once elsewhere: laptop or
  allocation lost, no exit code, killed by a signal (129..159, e.g. 137 OOM).
  `--retries N` opts into re-running non-zero exits. **Exit 75** means "this laptop can't
  run me" (missing setup): rescheduled elsewhere, never back there, no attempt used. A
  job must bring its own setup or exit 75; nobody installs `--needs` deps for you.
- The hub keeps every job's full stdout/stderr for 24 h (50 MB each) and purges its own
  finished Nomad jobs; you don't need to.
- `--direct` sends straight to Nomad (spread placement), bypassing the queue: only if the
  scheduler is down. Then purge your own job after (`DELETE /v1/job/<id>?purge=true`).
- The agent token can submit/read/stop jobs only. Never look for or use the management
  token on wombat. Never stop or purge jobs you didn't submit.

### The Mac and deb: idle-only, may preempt

Fred's two daily laptops are Nomad clients too, but **lb-sched only uses them while Fred
has been away from the keyboard/mouse for 10 minutes** (and on AC, RAM/disk free, and for
deb only while its GPU is idle: his ML training always wins). Their watcher (`lb.idle`)
**pauses** your job (SIGSTOP) the moment he comes back, resumes it when he leaves again,
and **preempts** it if his use gets heavy or the pause passes 30 min: the job goes back in
the queue and runs elsewhere from the start, without counting as a failed attempt
(`lb.sched show <id>` has `preempted` and the reason in `error`). So:
- Jobs there may be paused or restarted: make them **restartable** (idempotent outputs,
  checkpoints) and don't rely on wall-clock timeouts inside the job.
- **Opt-in only: jobs go to the Mac or deb only with `--daily`** (they lack the compute
  laptops' setup). For the Mac also `--os darwin` (Mac only) or `--os any` (Mac or Linux), only if the command really works
  on macOS arm64 (BSD tools, `/bin/bash` 3.2, Homebrew in `/opt/homebrew/bin`; no
  `nproc`/`systemd-run`/`free`). `--arch arm64|amd64|any` too. Mac jobs have no hard CPU
  cap; they run `nice 10` at utility QoS. Needed for Xcode/iOS/Apple-silicon work.
- deb takes `--daily` Linux jobs when idle (niced, CPU-capped like the rest), ranked a
  little behind the compute laptops on a tie. `--gpu` jobs can't go there.
- `python3 -m lb.sched status` lists them last: `DAILY IDLE` (in the pool), `ACTIVE`,
  `PAUSED`, `BLOCKED` (GPU busy, battery, low RAM/disk), `PREEMPTING`, `NO-REPORT`.
- Never lease them (refused), never fake their idle state, never touch their processes.

**Working on deb (or the Mac) yourself over SSH?** Reserve it first, so no new cluster jobs
land while you use it (running ones finish), then release it:
`python3 -m lb.sched reserve deb --hours 3 --note "speed-asr eval by hand"` ...
`python3 -m lb.sched release deb`. It ends by itself after --hours (max 72). Don't stop
lb-idle to get the same effect: that hides deb from the dashboard and nothing restarts it.

### See what the cluster is doing (read-only, no token)

One curl, or the `lb-cluster` MCP server (already added to Claude Code on the Mac
and deb: tools `cluster_overview`, `node_processes`, `node_disk`, `list_jobs`,
`job_detail`, `job_logs`, `load_history`):

```sh
curl -s http://100.79.119.47:7490/cluster                         # every machine: load, memory, disk, temp, jobs, top processes
curl -s "http://100.79.119.47:7490/cluster/procs?node=possum&sort=mem"   # top processes, tagged with their lb job
curl -s "http://100.79.119.47:7490/cluster/disk?node=emu"           # free space + folders >= 50 MB
curl -s "http://100.79.119.47:7490/load/history?hours=24"           # real vs booked CPU/memory, 1-min samples, 90 days
```

Booking: the scheduler books each kind's measured peak + 25% (once it has 3 runs),
not an oversized `--mem`, so more jobs fit; `--mem` stays the job's hard limit. Don't
inflate `--mem` to keep a laptop quiet: for timing/benchmark runs use `--exclusive`
(waits for an empty laptop and has it to itself).

`--mem` can be left out once a kind (`--kind`, default the job name) has run 3 times:
the scheduler books its recent peak + 25% (every job's peak is measured and shown in
`lb.sched show`), and `lb.submit` prints a note when a given `--mem` is far off.

Memory: a job that outgrows its `--mem` is killed with a clear message (exit 137) and
not retried. On laptops with CRIU (possum for now) it is instead frozen to disk and
resumed on the same laptop with more memory, from where it stopped.

### Fleet upkeep (from the Mac, in ~/random_stuff/load_balancer)

- `python3 -m lb.doctor` checks every laptop's setup (services, watchdog, Wi-Fi, CRIU,
  FEA tools, venv, apt, disk, clock); `--fix` re-runs the playbooks for what failed. It
  also runs every 30 min on wombat; problems show on the dashboard cards and in
  `/cluster` as `setup_problems`.
- `python3 -m lb.rollreboot` reboots laptops with pending updates one at a time:
  drain (no job killed), reboot, doctor, back into the pool.
- `python3 -m lb.sched forgive <laptop>` after fixing a laptop's setup: jobs that
  exited 75 there may try it again (marks also lapse after 6 h or a reboot).

### The family NAS (gaffeynas)

On the home network at **10.0.1.43** (UniFi "home" network, NAS LAN 2 port): every
laptop uses it directly, `smb://10.0.1.43/` (shares `GaffeyShared`, `Backup`), DSM
`https://10.0.1.43:5001`. Away from home (deb, the Mac) use dingo's Tailscale relay
`100.66.184.53` (same ports). On deb use
`~/bin/rclone` remote `gaffeynas:` (points at the relay) (login saved there). The login is NOT on the
laptops: never copy it there. GaffeyShared holds family documents: read-only unless
Fred asked for a write.

### Claude usage: check before big runs

`curl -s http://100.79.119.47:7490/u` gives one line (~25 tokens), e.g.
`5h 28% (resets 4.3h) | week 26% (resets 105h) | 5h full in 110m at 39%/h | no new agents; keep work small`.
Run it before launching agents or a large batch, and now and then in long work. If it says
STOP or "no new agents", finish what you have, small, and launch nothing more.

### Memory: measure, don't guess (closed loop)

Guessed `--mem` is the cluster's biggest waste and its main cause of kills. Measured
history (Dec 2026): hbc2js tests booked 5.3 GB for a 1.4 GB average peak (but one
peaked at 11 GB); speed-asr evals booked 9 GB for 4.4 GB, and grids booked *less* than
they used; flexure runs booked 3-7 GB and peaked at 14 GB, failing 2-3 times per kind.
So do it this way, every time:

1. **Same command as before, same `--kind`?** Leave out `--mem`: after 3 runs the
   scheduler books the kind's measured peak +25% itself (`lb.submit` prints the note).
   See it with `python3 -m lb.sched kinds --kind <kind>`.
2. **Name kinds by command family, not by parameters.** `--kind flex-h17` with the
   variant in `-n flex-h17-tpu-mr30`, never one kind per parameter set (each would need
   its own 3 runs, and none would ever learn).
3. **New command: run a pilot first.** Submit it with a *padded* guess (2-3x your
   estimate, under ~14 GB), on a small input if the full run is slow (> ~10 min).
   `lb.sched wait` ends with a **report card**:
   ```
   report card: memory: booked 3000 MB, peak 390 MB | time: estimated 30s, took 8s
     !! MEMORY OVER-BOOKED 8x: ... Next time --mem 615
   ```
   Read it. It is the measurement; your guess was only the starting point.
4. **Different input size: use how it scales, not a new guess.** Run two quick pilots
   at two sizes (n and 2n), fit `peak = fixed + per_unit x size`, and predict the real
   run. Tested live: pilots at n=10 and n=20 peaked at 390 and 774 MB, predicting
   2310 MB for n=60. It measured 2307 MB. Book prediction x 1.25 + 128 MB.
   The size is whatever drives memory: rows, files, model size, batch size x sequence
   length, or **workers** (`$LB_CPUS` processes, each with its own copy).
5. **Act on every report card.** `!! UNDER-BOOKED` means raise `--mem` before the next
   run. `!! OVER-BOOKED` means lower it (the idle GB blocked other jobs).
   `!! TOO BIG FOR ANY LAPTOP` (past ~14.5 GB) means split the work or use fewer
   workers. Many jobs: `lb.sched wait --group G --json` carries the card per job
   (`card.next` has the flags to use).
6. **Locally, for a first idea:** `/usr/bin/time -v cmd` on Linux ("Maximum resident set
   size", KB) or `/usr/bin/time -l cmd` on the Mac (bytes). It measures one process
   tree, the same as the scheduler does.

### Size worker pools from `$LB_CPUS`, never `nproc` / `os.cpus()`

Every job gets `LB_CPUS` (cores booked with `--cpu`, rounded up) and `LB_MEM_MB`
(its `--mem`). `nproc`, `os.cpus()` and `multiprocessing.cpu_count()` report the
whole laptop (12-16), and the CPU quota is invisible to them, so a pool sized from
them overshoots `--mem` and the job is killed by its memory limit (exit 137, or 143 when
systemd stops the scope). Node: `Number(process.env.LB_CPUS) || os.availableParallelism()`.
`OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS` and `MKL_NUM_THREADS` default to `$LB_CPUS`.

## When you need a whole machine: leases

For work that needs root or system changes (kernel modules, system packages, services,
Docker daemons, sysctl, reboots), lease a laptop instead of using shared jobs:

```bash
python3 -m lb.sched lease numbat --for 6h --reason "build custom kernel for X"   # owner = your session name via --owner
python3 -m lb.sched lease --extend numbat --for 4h        # every lease has an expiry (max 7d per grant)
python3 -m lb.sched lease --release numbat --state clean   # say what you left: clean | dirty | wipe
```
- The hub drains it (running jobs get up to 1 h), then it's yours: `ssh numbat`, sudo
  without a password. A baseline snapshot is taken at the start.
- **Say honestly what you left**: `clean` (nothing system-wide changed), `dirty` (packages
  or config the setup plays can redo), `wipe` (kernel, sources, users, anything odd). If
  you say nothing, a diff against the baseline (and maybe a small Claude check) decides.
- **Log in with the command `lease` prints** (`ssh -F ~/.config/lb/lease-keys/NAME.conf NAME`; `scp -F` and
  `rsync -e "ssh -F ..."` too). It uses a key made for that lease only. Releasing removes the key and ends its
  logins, and the laptop refuses it after the lease's end time. Don't use plain `ssh NAME` on a laptop you
  leased: that is Fred's own key. `lease --extend` keeps the same key working longer.
- After release the scheduler checks the laptop and puts it back in the pool by itself, usually within
  5 minutes. Nothing of yours is deleted: folders you changed in ~/work are marked `.lb-held` (not after
  `--state clean`). Delete that file when you no longer need the folder. To carry on, lease it again.
- wombat runs Nomad and lb-sched: lease it only if nothing else will do, and never stop or
  reconfigure Nomad, lb-sched or Tailscale there or reboot it.
- Don't lease to get "more CPU": shared jobs do that. Lease only for root/system work.
- `lb.shard` leaves leased and dirty laptops out of its default host list; don't SSH work
  onto a laptop someone else has leased (`python3 -m lb.sched status` shows leases).
