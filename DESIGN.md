# Load balancer: design

Goal: give agents on the home network more compute, by spreading jobs over
several laptops (this Mac, deb, and 1–3 more).

## Requirements

1. **Scheduler.** Jobs (shell commands, often Claude Code agents) go to
   whichever laptop is best placed to run them.
2. **Central file catalogue.** One record of which laptop holds which files,
   kept on the hub machine.
3. **Data has mass.** Prefer running a job where its data already is. Copy
   only what is missing, and only from the nearest copy.
4. **Battery rule.** A daily-use laptop on battery runs nothing, except jobs
   that were started from that same laptop. If it is unplugged mid-job, jobs
   from other laptops move elsewhere.
5. **Claude account failover.** Several Claude accounts. When one hits its
   usage limit, the next one takes over automatically.

## Machines today (2026-12-21)

The Mac and deb are **both daily laptops**: the battery rule applies to both.
deb also hosts the hub (Nomad server, ledger, metrics, annex hub repo)
because it is usually at home and plugged in. The hub's services are small and
keep running on battery; the battery rule limits jobs, not the hub. If the
hub sleeps, running jobs carry on but nothing new is scheduled. When the first
dedicated compute laptop arrives, it becomes the hub (always on, lid ignored).

## Stack: off-the-shelf parts, thin glue

| Need | Part | Why |
|---|---|---|
| Scheduler | **HashiCorp Nomad** | One binary, runs on macOS and Linux, runs plain commands (`raw_exec`), has soft placement preferences (`affinity`) and live per-node tags (`node meta`). Free for personal use. |
| File catalogue + moving data | **git-annex** | Built for exactly this: tracks which machine has each file (`git annex whereis`), copies on demand (`git annex get`), picks the cheapest source (`annex-cost`). deb holds the hub repo. |
| Network | **Tailscale** (already set up) | Every laptop can reach every other by name. |
| Claude accounts | **`CLAUDE_CONFIG_DIR`** per account + small wrapper | Each account is logged in under its own config folder. The wrapper switches folder when a limit message appears. |

Custom code is only the glue between them:

- `lb-power` — runs on each compute laptop, watches AC/battery, sets Nomad tags.
- `lb-idle` — on the daily laptops (Mac, deb): jobs only while the user is away;
  pauses them on return, requeues them elsewhere if the use gets heavy.
- `lb-submit` — queues a job on `lb-sched` (or, with `--direct`, wraps
  `nomad job run`, adding the battery rule and data-gravity affinities).
- `lb-sched` — the hub's queue: earliest-finish placement onto Nomad, learned
  run times, whole-laptop leases (see "Placement: earliest finish time").
- `lb-claude` — runs `claude` with account failover.

## How each requirement is met

### Battery rule (Nomad node meta + a regexp constraint)

`lb-power` sets a tag on its own node:

- on AC: `accepts = "any"`
- on battery: `accepts = "<this node's name>"`

`lb-submit` adds this to every job, with `ORIGIN` = the laptop it was
submitted from:

```hcl
constraint {
  attribute = "${meta.accepts}"
  operator  = "regexp"
  value     = "^(any|ORIGIN)$"
}
```

So a laptop on battery only matches its own jobs. When power drops,
`lb-power` also stops any running job from another laptop
(`nomad alloc stop`), and Nomad reschedules it elsewhere.

### Data gravity (git-annex + Nomad affinity)

A job lists its input files. `lb-submit` asks git-annex which nodes already
hold each one, and adds an `affinity` per node, weighted by how many bytes it
already has. Nomad then prefers those nodes but can still pick another one if
they are busy or ineligible. At job start, `git annex get` fetches only the
missing files, from the cheapest copy. Outputs are `git annex add`-ed where
they were made and stay there until something needs them.

Since lb-sched: the hub turns the same whereis data into transfer time inside
its finish-time estimate and pins the job; the affinities are only used by
`lb-submit --direct`.

### Claude failover

Accounts live in `~/.config/lb/accounts.toml` (name + config dir).
`lb-claude` runs `claude` with the first account not cooling down. If the
output says the usage limit was hit, it records the reset time and retries on
the next account. For resumed sessions it copies the session transcript into
the next account's folder first.

## Usage tracking and coordination

Requirement 6: one central view of token use across every laptop, session
and account, and one place that decides who may start an agent.

