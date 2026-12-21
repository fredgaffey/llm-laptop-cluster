"""Minimal Nomad HTTP client (stdlib only). Token: NOMAD_TOKEN or ~/.config/lb/nomad.token."""
from __future__ import annotations

import json
import os
import subprocess
import urllib.parse
import urllib.request


INVENTORY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "setup", "inventory.ini")


def default_addr(inventory: str = INVENTORY) -> str:
    """The Nomad server from setup/inventory.ini (nomad_server_ip). Nomad listens on
    Tailscale addresses only, so 127.0.0.1 never works, even on the server itself."""
    try:
        for line in open(inventory):
            line = line.split("#", 1)[0].strip()
            if line.startswith("nomad_server_ip="):
                return f"http://{line.split('=', 1)[1].strip()}:4646"
    except OSError:
        pass
    return "http://127.0.0.1:4646"


class Nomad:
    def __init__(self, addr: str | None = None, token: str | None = None):
        self.addr = (addr or os.environ.get("NOMAD_ADDR") or default_addr()).rstrip("/")
        if token is None:
            token = os.environ.get("NOMAD_TOKEN")
        if token is None:
            path = os.path.expanduser("~/.config/lb/nomad.token")
            token = open(path).read().strip() if os.path.exists(path) else ""
        self.token = token

    def raw(self, method: str, path: str, body: dict | None = None, timeout: float = 10) -> bytes:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.addr + path, data=data, method=method)
        if self.token:
            req.add_header("X-Nomad-Token", self.token)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()

    def _req(self, method: str, path: str, body: dict | None = None, timeout: float = 10):
        raw = self.raw(method, path, body, timeout)
        return json.loads(raw) if raw else None

    def node_id(self) -> str:
        return self._req("GET", "/v1/agent/self")["stats"]["client"]["node_id"]

    def node_name(self, node_id: str) -> str:
        """The Nomad node name (inventory name), which job origins must match."""
        return self._req("GET", f"/v1/node/{node_id}")["Name"]

    def allocations(self, node_id: str) -> list[dict]:
        return self._req("GET", f"/v1/node/{node_id}/allocations") or []

    def set_accepts(self, node_id: str, value: str) -> None:
        env = dict(os.environ, NOMAD_ADDR=self.addr)
        if self.token:
            env["NOMAD_TOKEN"] = self.token
        subprocess.run(["nomad", "node", "meta", "apply", "-node-id", node_id, f"accepts={value}"],
                       check=True, capture_output=True, env=env)

    def stop_alloc(self, alloc_id: str) -> None:
        self._req("POST", f"/v1/allocation/{alloc_id}/stop", {})

    def submit(self, job: dict) -> dict:
        return self._req("POST", "/v1/jobs", job)

    def purge(self, job_id: str) -> None:
        self._req("DELETE", f"/v1/job/{urllib.parse.quote(job_id, safe='')}?purge=true")

    def self_name(self) -> str:
        return self.node_name(self.node_id())
