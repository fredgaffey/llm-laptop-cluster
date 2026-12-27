"""lb.llm: run small local LLMs, and agents built on them, on the cluster.

Each call is an ordinary lb-sched job: the hub picks the laptop, the model loads, answers
and exits, so nothing holds memory between calls. No Claude usage, nothing leaves the
cluster. CPU only, so slow: good for background work, not for someone waiting.

    python3 -m lb.llm models
    python3 -m lb.llm ask "Summarise this log" --file run.log
    python3 -m lb.llm agent "Add tests for parse_bytes and make them pass" --dir ./proj
    python3 -m lb.llm agent "..." --dir ./proj --no-wait      # prints the job id
    python3 -m lb.llm result <job id>                         # its answer (and patch) later
    python3 -m lb.llm add NAME hf:OWNER/REPO/FILE.gguf        # any GGUF model

An agent works on a COPY of the folder and returns a patch. It is saved to a file and never
applied for you: read it, then `git apply -p2 FILE`. From Python: lb.llm.submit(), result().
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

from lb import llm_run
from lb.submit import PUSH_SKIP, default_owner

ENGINE = {"url": "https://github.com/ggml-org/llama.cpp/releases/download/b13368/llama-b13368-bin-ubuntu-x64.tar.gz",
          "sha256": "20bc773e5520fd593df1cd7f51d9845f4b7e565296fbda940db739727358ba83", "size": 24501903}


def _hf(repo: str, file: str, sha256: str, size: int, note: str) -> dict:
    return {"file": file, "url": f"https://huggingface.co/{repo}/resolve/main/{urllib.parse.quote(file)}",
            "sha256": sha256, "size": size, "note": note}


MODELS = {
    "mimo": _hf("bartowski/MiMo-V2.6-Distill-Qwen-9B-GGUF", "MiMo-V2.6-Distill-Qwen-9B-Q4_K_M.gguf",
                "4bca6f18c73f72270c7a20c2ea2bea581de8246e318714277120369d34048c81", 5841049120,
                "9B tuned for coding agents: the default (16 GB laptops only)"),
    "small": _hf("unsloth/Qwen3.5-4B-GGUF", "Qwen3.5-4B-Q4_K_M.gguf",
                 "00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4", 2740937888,
                 "4B: about twice as fast, simpler jobs, fits every laptop"),
}
CUSTOM = os.path.expanduser("~/.config/lb/llm.json")
SECRET = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.token", "id_rsa*", "id_ed25519*", "credentials*",
          ".netrc", ".npmrc", ".pypirc")
MEM_MAX = 13500


def models() -> dict:
    try:
        return {**MODELS, **json.load(open(CUSTOM))}
    except FileNotFoundError:
        return dict(MODELS)


def mem_mb(size: int, ctx: int) -> int:
    """First guess: the file, room for the context, and the server and tools. Pure."""
    return int(size / 1e6 * 1.1 + ctx * 0.08 + 1000)


def add(name: str, src: str) -> dict:
    m = re.fullmatch(r"hf:([\w.-]+/[\w.-]+)/(.+\.gguf)", src)
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,30}", name) or not m:
        raise SystemExit("usage: lb.llm add NAME hf:OWNER/REPO/FILE.gguf   (name: lowercase letters, digits, . -)")
    repo, file = m.groups()
    if re.search(r"-\d{5}-of-\d{5}\.gguf$", file):
        raise SystemExit("that model is split over several files; only single-file models work")
    body = json.dumps({"paths": [file]}).encode()
    req = urllib.request.Request(f"https://huggingface.co/api/models/{repo}/paths-info/main", body,
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        info = json.load(r)
    if not info or not info[0].get("lfs"):
        raise SystemExit(f"{file} is not in {repo}")
    entry = _hf(repo, file, info[0]["lfs"]["oid"], info[0]["size"], f"added from {repo}")
    if mem_mb(entry["size"], 4096) > MEM_MAX:
        raise SystemExit(f"{entry['size'] / 1e9:.1f} GB is too big: the laptops have 16 GB of memory at most")
    have = json.load(open(CUSTOM)) if os.path.exists(CUSTOM) else {}
    os.makedirs(os.path.dirname(CUSTOM), exist_ok=True)
    with open(CUSTOM + ".new", "w") as f:
        json.dump({**have, name: entry}, f, indent=1)
    os.replace(CUSTOM + ".new", CUSTOM)
    return entry


def project_files(folder: str) -> tuple[list[str], list[str]]:
    """(files to send, files held back because they look like secrets). Honours .gitignore."""
    p = subprocess.run(["git", "-C", folder, "ls-files", "-coz", "--exclude-standard"], capture_output=True)
    if p.returncode == 0:
        names = [n for n in p.stdout.decode().split("\0") if n]
    else:
        names = []
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if d not in PUSH_SKIP]
            names += [os.path.relpath(os.path.join(root, f), folder) for f in files]
    send, held = [], []
    for n in sorted(set(names)):
        full = os.path.join(folder, n)
        if os.path.islink(full) or not os.path.isfile(full) or PUSH_SKIP & set(n.split("/")):
            continue
        secret = any(fnmatch.fnmatch(os.path.basename(n).lower(), pat) for pat in SECRET)
        (held if secret and not n.endswith((".example", ".sample")) else send).append(n)
    return send, held


def submit(mode: str, prompt: str, *, model: str = "mimo", folder: str | None = None, system: str | None = None,
           think: bool = False, ctx: int = 16384, max_tokens: int = 2048, steps: int = 25, minutes: int = 60,
           cpu: int = 6000, mem: int | None = None, temperature: float = 0.6, group: str | None = None,
           owner: str | None = None, node: str | None = None) -> str:
    """Queue one call; returns the job id."""
    known = models()
    if model not in known:
        raise SystemExit(f"no model called {model}; there is: {', '.join(known)}")
    m = {"name": model, **known[model]}
    spec = {"mode": mode, "prompt": prompt, "system": system, "think": think, "ctx": ctx, "max_tokens": max_tokens,
            "steps": steps, "max_seconds": minutes * 60, "temperature": temperature, "model": m, "engine": ENGINE}
    with tempfile.TemporaryDirectory() as d:
        shutil.copy(llm_run.__file__, os.path.join(d, "llm_run.py"))
        with open(os.path.join(d, "spec.json"), "w") as f:
            json.dump(spec, f)
        if mode == "agent":
            proj = os.path.join(d, "project")
            os.mkdir(proj)
            send, held = project_files(folder or ".")
            if held:
                print(f"not sent (look like secrets): {', '.join(held)}", file=sys.stderr)
            for n in send:
                os.makedirs(os.path.dirname(os.path.join(proj, n)), exist_ok=True)
                shutil.copy(os.path.join(folder or ".", n), os.path.join(proj, n))
        kind = f"llm-{mode}-{model}"
        cmd = [sys.executable, "-m", "lb.submit", "-n", kind, "--kind", kind, "--push", d,
               "--cpu", str(cpu), "--mem", str(mem or mem_mb(m["size"], ctx)),
               "--est", "120" if mode == "ask" else "600",
               "--timeout", f"{minutes + 60}m",          # an hour spare for the first download
               "--needs", f"lb-llm-{m['sha256'][:12]}:{m['size']}",
               "--owner", owner or default_owner(folder)]
        cmd += ["--group", group] if group else []
        cmd += ["--node", node] if node else []
        p = subprocess.run([*cmd, "--", "python3", "llm_run.py"], capture_output=True, text=True)
    got = re.search(r"^queued (\S+)", p.stdout, re.M)
    if p.returncode or not got:
        raise SystemExit("could not queue the job: " + (p.stderr or p.stdout).strip()[-1500:])
    return got[1]


def parse(stdout: str) -> dict | None:
    """The result line of a job's output, or None. Pure."""
    for line in reversed(stdout.splitlines()):
        if line.startswith(llm_run.MARK):
            try:
                return json.loads(line[len(llm_run.MARK):])
            except ValueError:
                return None
    return None