Today `~/usage-coord/` does the deciding with shared files and a `mkdir`
lock. That works only on this Mac, and a crashed session's claim stays
forever. It moves to deb as a small network service.

### Tracking (off the shelf)

| Need | Part |
|---|---|
| Live token counts | **Claude Code's built-in OpenTelemetry export** (`CLAUDE_CODE_ENABLE_TELEMETRY=1`). Every session, on every laptop, sends token and cost metrics, tagged with machine, account and project via `OTEL_RESOURCE_ATTRIBUTES`. |
| Store | **VictoriaMetrics** on deb: one binary, accepts OTLP directly, Prometheus-compatible queries. |
| Dashboard | **Grafana** on deb: burn rate per account, machine and project. |
| History before this existed | **ccusage** reads the local session logs on each laptop. |
| The real limit % | The plan's `/usage` screen, read per account (the hub's `read-usage.sh` approach, run on deb with each account's `CLAUDE_CONFIG_DIR`). |

The limit % is the truth but slow to read (about 60 s, every 30 min). Token
counts are live but are not the limit. The ledger joins them: it learns
"tokens per 1%" for each account from past readings, and estimates the
current % between readings.

### Coordination (small custom service: the ledger)

A small HTTP service with SQLite on deb, next to the Nomad server. It
replaces `claims.json`:

- **Slots are leases.** Before starting an agent, a session asks the ledger
  for a slot and gets back yes/no plus which account to use. The session
  renews the lease every minute. If it crashes, the lease expires and the
  slot frees itself.
- **Pool size** uses the hub's protocol: enough agents to use the headroom
  by the window's reset, no new agents above 90%, stop above 97%. Fred's
  interactive use comes first.
- **Fair share** between active projects, with requests logged.
- **Account choice and failover are the same decision.** `lb-claude` asks
  the ledger for an account, and the ledger skips accounts that are cooling
  down or close to their limit.
- **Times from deb.** The ledger uses its own clock only, because laptop
  clocks drift (this Mac was 3 h slow on 2026-12-21).

The `~/usage-coord` peers move over by swapping their file edits for calls to
`lb-slot acquire|renew|release`.

## Known risks

- **deb's disk is 100% full** (8.5 GB free of 937 GB, 2026-12-21). The hub
  annex needs space; git-annex can be told to keep a minimum free
  (`annex.diskreserve`).
- **Account terms.** Check Anthropic's terms for your plan before pooling
  several subscription accounts to get past usage limits. API keys are the
  clear-cut option, and LiteLLM can fail over between keys off the shelf.
- Nomad's `raw_exec` runs commands with no sandbox. Keep the Nomad API on the
  tailnet only, with ACLs on.

## Machines: specs and operating systems

**Specs are mostly automatic.** Each Nomad client detects its CPU cores,
RAM, disk, OS and architecture, and with the NVIDIA device plugin its GPU
and VRAM. Jobs state what they need (`resources`, `constraint`,
`device "nvidia/gpu"`), and Nomad only places them on machines that fit.
`NODES.md` keeps the human-readable list: model, specs, role (always-on or
daily), OS, and what each machine is good for.

**OS choice:**

- **Dedicated compute laptops: Ubuntu 24.04 LTS**, the same as deb. One
  setup script fits them all. Linux runs headless with the lid shut, stays
  out of sleep reliably, runs CUDA and Docker natively (Docker gives jobs a
  sandbox), and has git-annex and Nomad as first-class packages.
- **Daily laptops keep their own OS.** The battery rule protects them.
- **Variety only where a job needs it:**
  - macOS for Xcode/iOS builds (e.g. LibationMobile) and Apple-silicon
    work. Fred's Mac covers that.
  - Windows only if a job truly needs it. It is the weakest node: git-annex
    and power handling are poor there, and WSL2 is usually enough.

## Reboots and health (decided 2026-12-21)

- Compute laptops reboot weekly (staggered, e.g. Sun 04:00 / 04:30 / ...), never all at
  once. deb and the Mac never reboot on their own; their health problems go to the dashboard.
- **Ask, don't kill.** A due reboot drains the node (no new jobs), then asks every running
  agent: "reboot pending: checkpoint and say ready, or say not now and why". Ready = it
  saves/commits, exits, and its job is requeued elsewhere. Not now = re-ask in 1 h.
