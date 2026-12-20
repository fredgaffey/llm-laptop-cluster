"""lb-claude: run `claude` with automatic failover between Claude accounts.

Each account is logged in under its own config folder (CLAUDE_CONFIG_DIR).
Accounts are listed in ~/.config/lb/accounts.json:

    {"accounts": [
        {"name": "main",   "config_dir": "~/.claude"},
        {"name": "second", "config_dir": "~/.claude-second"}
    ]}

Log in a new account once with:  CLAUDE_CONFIG_DIR=~/.claude-second claude

    lb-claude -p "do the thing" [any other claude flags]

Runs claude on the first account that is not cooling down. If the output
says the usage limit was hit, that account cools down until its reset time
(or 1 h if none is given) and the same prompt runs on the next account,
resuming the same session there (the session file is copied across).

Cooldowns live in ~/.config/lb/accounts-state.json, so every lb-claude on
this machine shares them. (The ledger will share them across machines.)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time

CONF = os.path.expanduser("~/.config/lb/accounts.json")
STATE = os.path.expanduser("~/.config/lb/accounts-state.json")
DEFAULT_COOLDOWN = 3600

# Wordings Claude Code has used for a plan limit. Add new ones here.
LIMIT_PATTERNS = [
    r"usage limit reached",
    r"hit your (usage )?limit",
    r"\b(5-hour|weekly|session) limit reached",
    r"out of extra usage",
]
LIMIT_RE = re.compile("|".join(LIMIT_PATTERNS), re.I)


# ---------------------------------------------------------------- detection
def limit_hit(text: str) -> bool:
    return bool(LIMIT_RE.search(text or ""))


def reset_time(text: str, now: dt.datetime) -> dt.datetime | None:
    """Best-effort reset time from a limit message.

    Handles "...limit reached|1767225600" (epoch) and "resets 2pm" /
    "resets 2:20pm" / "resets 14:20" (local time; tomorrow if already past).
    """
    m = re.search(r"\|(\d{10})\b", text)
    if m:
        return dt.datetime.fromtimestamp(int(m.group(1)), tz=now.tzinfo)
    m = re.search(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text, re.I)
    if not m:
        return None
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    t = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return t if t > now else t + dt.timedelta(days=1)


# ---------------------------------------------------------------- accounts
def load_accounts() -> list[dict]:
    if not os.path.exists(CONF):
        return [{"name": "default", "config_dir": "~/.claude"}]
    return json.load(open(CONF))["accounts"]


def load_state() -> dict:
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(state, open(tmp, "w"), indent=1)
    os.replace(tmp, STATE)  # atomic: concurrent lb-claude runs never see half a file


def available(accounts: list[dict], state: dict, now: float) -> list[dict]:
    return [a for a in accounts if state.get(a["name"], {}).get("cool_until", 0) <= now]


def project_slug(cwd: str) -> str:
    """Claude Code's projects/ folder name for a working directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def carry_session(session_id: str, cwd: str, src_dir: str, dst_dir: str) -> bool:
    """Copy a session transcript so --resume works under another account."""
    slug = project_slug(cwd)
    src = os.path.join(os.path.expanduser(src_dir), "projects", slug, f"{session_id}.jsonl")
    if not os.path.exists(src):
        return False
    dst = os.path.join(os.path.expanduser(dst_dir), "projects", slug)
    os.makedirs(dst, exist_ok=True)
    shutil.copy2(src, dst)
    return True


# ---------------------------------------------------------------- run
def run_once(account: dict, args: list[str]) -> tuple[int, str, dict | None]:
    env = dict(os.environ, CLAUDE_CONFIG_DIR=os.path.expanduser(account["config_dir"]))
    p = subprocess.run(["claude", *args], env=env, capture_output=True, text=True)
    result = None
    try:
        result = json.loads(p.stdout)
    except ValueError:
        pass
    return p.returncode, p.stdout + p.stderr, result


def with_json_output(args: list[str]) -> list[str]:
    """We need the session id back, so ask for JSON unless the caller chose a format."""
    if any(a.startswith("--output-format") for a in args):
        return args
    return [*args, "--output-format", "json"]


def strip_resume(args: list[str]) -> list[str]:
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
            continue
        if a in ("--resume", "-r"):
            skip = True
            continue
        if a.startswith("--resume="):
            continue
        out.append(a)
    return out


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    wanted_json = any(a.startswith("--output-format") for a in args)
    args = with_json_output(args)
    accounts = load_accounts()
    session, prev = None, None

    while True:
        state = load_state()
        now = time.time()
        free = available(accounts, state, now)
        if not free:
            soonest = min(state[a["name"]]["cool_until"] for a in accounts)
            print(f"lb-claude: every account is cooling down; first free at "
                  f"{time.strftime('%H:%M', time.localtime(soonest))}", file=sys.stderr)
            return 75  # EX_TEMPFAIL
        acct = free[0]
        run_args = args
        if session and prev:
            carry_session(session, os.getcwd(), prev["config_dir"], acct["config_dir"])
            run_args = [*strip_resume(args), "--resume", session]

        code, output, result = run_once(acct, run_args)
        if result and result.get("session_id"):
            session = result["session_id"]
        text = (result or {}).get("result") if result else output
        if (code != 0 or (result or {}).get("is_error")) and limit_hit(text or output):
            when = reset_time(text or output, dt.datetime.now().astimezone())
            until = when.timestamp() if when else now + DEFAULT_COOLDOWN
            state = load_state()
            state[acct["name"]] = {"cool_until": until, "reason": (text or output)[:200]}
            save_state(state)
            print(f"lb-claude: {acct['name']} hit its limit until "
                  f"{time.strftime('%H:%M', time.localtime(until))}; switching account", file=sys.stderr)
            prev = acct
            continue

        if wanted_json or result is None:
            sys.stdout.write(output)
        else:
            sys.stdout.write((result.get("result") or "") + "\n")
        return code


if __name__ == "__main__":
    sys.exit(main())