def result(job: str) -> dict:
    """Wait for a job, then its result."""
    w = subprocess.run([sys.executable, "-m", "lb.sched", "wait", job], capture_output=True, text=True)
    out = subprocess.run([sys.executable, "-m", "lb.sched", "logs", job], capture_output=True, text=True)
    return {"job": job, **(parse(out.stdout) or {
        "ok": False, "answer": "", "status": "no result: " + (w.stdout + w.stderr).strip()[-1500:]})}


def show(r: dict, as_json: bool, patch_to: str | None) -> int:
    if r.get("patch"):
        path = os.path.abspath(patch_to or f"{r['job']}.patch")
        with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
            f.write(r["patch"])
        r["patch_file"] = path
    if as_json:
        print(json.dumps(r))
        return 0 if r["ok"] else 1
    print(r["answer"])
    print(f"\n{r['job']}: {r['status']}", file=sys.stderr)
    if r.get("model"):
        print(f"{r['model']} on {r['node']}, {r['seconds']}s: read {r['prompt_tokens']} tokens at {r['prompt_tps']}/s, "
              f"wrote {r['tokens']} at {r['tps']}/s", file=sys.stderr)
    if r.get("patch_file"):
        print(f"patch (not applied): {r['patch_file']}\nread it, then: git apply -p2 {r['patch_file']}", file=sys.stderr)
    elif "steps" in r:
        print("no files changed", file=sys.stderr)
    return 0 if r["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb.llm", description="Small local LLMs and agents on the cluster.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models", help="models you can use")
    p = sub.add_parser("add", help="add any single-file GGUF model from Hugging Face")
    p.add_argument("name")
    p.add_argument("source", metavar="hf:OWNER/REPO/FILE.gguf")
    out = argparse.ArgumentParser(add_help=False)
    out.add_argument("--json", action="store_true", help="print the result as one JSON object")
    out.add_argument("--patch", metavar="FILE", help="where to save an agent's patch (default: <job>.patch)")
    p = sub.add_parser("result", parents=[out], help="wait for a job and show its answer")
    p.add_argument("job")
    for mode, what in (("ask", "one prompt, one answer"), ("agent", "work on a copy of a folder; returns a patch")):
        p = sub.add_parser(mode, parents=[out], help=what)
        p.add_argument("prompt", help="the text, or - to read it from stdin")
        p.add_argument("-m", "--model", default="mimo")
        p.add_argument("--system")
        p.add_argument("--think", action="store_true", help="let it think first: better, much slower")
        p.add_argument("--ctx", type=int, default=16384)
        p.add_argument("--max-tokens", type=int, default=2048, help="per reply")
        p.add_argument("--minutes", type=int, default=60, help="give up after this long")
        p.add_argument("--cpu", type=int, default=6000)
        p.add_argument("--mem", type=int)
        p.add_argument("--group")
        p.add_argument("--owner")
        p.add_argument("--node", help="only this laptop (debugging)")
        p.add_argument("--no-wait", action="store_true", help="print the job id and return")
        if mode == "agent":
            p.add_argument("--dir", default=".", help="folder to work on (a copy is sent, 600 KB packed at most)")
            p.add_argument("--steps", type=int, default=25)
        else:
            p.add_argument("--file", action="append", default=[], help="add a file's text to the prompt")
    a = ap.parse_args(argv)
    if a.cmd == "models":
        for n, m in models().items():
            print(f"{n:12} {m['size'] / 1e9:5.1f} GB  {m['note']}")
        return 0
    if a.cmd == "add":
        print(f"added {a.name}: {add(a.name, a.source)['size'] / 1e9:.1f} GB")
        return 0
    if a.cmd == "result":
        return show(result(a.job), a.json, a.patch)
    prompt = sys.stdin.read() if a.prompt == "-" else a.prompt
    kw = {"folder": a.dir, "steps": a.steps} if a.cmd == "agent" else {}
    for f in getattr(a, "file", []):
        prompt += f"\n\n--- {os.path.basename(f)} ---\n{open(f, errors='replace').read()}"
    job = submit(a.cmd, prompt, model=a.model, system=a.system, think=a.think, ctx=a.ctx, max_tokens=a.max_tokens,
                 minutes=a.minutes, cpu=a.cpu, mem=a.mem, group=a.group, owner=a.owner, node=a.node, **kw)
    if a.no_wait:
        print(job)
        return 0
    print(f"queued {job}", file=sys.stderr)
    return show(result(job), a.json, a.patch)


if __name__ == "__main__":
    sys.exit(main())