- Override: after 24 h of "not now", or when the health check finds the node truly stuck
  (D-state processes > 1 h, disk full, Tailscale or Nomad down), the reboot goes ahead.
- Health check every 5 min on every node; on compute laptops it drains + reboots, on daily
  machines it only alerts. Motivating case: deb's USB/NTFS stack hung for 2 days.
- Security updates are automatic everywhere; reboots for them wait for the weekly slot.

## Where Claude Code runs

- Installed on every node that runs agent jobs (it's a small CLI).
- Account logins live only on the masters (deb, Mac). Compute laptops get short-lived
  credentials per job, not a standing copy, so a lost laptop leaks no logins.
- Orchestrators run only on the masters.

## Self-healing compute laptops (Fred, 2026-12-21)

Goal: anyone (e.g. Fred's dad) can fix a compute laptop by power-cycling it.
- Each compute laptop keeps a small USB stick plugged in, first in boot order.
- The stick's GRUB counts boots in a writable grubenv on the stick, then chainloads the
  internal disk. The installed OS clears the counter once healthy (online, Tailscale up,
  ~10 min uptime). Counter reaches 3 => unattended reinstall (no "yes" prompt).
  No bootable OS on the disk => reinstall at once.
- Identity survives reinstall: hostname from a serial-number -> name map, so wombat comes
  back as wombat; first boot pulls its setup (ansible-pull or hub-run playbook).
- Needs a reusable, pre-approved Tailscale auth key tagged tag:compute; the hub removes
  the stale old node entry after a rebuild.
- Compute laptops are stateless: durable data lives on the NAS, deb or the Mac (git-annex
  copies there); agents push results back as they go. A rebuild loses only scratch.
- Dad's instructions: hold power until off, turn on; if still broken after 3 tries, leave
  it 20 minutes.
- Also bake into the stick: clear Intel RST/IMSM RAID tags (wombat), and restart
  netplan-wpa-* once wpa_supplicant exists (possum's 203/EXEC race).

## Placement: earliest finish time (Fred, 2026-12-21; built 2026-12-21)

Agents only enqueue jobs on the hub; they never pick machines. For each queued job the
hub estimates, per eligible node (battery rule, RAM, GPU constraints first):

    finish = queue_wait(node) + transfer(missing_bytes(job, node) / bandwidth(src -> node))
             + run_time(job, node)

and pins the job to the minimum (Nomad constraint on node name); Nomad still runs,
isolates and enforces the battery rule. Classic HEFT-style list scheduling. Example:
300 GB of deps cached on wombat at 100 MB/s means ~50 min of transfer, so wombat
(40 min run) beats possum (15 min run).

### How it works now: `lb-sched` (lb/sched.py) on wombat

- **Service.** `python3 -m lb.sched serve`, systemd unit `lb-sched` on the Nomad server
  laptop (wombat), user `lb-sched`, code in /opt/lb, state in /var/lib/lb-sched/sched.db
  (SQLite: jobs, history, runs, cache catalogue, leases) and lease baselines in
  /var/lib/lb-sched/leases/. HTTP on wombat's Tailscale IP, port 7490. Deployed by
  `setup/sched.yml`. Its Nomad token (policy `lb-sched`: default-namespace write, node
  write for lease drains) is made on wombat by that play and readable only by the service.
- **Auth.** Every API call sends a Nomad ACL token in `X-Nomad-Token`; the hub checks it
  with Nomad (`/v1/acl/token/self`, cached a minute by hash). No new secrets.
- **API.** `POST /jobs`, `GET /jobs[?state=queued,running|all]`, `GET /jobs/<id>`
  (estimates per laptop, stdout/stderr tails once finished, live log URLs while running),
  `DELETE /jobs/<id>`, `GET /nodes`, `GET /history`, `GET /health` (no auth), plus the
  lease endpoints below.
- **Loop (every 5 s).** (1) Track dispatched jobs through Nomad. Complete: record the real
  run time (task StartedAt..FinishedAt) in `runs` and the EWMA `history` for
  (kind, laptop), mark the laptop as holding the job's `needs` keys in `cache`, keep the
  output tails, purge the Nomad job. Failed: retry once on a different laptop, then mark
  failed with the stderr tail. Stopped by Nomad (drain, lost node): requeue without using
  up an attempt. Sent but never placed in 3 min: requeue elsewhere. (2) Build the laptops
  from Nomad: free CPU/RAM = node resources - reserved - live allocs (any job, ours or
  not), and `idle_frac` from `/v1/client/stats` minus what Nomad allocs account for, i.e.
  load Nomad can't see (SSH jobs, other agents). (3) `plan()`: highest priority first,
  then oldest; each job goes to its earliest finish. If that laptop is busy the job waits
  for it and books the slot, and later jobs may use the laptop only if they finish before
  the booking or fit beside it (backfill). (4) Dispatch: `lb.submit.build_job` + a
  `${node.unique.name}` constraint, no Nomad restarts/reschedules (a retry should go to a
  different laptop, which only the hub can do). Nomad job IDs start `lbs-`; the hub only
  ever purges those.
- **Run-time estimate.** Own history for (kind, laptop) > other laptops' history for the
  kind, scaled by speed > the job's `--est` hint scaled by speed > 10 min default. Then
  slowed down if the laptop's free cores (after outside load) are fewer than the job's
  (at most 4x). History learns wall time, minus the estimated transfer when that is
  plausible (under half the wall time), EWMA weight 0.3.
- **CPU in cores.** Nomad's MHz per core differ a lot (emu 2375, possum 1271, wombat
  1000), so the hub counts CPU in core units (`--cpu 1000` = one real core anywhere) and
  converts to the chosen laptop's MHz when it sends the job to Nomad.
- **Speeds.** `bench/bench.sh` on each laptop writes `bench/results-<date>/<host>.txt`;
  `load_speeds` takes each laptop's newest finished run (sustained all-core per core
  blended with single-core), fleet median = 1.0. Copied to the hub on deploy.
- **Data.** Inputs (`-i`, git-annex) count where git-annex says they are; `--needs
  KEY:BYTES` keys count where the cache catalogue says they are (set after a job with that
  key finishes on a laptop). Bandwidth is a flat 30 MB/s for now.
- **Clients.** `lb.submit` enqueues by default (`--kind --est --priority --needs --wait`;
  `--direct` = old raw Nomad submit). `python3 -m lb.sched status | wait ID | show ID |
  cancel ID`.

- **Memory booked** (`mem_fit`): the highest peak of a kind's last 10 runs (or its name family's
  last 30) + 25 % + 128 MB, never over `--mem`; fewer than 3 runs: the full `--mem`. Tighter (9 in 10
  runs + 15 %: `MEM_FIT_SHARE, MEM_FIT_MARGIN = 0.9, 1.15`) is off: replaying 26-28 Dec, it saved no
  waiting once released laptops came back at once, and tripled out-of-memory retries. Only the
  booking shrinks: a job may still use its whole `--mem`. Killed over `--mem`: run again once with
  double, all of it booked. Killed because the laptop ran short: again with its full `--mem` booked.
