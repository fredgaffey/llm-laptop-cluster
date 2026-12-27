"""Runs a small local LLM inside one lb-sched job. Sent to the laptop by lb.llm; stdlib only.

Reads spec.json next to it: fetches llama.cpp and the model once per laptop
(~/.cache/lb-llm, checksums pinned, tidied by lb-janitor when unused), starts
llama-server on localhost, then answers one prompt ("ask") or works on a copy of a
folder with tools ("agent"). The result is the last stdout line: MARK + one JSON object.

The model is not trusted. Jobs run as fred, who has passwordless sudo, so every tool call
runs in box(): user nobody, no new privileges, no network, /home hidden, and only the
project copy writable. If the box can't be built the job exits 75, never runs without it.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

MARK = "LBLLM "
CACHE = os.path.expanduser("~/.cache/lb-llm")
CANT_RUN_HERE = 75
SPARE_DISK = 30 * 10**9
OUT_MAX = 6000          # characters of one tool result shown to the model
PATCH_MAX = 1_000_000
KEEP_MAX = 4_000_000    # bytes of one command's output held in memory

BOX = r"""
set -e
mount --make-rprivate /
mount --bind "$1" /mnt
mount -t tmpfs -o mode=755 tmpfs /home
mount -t tmpfs -o mode=1777,size=512m tmpfs /tmp
mount -t tmpfs -o mode=1777,size=64m tmpfs /var/tmp
mount -t tmpfs -o mode=1777,size=64m tmpfs /dev/shm
mount -t sysfs -o ro sysfs /sys
mount -t tmpfs -o mode=755 tmpfs /run
cd "/mnt/$2"
exec setpriv --reuid=65534 --regid=65534 --clear-groups --no-new-privs --inh-caps=-all \
  --bounding-set=-all env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 \
  PYTHONDONTWRITEBYTECODE=1 bash -c "$3"
"""

FILE_TOOL = r"""
import json, os, sys
a = json.load(sys.stdin)
p = a["path"]
if a["op"] == "read":
    lines = open(p, errors="replace").read().splitlines()
    start = max(1, int(a.get("start") or 1))
    print("\n".join(lines[start - 1:start + 299]))
    if len(lines) > start + 299:
        print(f"[{len(lines)} lines in all; read on with start={start + 300}]")
else:
    if a["op"] == "write":
        new = a["content"]
    else:
        s = open(p, newline="").read()
        if "\r\n" in s and s.count("\n") == s.count("\r\n"):      # the model is shown, and writes, plain \n
            for k in ("old", "new"):
                a[k] = a[k].replace("\r\n", "\n").replace("\n", "\r\n")
        n = s.count(a["old"]) if a["old"] else 0
        if n != 1:
            sys.exit(f"error: old text found {n} times in {p}, it must be there exactly once")
        new = s.replace(a["old"], a["new"])
    if os.path.dirname(p):
        os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "w", newline="").write(new)
    print("ok")
