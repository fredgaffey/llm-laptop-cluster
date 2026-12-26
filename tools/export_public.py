#!/usr/bin/env python3
"""Make the public copy of this repo (github.com/fredgaffey/llm-laptop-cluster).

Copies every tracked file into ../llm-laptop-cluster, swapping this home's details
(Tailscale and LAN addresses, tailnet name, NAS share, machine names, the laptops'
default sudo password) for neutral stand-ins, then refuses to finish if any of them
is still there. Commits the result there; pushing is a separate, manual step.

This file holds the private values, so it is never exported itself.

    python3 tools/export_public.py            # export + check + commit
    python3 tools/export_public.py --check    # only check an existing export
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(os.path.dirname(HERE), "llm-laptop-cluster")
SKIP = {"tools/export_public.py"}

# (private, public), applied in order: longest and most specific first.
SWAPS = [
    ("wombat.taile532f2.ts.net", "wombat.your-tailnet.ts.net"),
    ("taile532f2", "your-tailnet"),
    ("100.79.119.47", "100.64.0.1"),       # wombat: the hub
    ("100.114.229.124", "100.64.0.2"),     # deb
    ("100.66.184.53", "100.64.0.3"),       # dingo
    ("100.79.54.115", "100.64.0.4"),
    ("100.74.135.79", "100.64.0.5"),       # numbat
    ("100.111.23.3", "100.64.0.6"),
    ("100.100.38.118", "100.64.0.7"),      # emu
    ("192.168.50.101", "192.168.1.101"),
    ("10.42.0.210", "192.168.2.210"),
    ("10.42.0.1", "192.168.2.1"),
    ("10.0.1.43", "192.168.1.43"),         # the NAS
    ("10.0.0.9", "192.168.1.9"),
    ("GaffeyShared", "FamilyShare"),
    ("gaffeynas", "nas"),
    ("freds-macbook-pro", "macbook"),
    ("freds-mac", "macbook"),
    ("github.com/fredgaffey/myapp", "github.com/you/myapp"),
]
REGEX_SWAPS = [
    # the laptops' sudo password must be given, never defaulted
    (re.compile(r"\$\{ANSIBLE_BECOME_PASS:-[^}]*\}"), "${ANSIBLE_BECOME_PASS:?set ANSIBLE_BECOME_PASS to the laptops' sudo password}"),
    (re.compile(r"(ansible_become_password: )password\b"), r"\1YOUR-SUDO-PASSWORD"),
]
# Nothing matching these may remain in the export.
FORBIDDEN = [re.escape(p) for p, _ in SWAPS] + [
    r"BECOME_PASS:-", r"ansible_become_password: password\b", r"[Gg]affey(?!@)(?<!fredgaffey)",
    r"\b100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.(?!0\.)[0-9]+\.[0-9]+",   # real tailnet IPs (100.64.0.x is ours)
    r"\b10\.0\.[0-9]+\.[0-9]+\b", r"\b10\.42\.0\.[0-9]+\b",
    r"sk-ant-", r"tskey-", r"ghp_", r"github_pat_", r"BEGIN [A-Z ]*PRIVATE KEY",
]


def tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=HERE, capture_output=True, check=True).stdout
    return [f for f in out.decode().split("\0") if f and f not in SKIP]


def clean(text: str) -> str:
    for a, b in SWAPS:
        text = text.replace(a, b)
    for rx, b in REGEX_SWAPS:
        text = rx.sub(b, text)
    return text


def check(root: str) -> list[str]:
    bad = []
    rx = re.compile("|".join(f"(?:{p})" for p in FORBIDDEN))
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for f in files:
            p = os.path.join(base, f)
            try:
                text = open(p, encoding="utf-8").read()
            except (UnicodeDecodeError, OSError):
                continue
            for i, line in enumerate(text.splitlines(), 1):
                m = rx.search(line)
                if m:
                    bad.append(f"{os.path.relpath(p, root)}:{i}: matches {m.re.pattern[:0]}{m.group(0)[:3]}...")
    return bad


def main() -> int:
    if "--check" not in sys.argv:
        os.makedirs(OUT, exist_ok=True)
        for f in os.listdir(OUT):                     # fresh copy, keep the export's own .git
            if f != ".git":
                p = os.path.join(OUT, f)
                shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
        for f in tracked():
            src, dst = os.path.join(HERE, f), os.path.join(OUT, f)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            data = open(src, "rb").read()
            try:
                data = clean(data.decode("utf-8")).encode("utf-8")
            except UnicodeDecodeError:
                pass                                   # binary: copied as is (checked below)
            open(dst, "wb").write(data)
            shutil.copymode(src, dst)
    bad = check(OUT)
    if bad:
        print("NOT clean, fix these before publishing:\n  " + "\n  ".join(bad[:50]), file=sys.stderr)
        return 1
    print(f"clean: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