- **Cached files** (`--needs` labels): lb.janitor looks daily, by name, whether the files it has
  seen are still there and tells the hub which are gone; a label unused for 14 days is forgotten.

Not yet: learned bandwidth per src->dst pair (the `runs` table has what's needed),
moving a queued job's data ahead of time, nightly backup of sched.db (it's small: copy it
to the NAS with `sqlite3 .backup` once it matters).

### Daily laptops: idle-only workers (Fred, 2026-12-21)

The Mac (freds-macbook-pro, macOS arm64, M5) and deb (Ubuntu, i9-14900HX, RTX 4070,
Fred's ML box) are Nomad clients of wombat with `meta.role = daily`. They take jobs only
while Fred has been away from the keyboard/mouse for 10 minutes; otherwise they are just
more nodes with speeds.

- **Nomad side.** `meta.accepts = "idle-only"`: no ordinary job's battery constraint
  (`^(any|<origin>)$`) matches it, so `--direct` jobs and old code never land there.
  lb-sched drops that constraint only for jobs it pins to a daily node. Nomad reserves
  2 cores and 8 GB there. deb: Nomad from apt (pinned to the server's version), run as
  fred, niced. The Mac: the official darwin_arm64 binary in `~/.local/bin/nomad`, config
  `~/.config/lb/nomad/`, data `~/.local/share/lb/nomad/`, launchd agent `lb.nomad`; no
  sudo, no Homebrew. Both from `setup/nomad.yml`.
- **Idle watcher `lb.idle`** (lb/idle.py; launchd agent `lb.idle` on the Mac, systemd user
  service `lb-idle` on deb) polls every 2 s and reports to lb-sched (`POST /daily/<node>`)
  every 10 s and on change. Idle time: Mac `ioreg` HIDIdleTime; Linux Mutter's IdleMonitor
  over D-Bus when GNOME runs, else logind IdleHint of the seat0 session (the login screen,
  as deb usually sits), and the newest keypress on the user's terminals (/dev/pts atime,
  i.e. typing over SSH). No report for 45 s = out of the pool.
- **States.** `idle` (away >= 10 min, on AC, RAM/disk/GPU fine: in the pool) ·
  `active` (user there, no jobs) · `blocked` (battery, low RAM/disk, GPU busy) ·
  `paused` · `preempting`. On return the watcher SIGSTOPs every process of every lbs- job
  there at once (found from Nomad's allocs: descendants of each alloc's executor, plus on
  Linux any process carrying its NOMAD_ALLOC_ID; never Nomad itself, never anything else).
  Light use: stay paused, SIGCONT once away 10 min again. Heavy use (busy CPU >= 40% of all
  cores for 30 s, free RAM or disk under 4 GB, a CUDA process that isn't ours, battery) or
  paused 30 min: `POST /daily/<node>/preempt`; lb-sched requeues the jobs WITHOUT using up
  an attempt (`preempted` count on the job, `error` says why, a `runs` row with no exit
  code), purges the Nomad jobs and takes the laptop out of the pool, so the job goes
  elsewhere; the watcher then TERM/CONT/KILLs anything left. The laptop returns to the
  pool when the watcher says idle again (the job isn't barred from it for good).
- **Thresholds** in `~/.config/lb/idle.json` (keys and defaults: `lb.idle.DEFAULTS`:
  idle_after_s 600, poll_s 2, report_s 10, heavy_cpu_pct 40, heavy_for_s 30,
  min_free_mem_gb 4, min_free_disk_gb 4, max_pause_s 1800, gpu_busy_pct 10, require_ac
  true, bench_s 60). Free RAM on macOS = kern.memorystatus_level (what memory_pressure
  prints) of hw.memsize; vm_stat's free+inactive undercounts.
- **Testing without leaving the desk:** `~/.config/lb/idle-fake.json`, e.g.
  `{"idle_s": 900}` (away), `{"idle_s": 0, "cpu_pct": 5}` (back, light),
  `{"idle_s": 0, "cpu_pct": 95}` (heavy). Its keys override what is measured; reports
  say "(fake)". Delete it afterwards.
- **deb's extra rules.** Never while its GPU is busy (any CUDA process not ours, or
  utilisation >= 10%): Fred's training wins. >= 4 GB RAM and disk free. Only lbs-
  processes are signalled. Placement: `DAILY_BIAS_S` = 60 s added when ranking, so a
  compute laptop wins a near tie. `--gpu` jobs still can't go there (no Nomad NVIDIA
  plugin on deb).
- **The Mac: opt-in only.** Jobs default to `--os linux`; only `--os darwin` or
  `--os any` jobs may go there (`--arch arm64|amd64|any` too). The scheduler reads Nomad's
  `kernel.name` and `cpu.arch`; build_job adds a `${attr.kernel.name}` constraint. No
  systemd, so no hard CPU cap: jobs run `nice -n 10 taskpolicy -c utility`
  (`~/.config/lb/job-qos` = `background` keeps them on the efficiency cores only), and
  `caffeinate -i` holds off idle sleep while they run. deb's jobs are niced 10 too
  (`~/.config/lb/job-nice`), on top of the usual CPUQuota cap.
- **Speeds.** Benchmarked only while idle, by the watcher itself: the first time it is
  idle with no jobs, `bench/bench.sh 60` (60 s sustained, not 300; macOS uses Homebrew's
  OpenSSL 3), killed if Fred comes back, uploaded to lb-sched (`POST /bench/<node>`,
  stored in /var/lib/lb-sched/bench/results-idle/, read after the repo's runs). Until then
  `bench/estimated.txt` guesses 1.6 for both.
- **Leases:** daily laptops can't be leased. `lb.shard` (SSH) never uses them by default.
- `python3 -m lb.sched status` lists them last with `DAILY IDLE|ACTIVE|PAUSED|BLOCKED|
  PREEMPTING|NO-REPORT: reason`; `GET /nodes` has `role`, `os`, `arch`, `in_pool`, `daily`.

### Whole-laptop leases (Fred, 2026-12-21)

Sometimes an agent needs a laptop to itself: sudo, packages, services, system config,
things that may break other work. Any laptop can be leased, no cap. wombat too, with a
loud warning recorded in the lease: never stop or reconfigure Nomad, lb-sched or
Tailscale there, or the cluster stops scheduling.

    python3 -m lb.sched lease NODE --for 6h --reason "..." [--owner NAME]
    python3 -m lb.sched lease --extend NODE --for 4h
    python3 -m lb.sched lease --release NODE --state clean|dirty|wipe

States: ready -> draining -> leased -> dirty -> restoring -> ready (or needs-reinstall).

- **Lease.** The hub drains the laptop in Nomad (running jobs get 1 h to finish, ours
  that are stopped go back in the queue), sets node meta `lb_lease=<owner>`, and plan()
  skips it. Every lease has an expiry (max 7 days per grant; extend as often as needed).
  The client snapshots a **baseline** over SSH (installed packages, enabled/running
  units, `sysctl -a`, a hash list of /etc, users, crontabs, listening ports, apt sources,
  disk use) and stores it on the hub. START/STOP lines go to ~/usage-coord/log.md.
- **Release or expiry -> back in the pool by itself** (`lb/returns.py`, on the hub). Until
  28 Dec only a person or agent running `lb.sched reclaim` moved a laptop on, and nothing ran it
  after an expiry or a "dirty" release: two laptops stood unused for 41 and 43 h. Now the hub
  sends one check job there through Nomad (about 10 s; no SSH or passwords on the hub). It
  marks what the owner changed in ~/work as held (`.lb-held`; lb.janitor never deletes those;
  the owner removes the file when done), ends the lease's logins, checks health and compares
  the system with the baseline. Then:
  - Safe for jobs (extra packages, services, folders, disk use with 20 GB free, or the owner
    said clean and it is healthy) -> ready, with everything still on it. The owner can lease it
    again and carry on.
  - Other kernel, sysctl, users, login keys, cron, apt sources, removed packages, services off,
    edited /etc, no baseline, unhealthy -> stays out, one alert (pushed once, on the dashboard
    until solved). Looked at again every 10 min, so a fix by hand is enough.
  - Laptop gone, or the hub or a restore cut off halfway -> back to dirty and tried again.
- **Reclaim, for what is left:** `python3 -m lb.sched reclaim` on a master (SSH, Ansible, Claude).
  The owner's word, then the diff, then a small Claude call decide KEEP, RESTORE or WIPE, as in
  lb/lease.py. RESTORE removes added packages (never their data), re-runs `setup/restore.sh`,
  health check -> ready, else needs-reinstall. WIPE: needs-reinstall, with an alert.
- **Unused leases.** A lease with no SSH login and almost no load for 3 h, and over 1 h left,
  gets one warning. The laptop is never taken away early.
- **SSH work too.** `lb.shard` asks lb-sched for leases and leaves leased/dirty laptops
  out of its default host list (it still uses one named with `-H`, with a warning).
- **Health check.** Tailscale up, > 20 GB free on /, no `.service` process over 50% CPU (SSH; agents' SSH sessions and
  `systemd-run --scope` jobs don't count); Nomad
  client ready and a tiny pinned probe job passes (hub). Never reboots.
- **TODO(reinstall).** needs-reinstall laptops wait for a person. The plan: a one-time
  `efibootmgr --bootnext <USB stick>` + reboot, the stick reinstalls (see "Self-healing
  compute laptops"), then onboard again (ONBOARDING.md). Not built.

## Heat limits and battery health (28 Dec 2026)

The laptops live on the charger and ran at 80-96 C under load, which ages batteries.
- **On the laptop** (`lb/heat.py`, service `lb-heat`, unprivileged): holds a target CPU
  temperature by lowering `scaling_max_freq` in small steps (works on the Intel laptops and
  on emu's acpi-cpufreq). Steps down above target+2, back up below target-4. The root part,
  `setup/files/lb-heat-cap`, takes `set 40..100` or `reset` only. systemd resets the cap
  however the service ends. Turbo switches (emu, possum: `setup/boinc.yml`) are not touched.
- **On the hub** (`lb/heathub.py`): mode, targets (with the evidence for them), and a gate:
  a laptop still 3 C over target 3 minutes after its cap reached the floor has a quarter of
  its cores held back from new jobs, then another. Running jobs are never touched, and time
  lost to a cap doesn't count towards a job's limit.
- **Modes**: normal; sprint (90 C), set by Fred or an agent with who and why, at most 2 days a
  grant (renewable). Its end is kept by the hub and by each laptop. The burn skill sets it.
  95 C drops the cap to its floor in both.
- **Learning**: run times are learned at full speed (measured time x estimated speed under
  the cap) and slowed again by the current cap when placing. The same estimate is used both
  ways, so its error mostly cancels while the cap stays similar.
- **Battery health** once a day per machine (`battery_health` table). CPU temperature is only
  a stand-in for battery temperature: none of the Linux laptops has a battery sensor.

## Measurements (28 Dec 2026)

Everything measured, kept for good, in one place that SQL can reach: `http://wombat:7493/`.
- **Collector** (`lb/collect.py`, `lb-collect`, unprivileged): about 90 values every 15 s (the
  slower ones each minute), sent in 5-minute zlib batches of 2-3 KB. With the hub away it
  spools to disk and resends; numbered readings make a resend harmless. SSD wear comes from
  stock `smartctl` run by a root timer. No command lines, process names or Wi-Fi names.
- **Database** (`lb/metricsdb.py`, `lb-metrics`, on wombat, apart from `lb-sched`): SQLite
  with a write-ahead log for the last days and for jobs, runs, leases, alerts and so on
  (copied read-only from `sched.db` every 5 minutes); zstd Parquet files for the rest, joined
  into one checksummed file per month. Moving a day = write the file, read it back, then list
  it and drop the live rows in one transaction. No finished month is ever deleted here.
  `lb-sched` drops its own old load history only once `status.json` says it was copied.
- **Why not** VictoriaMetrics: as small, but no SQL and no joins with jobs. TimescaleDB: does
  both, but is a Postgres server to run on a laptop with 8 GB. DuckDB runs per question and
  then gives its memory back.
- **One rule**: DuckDB opens `live.db` only in a process of its own. It carries its own copy
  of SQLite, and two copies in one process undo each other's file locks; on Linux that
  deleted the live write-ahead log in testing.
- **Questions** (`lb/metricsapi.py`, `lb/metricsql.py`): ready-made reports, or one SELECT, run
  in a child that can write no file, read only the database's folder, and has 20 s and
  300 MB. Also as MCP tools `measurements_report` and `measurements_sql`.
- **Time saved for the Mac** (`lb/macsave.py`, formula at `/docs`): the same jobs played out
  first come, first served on 10 cores and 28 GB. Hours of waiting saved and Mac CPU hours
  avoided are separate numbers.
- **Energy per job** is an estimate: the job's share of CPU time x CPU-package energy.
- **Disk per job** comes from `/proc/<guard>/io`; a job's network use can't be measured
  without root. A job may print `lb: cache hit` or `lb: cache miss` to have it counted.
- **Speed tests**: asked for by the hub, 4 MB, one per half hour at most, both ends idle, each
  pair and disk weekly, internet about daily (200 MB a month at most), only behind the home router.
- **Backup** (`lb/metricsbackup.py`): deb pulls a nightly snapshot, only changed blocks and new
  files, resuming where it stopped, checks every checksum, keeps 14 days and 12 months.
  After 3 days without one, `lb-sched` raises an alert. Restore: `metricsbackup restore`.
- **NAS**: `Store.to_nas(put, get)` is ready for the file gateway (branch `files`), not wired yet.

## Next: self-hosting (Fred, 2026-12-21; after the cluster works)

- Migrate off DigitalOcean onto the compute laptops, served via Cloudflare Tunnel on
  pebnum.com, run as Nomad service jobs, backed up to the NAS: first **lflip-flask**
  (Flip) and the **offline wiki**. Run home + DO side by side for a week, then retire DO.
- Then review paid Cloudflare services for anything cheaper to host at home (check the
  bill first: Workers/Pages/Tunnel are largely free tier and very reliable, so only
  move what actually costs money or needs more RAM/disk).
- Keep in the cloud: email, anything needing 99.9% uptime or survival of a home
  power/internet outage.
- Paid compute markets (Salad, Vast, Golem, Akash): not worth it on CPU laptops at
  ~30c/kWh, and they run strangers' code on the home network. Only conceivable for
  deb's GPU when idle, isolated; check current payouts first.