"""


def _tool(name: str, what: str, props: dict, need: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": what, "parameters": {
        "type": "object", "properties": {k: {"type": t} for k, t in props.items()}, "required": need}}}


TOOLS = [
    _tool("bash", "Run a shell command in the project folder. No network.", {"command": "string"}, ["command"]),
    _tool("read_file", "Read up to 300 lines of a file, from line `start`.",
          {"path": "string", "start": "integer"}, ["path"]),
    _tool("write_file", "Create or replace a whole file.", {"path": "string", "content": "string"},
          ["path", "content"]),
    _tool("edit_file", "Replace `old` (must occur exactly once) with `new` in a file.",
          {"path": "string", "old": "string", "new": "string"}, ["path", "old", "new"]),
]
AGENT_SYSTEM = ("You are a coding agent working in a copy of a project folder, which is your current directory. "
                "Use the tools to look at files, change them and check your work. Use relative paths. "
                "When the task is done, reply with a short summary and no tool call.")


def log(msg: str) -> None:
    print(f"[llm] {msg}", file=sys.stderr, flush=True)


def cant(msg: str) -> None:
    log(f"can't run here: {msg}")
    sys.exit(CANT_RUN_HERE)


def fetch(url: str, sha256: str, size: int, dest: str) -> str:
    """Download once per laptop: resumes, checks the hash, safe with several jobs at once."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest + ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if os.path.exists(dest):            # only ever renamed into place after its hash matched
            os.utime(dest)                  # tells lb-janitor it is in use
            return dest
        part = dest + ".part"
        if shutil.disk_usage(os.path.dirname(dest)).free < size + SPARE_DISK:
            cant(f"not enough disk for {size / 1e9:.1f} GB")
        log(f"downloading {os.path.basename(dest)} ({size / 1e9:.1f} GB), first time on this laptop")
        for attempt in range(6):
            have = os.path.getsize(part) if os.path.exists(part) else 0
            if have >= size:
                break
            req = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
            try:
                with urllib.request.urlopen(req, timeout=60) as r, \
                        open(part, "ab" if r.status == 206 else "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
            except OSError as e:
                log(f"download attempt {attempt + 1}: {e}")
                time.sleep(2 * attempt)
        h = hashlib.sha256()
        if os.path.exists(part):
            with open(part, "rb") as f:
                while b := f.read(1 << 22):
                    h.update(b)
        if h.hexdigest() != sha256:
            if os.path.exists(part) and os.path.getsize(part) >= size:
                os.remove(part)             # complete but wrong: start again next time
            cant("download incomplete or its checksum is wrong")
        os.rename(part, dest)
        return dest


def engine(e: dict) -> str:
    """Path of llama-server, unpacked from the pinned llama.cpp release."""
    home = os.path.join(CACHE, "llama-" + e["sha256"][:12])
    tgz = fetch(e["url"], e["sha256"], e["size"], os.path.join(home, "llama.tar.gz"))
    out = os.path.join(home, "bin")
    if not os.path.isdir(out):
        tmp = tempfile.mkdtemp(dir=home)
        with tarfile.open(tgz) as t:
            t.extractall(tmp, filter="data")
        try:
            os.rename(tmp, out)
        except OSError:                     # another job got there first
            shutil.rmtree(tmp, ignore_errors=True)
    for root, _, files in os.walk(out):
        if "llama-server" in files:
            return os.path.join(root, "llama-server")
    cant("no llama-server in the llama.cpp download")


class Server:
    def __init__(self, exe: str, model: str, spec: dict, tmp: str):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url, self.key = f"http://127.0.0.1:{port}", secrets.token_hex(16)
        self.log = os.path.join(tmp, "server.log")
        self.spec, self.stats = spec, {"prompt_tokens": 0, "prompt_ms": 0.0, "tokens": 0, "ms": 0.0}
        cpus = os.environ.get("LB_CPUS") or "4"
        cmd = [exe, "-m", model, "--host", "127.0.0.1", "--port", str(port), "-c", str(spec["ctx"]), "-np", "1",
               "-t", cpus, "-tb", cpus, "--jinja", "--cache-ram", "0", *spec["model"].get("args", [])]
        env = dict(os.environ, LLAMA_API_KEY=self.key, LD_LIBRARY_PATH=os.path.dirname(exe))
        self.p = subprocess.Popen(cmd, env=env, stdout=open(self.log, "w"), stderr=subprocess.STDOUT)
        t0 = time.time()
        while True:
            try:
                with urllib.request.urlopen(self.url + "/health", timeout=5):
                    break
            except OSError:
                pass
            if self.p.poll() is not None or time.time() - t0 > 300:
                self.stop()
                sys.exit("model failed to start:\n" + open(self.log, errors="replace").read()[-3000:])
            time.sleep(0.3)
        log(f"model ready in {time.time() - t0:.0f}s, {cpus} threads")

    def stop(self) -> None:
        self.p.kill()
        self.p.wait()

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> tuple[dict, int]:
        s = self.spec
        body = {"messages": messages, "max_tokens": s["max_tokens"], "temperature": s["temperature"],
                "chat_template_kwargs": {"enable_thinking": bool(s.get("think"))}}
        if tools:
            body["tools"] = tools
        req = urllib.request.Request(self.url + "/v1/chat/completions", json.dumps(body).encode(), {
            "Content-Type": "application/json", "Authorization": "Bearer " + self.key})
        try:
            with urllib.request.urlopen(req, timeout=max(1, s["deadline"] - time.time())) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"model server: {e.code} {e.read().decode(errors='replace')[:500]}")
        t = d.get("timings") or {}
        for k, src in (("prompt_tokens", "prompt_n"), ("prompt_ms", "prompt_ms"),
                       ("tokens", "predicted_n"), ("ms", "predicted_ms")):
            self.stats[k] += t.get(src) or 0
        c = d["choices"][0]
        c["message"]["finish"] = c.get("finish_reason")
        return c["message"], (d.get("usage") or {}).get("total_tokens", 0)

    def speeds(self) -> dict:
        s = self.stats
        return {"prompt_tokens": s["prompt_tokens"], "tokens": s["tokens"],
                "prompt_tps": round(1000 * s["prompt_tokens"] / s["prompt_ms"], 1) if s["prompt_ms"] else None,
                "tps": round(1000 * s["tokens"] / s["ms"], 1) if s["ms"] else None}


