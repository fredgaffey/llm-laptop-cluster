import io
import json
import shutil
import subprocess
from unittest import mock

import pytest

from lb import alertwatch as A
from lb import offsite


@pytest.mark.skipif(not shutil.which("osascript"), reason="needs macOS")
def test_a_critical_title_is_valid_applescript():
    real, seen = subprocess.run, []
    with mock.patch.object(A.subprocess, "run", lambda cmd, **kw: seen.append(cmd[2])):
        A.notify("\u26a0\ufe0f koala: needs you", 'koala is "DOWN" \u2014 check it')
    # compile only: nothing is shown
    p = real(["osascript", "-e", "if false then", "-e", seen[0], "-e", "end if"], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr


def test_unreadable_offsite_config_does_not_silence_a_laptop_alert(tmp_path, monkeypatch):
    (tmp_path / "c.json").write_text('{"nas": ')
    monkeypatch.setattr(offsite, "CONF", str(tmp_path / "c.json"))
    monkeypatch.setattr(offsite, "STATE", str(tmp_path / "s.json"))
    reply = json.dumps({"alerts": [{"node": "koala", "kind": "down", "level": "critical", "text": "koala is DOWN"}]})
    said = []
    monkeypatch.setattr(A, "notify", lambda title, text, sound="": said.append(text))
    monkeypatch.setattr(A.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(reply.encode()))
    A.check({}, 1000.0)
    assert "koala is DOWN" in said and any("off-site" in t for t in said)
