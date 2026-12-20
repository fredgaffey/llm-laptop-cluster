# Load balancer: design

Goal: give agents on the home network more compute, by spreading jobs over
several laptops (this Mac, deb, and 1–3 more).

## Requirements

1. **Scheduler.** Jobs (shell commands, often Claude Code agents) go to
   whichever laptop is best placed to run them.
2. **Central file catalogue.** One record of which laptop holds which files,
   kept on an always-on machine (deb).
3. **Data has mass.** Prefer running a job where its data already is. Copy
   only what is missing, and only from the nearest copy.
4. **Battery rule.** A daily-use laptop on battery runs nothing, except jobs
   that were started from that same laptop. If it is unplugged mid-job, jobs
   from other laptops move elsewhere.
5. **Claude account failover.** Several Claude accounts. When one hits its
   usage limit, the next one takes over automatically.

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

## Known risks

- **deb's disk is 100% full** (8.5 GB free of 937 GB, 2026-12-21). The hub
  annex needs space; git-annex can be told to keep a minimum free
  (`annex.diskreserve`).
- **Account terms.** Check Anthropic's terms for your plan before pooling
  several subscription accounts to get past usage limits. API keys are the
  clear-cut option, and LiteLLM can fail over between keys off the shelf.
- Nomad's `raw_exec` runs commands with no sandbox. Keep the Nomad API on the
  tailnet only, with ACLs on.