def box(root: str, cmd: str, stdin: str = "", timeout: int = 120, sub: str = "work",
        errors: str = "replace") -> tuple[int, str]:
    """Run cmd as nobody in <root>/<sub>, with no network, privileges or home folders."""
    with tempfile.TemporaryFile() as given:
        given.write(stdin.encode())
        given.seek(0)
        p = subprocess.Popen(["sudo", "-n", "timeout", "-k", "2", str(timeout), "unshare", "--net", "--mount", "--ipc",
                              "--uts", "--pid", "--fork", "--kill-child", "--mount-proc",
                              "bash", "-c", BOX, "box", root, sub, cmd],
                             stdin=given, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    raw = b""
    with p.stdout:
        while b := p.stdout.read(1 << 16):      # keep the start and the end; the model can print forever
            raw += b
            if len(raw) > KEEP_MAX:
                raw = raw[:KEEP_MAX // 2] + raw[-KEEP_MAX // 4:]
    p.wait()
    out = raw.decode(errors=errors)
    return p.returncode, out + (f"\n[stopped after {timeout}s]" if p.returncode in (124, 137) else "")


def check_box(root: str) -> None:
    """Prove the box holds before any model output runs in it."""
    code, out = box(root, "id -u; sudo -n true 2>/dev/null && echo BAD-sudo; ls -A /home /run | grep -v : | grep . "
                          "&& echo BAD-home; tail -n +3 /proc/net/dev | grep -v '^ *lo:' && echo BAD-net; "
                          "touch /mnt/x 2>/dev/null && echo BAD-write; touch ok && rm ok && echo boxed", timeout=20)
    if code or out.split() != ["65534", "boxed"]:
        cant(f"the sandbox for the model's commands doesn't work: {out.strip()[-300:]}")


def clip(s: str, n: int = OUT_MAX) -> str:
    return s if len(s) <= n else s[:n // 2] + f"\n[... {len(s) - n} characters cut ...]\n" + s[-n // 2:]


def run_tool(root: str, name: str, raw: str) -> str:
    try:
        a = json.loads(raw or "{}")
        if name == "bash":
            code, out = box(root, a["command"])
            return clip(out) + (f"\n[exit {code}]" if code else "") or "[no output]"
        if name not in ("read_file", "write_file", "edit_file"):
            return f"error: no tool called {name}"
        need = {"read_file": ["path"], "write_file": ["path", "content"], "edit_file": ["path", "old", "new"]}[name]
        if any(not isinstance(a.get(k), str) for k in need):
            return f"error: {name} needs text for: {', '.join(need)}"
        code, out = box(root, "exec python3 -I /mnt/tool.py", json.dumps({**a, "op": name.split("_")[0]}))
        return clip(out, 16000) if code == 0 else "error: " + clip(out[-800:])
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        return f"error: bad arguments ({type(e).__name__}: {e})"


def trim(messages: list[dict], used: int, ctx: int) -> None:
    """Near the context limit, drop old tool output (the newest four stay)."""
    if used < 0.7 * ctx:
        return
    for m in [m for m in messages if m["role"] == "tool"][:-4]:
        if len(m["content"]) > 200:
            m["content"] = m["content"][:100] + "\n[old output removed; run the tool again if you need it]"


def agent(srv: Server, spec: dict, root: str) -> dict:
    messages = [{"role": "system", "content": spec.get("system") or AGENT_SYSTEM},
                {"role": "user", "content": spec["prompt"]}]
    answer, status, last, same = "", "out of steps", None, 0
    steps = 0
    try:
        for steps in range(1, spec["steps"] + 1):
            m, used = srv.chat(messages, TOOLS)
            calls = m.get("tool_calls") or []
            answer = (m.get("content") or "").strip() or answer
            if not calls:
                status = "done" if m["finish"] != "length" else "cut off at --max-tokens"
                break
            messages.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": calls})
            for c in calls:
                f = c["function"]
                log(f"step {steps}: {f['name']} {f['arguments'][:160]}")
                messages.append({"role": "tool", "tool_call_id": c.get("id", ""),
                                 "content": run_tool(root, f["name"], f["arguments"])})
            now = json.dumps([c["function"] for c in calls])
            same = same + 1 if now == last else 0
            last = now
            if same >= 3:
                status = "stuck repeating one step"
                break
            trim(messages, used, spec["ctx"])
    except TimeoutError:
        status = "out of time"
    except (RuntimeError, OSError) as e:
        status = f"error: {e}"
    code, patch = box(root, "git diff --no-index --no-color --no-ext-diff --binary orig work", sub="", timeout=60,
                      errors="surrogateescape")        # other encodings must come back byte for byte
    if code > 1:
        status, patch = f"error: could not make the patch: {patch[:300]}", ""
    if len(patch) > PATCH_MAX:
        status, patch = "error: the patch is too big to send back", ""
    return {"status": status, "ok": status == "done", "answer": answer, "steps": steps, "patch": patch}


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    spec = json.load(open(os.path.join(here, "spec.json")))
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        cant("needs x86-64 Linux")
    t0 = time.time()
    tmp = tempfile.mkdtemp(prefix="lb-llm-")
    root = os.path.join(tmp, "box")
    srv = None
    try:
        if spec["mode"] == "agent":
            os.chmod(tmp, 0o755)
            os.mkdir(root, 0o755)
            for d in ("orig", "work"):
                shutil.copytree(os.path.join(here, "project"), os.path.join(root, d), symlinks=True)
            with open(os.path.join(root, "tool.py"), "w") as f:
                f.write(FILE_TOOL)
            subprocess.run(["chmod", "-R", "a+rX", root], check=True)
            if subprocess.run(["sudo", "-n", "chown", "-Rh", "65534:65534", os.path.join(root, "work")]).returncode:
                cant("no sudo to build the sandbox with")
            check_box(root)
        exe = engine(spec["engine"])
        m = spec["model"]
        model = fetch(m["url"], m["sha256"], m["size"],
                      os.path.join(CACHE, "model-" + m["sha256"][:12], os.path.basename(m["file"])))
        spec["deadline"] = time.time() + spec["max_seconds"]
        srv = Server(exe, model, spec, tmp)
        if spec["mode"] == "agent":
            res = agent(srv, spec, root)
        else:
            msgs = [{"role": "system", "content": spec["system"]}] if spec.get("system") else []
            try:
                a, _ = srv.chat(msgs + [{"role": "user", "content": spec["prompt"]}])
                ok = a["finish"] != "length"
                res = {"status": "done" if ok else "cut off at --max-tokens", "ok": ok, "answer": a.get("content") or ""}
            except (RuntimeError, OSError) as e:
                late = isinstance(e, TimeoutError)
                res = {"status": "out of time" if late else f"error: {e}", "ok": False, "answer": ""}
        res.update(model=m["name"], node=socket.gethostname(), seconds=round(time.time() - t0, 1), **srv.speeds())
        print(MARK + json.dumps(res), flush=True)
        return 0 if res["ok"] else 1
    finally:
        if srv:
            srv.stop()
        if os.path.isdir(root):
            subprocess.run(["sudo", "-n", "chown", "-Rh", f"{os.getuid()}:{os.getgid()}", root])
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
