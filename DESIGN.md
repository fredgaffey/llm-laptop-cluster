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

- `lb-power` — runs on each laptop, watches AC/battery, sets Nomad tags.
- `lb-submit` — wraps `nomad job run`: adds the battery rule and the
  data-gravity preferences for the job's input files.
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

## Placement: earliest finish time (Fred, 2026-12-21)

Agents only enqueue jobs on the hub; they never pick machines. For each queued job the
hub estimates, per eligible node (battery rule, RAM, GPU constraints first):

    finish = queue_wait(node) + transfer(missing_bytes(job, node) / bandwidth(src -> node))
             + run_time(job, node)

and pins the job to the minimum (Nomad constraint on node name); Nomad still runs,
restarts and enforces the battery rule. Classic HEFT-style list scheduling.

Inputs and where they come from:
- missing_bytes: git-annex whereis for inputs (exists in lb/submit.py) + a per-node
  catalogue of cached dependencies/artifacts (node_modules, built VMs, models,
  containers), keyed by content hash, which jobs declare ("needs: hbc2js-deps@<hash>").
- bandwidth: learned from real transfers (bytes/s per src->dst pair, EWMA), seeded by
  a periodic small probe; Tailscale direct vs relay from `tailscale status`.
- run_time: job hint (--est) at first; then learned per (job kind, node) from history.
  Unknown node for a known kind: scale by node speed factor (benchmark, then learned).
- queue_wait: sum of remaining estimated run time of jobs already pinned to the node.
Every finished job records (kind, node, bytes moved, transfer s, run s) to refine the
estimates. Good-enough beats perfect: rough estimates already beat "fastest CPU wins"
whenever data or caches are involved. Example: 300 GB of deps cached on wombat at
100 MB/s means ~50 min of transfer, so wombat (40 min run) beats possum (15 min run).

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
