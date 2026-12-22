#!/usr/bin/env python3
"""Claude Code hook for the agent board (lb/agents.py). Uses no model usage: it is a
script, run by Claude Code, that posts a heartbeat to lb-sched on wombat.

  UserPromptSubmit  beat with the prompt; any waiting messages go in as context
  PostToolUse       beat at most once a minute (else exits at once); messages as context
  Stop              beat with the agent's own last reply (summary) and the last 30 chat
                    messages, read from its transcript; a waiting message continues the
                    turn (only then does it cost usage)
  SessionEnd        mark ended

Installed in ~/.claude/settings.json on the Mac and deb (setup/agenthook.yml). Never
fails the session: any error exits 0 silently. Stdlib only, standalone.
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

URL = os.environ.get("LB_SCHED", "http://100.79.119.47:7490")
EVERY_S = 60
STAMPS = os.path.expanduser("~/.cache/lb/agenthook")


def post(body: dict) -> dict:
    try:
        token = open(os.path.expanduser("~/.config/lb/nomad.token")).read().strip()
    except OSError:
        return {}
    req = urllib.request.Request(URL + "/agents/beat", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Nomad-Token": token})
    with urllib.request.urlopen(req, timeout=3) as r:
        return json.load(r)


def project(cwd: str) -> str:
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd or None, capture_output=True,
                             text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        top = ""
    return os.path.basename((top or cwd or "").rstrip("/")) or "?"


def tmux_target() -> str | None:
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return None
    try:
        return subprocess.run(["tmux", "display", "-p", "-t", pane, "#S:#I.#P"], capture_output=True,
                              text=True, timeout=2).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):     # only text blocks: tool calls and results are left out
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def read_chat(path: str, keep: int = 30) -> list[dict]:
    """The last `keep` user/assistant text messages of a transcript (reads its last 3 MB)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 3_000_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") not in ("user", "assistant") or e.get("isMeta") or e.get("isSidechain"):
            continue
        text = _text((e.get("message") or {}).get("content")).strip()
        if not text or text.startswith("<"):        # system reminders, command wrappers
            continue
        out.append({"role": e["type"], "text": text[:4000], "ts": e.get("timestamp", "")})
    return out[-keep:]


def deliver(msgs: list[dict]) -> str:
    return "\n".join(f"[Message for you via the agent board, from {m.get('sender')}]: {m.get('text')}"
                     for m in msgs)


def main() -> None:
    if os.environ.get("LB_NO_AGENTHOOK"):        # the usage meter's probe and other tool runs
        return
    h = json.load(sys.stdin)
    ev, sid = h.get("hook_event_name"), h.get("session_id")
    if not sid:
        return
    os.makedirs(STAMPS, exist_ok=True)
    stamp = os.path.join(STAMPS, sid)
    if ev == "PostToolUse":
        try:
            if time.time() - os.path.getmtime(stamp) < EVERY_S:
                return
        except OSError:
            pass
    cwd = h.get("cwd") or os.getcwd()
    body = {"sid": sid, "host": socket.gethostname().split(".")[0], "cwd": cwd, "project": project(cwd),
            "tmux": tmux_target(), "state": "working"}
    if ev == "UserPromptSubmit":
        p = (h.get("prompt") or "").strip()
        if p and not p.startswith("<"):          # <task-notification> etc. are not Fred's prompts
            body["prompt"] = p
    elif ev == "Stop":
        chat = read_chat(h.get("transcript_path") or "")
        last = next((m["text"] for m in reversed(chat) if m["role"] == "assistant"), None)
        body.update(state="idle", chat=chat, summary=last[:1500] if last else None)
        if h.get("stop_hook_active"):             # already continued once: don't take more now
            body["take"] = False
    elif ev == "SessionEnd":
        body.update(state="ended", take=False)
    open(stamp, "w").close()
    msgs = (post(body) or {}).get("messages") or []
    if not msgs:
        return
    if ev == "Stop":                              # continue the turn with the message
        print(json.dumps({"decision": "block", "reason": deliver(msgs)}))
    elif ev in ("UserPromptSubmit", "PostToolUse"):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": ev, "additionalContext": deliver(msgs)}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
