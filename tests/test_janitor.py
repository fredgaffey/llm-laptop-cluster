import os
import time

from lb import janitor as jn


def make(home, rel, age_d, size=1000):
    p = os.path.join(home, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(b"x" * size)
    t = time.time() - age_d * 86400
    os.utime(p, (t, t))
    d = os.path.dirname(p)
    while d.startswith(home) and d != home:
        os.utime(d, (t, t)); d = os.path.dirname(d)
    return p


def setup(tmp_path, monkeypatch):
    home = str(tmp_path)
    monkeypatch.setattr(jn, "HOME", home)
    monkeypatch.setattr(jn, "STAMP", os.path.join(home, ".cache", "lb", "janitor-last"))
    make(home, "work/push-old/a.bin", 30)
    make(home, "work/push-new/a.bin", 1)
    make(home, "work/kept/.lb-keep", 30)
    make(home, "work/kept/data.bin", 30)
    make(home, ".cache/uv/archive-v0/oldpkg/x.py", 30)
    make(home, ".cache/uv/archive-v0/newpkg/x.py", 1)
    make(home, ".cache/ms-playwright/chromium/chrome", 300)
    make(home, ".cache/lb/snap/job1/img", 30)
    return home


def paths(todo):
    return sorted(os.path.relpath(i["path"], jn.HOME) for i in todo)


def test_normal_pass_deletes_only_old_unkept(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    mode, todo = jn.plan(jn.candidates(time.time()), free=400, daily=True)
    assert mode == "normal"
    assert paths(todo) == [".cache/uv/archive-v0/oldpkg", "work/push-old"]


def test_not_daily_and_plenty_free_does_nothing(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    assert jn.plan(jn.candidates(time.time()), free=400, daily=False) == ("skip", [])


def test_critical_takes_keep_marked_too(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    mode, todo = jn.plan(jn.candidates(time.time()), free=5, daily=False)
    assert mode == "critical"
    assert "work/kept" in paths(todo)
    assert not any("ms-playwright" in p or ".cache/lb" in p for p in paths(todo))


def test_main_deletes_and_keeps(tmp_path, monkeypatch):
    home = setup(tmp_path, monkeypatch)
    monkeypatch.delenv("LB_SCHED_URL", raising=False)
    # A fixed, healthy disk: the real one here may be nearly full, which would put the
    # janitor in "critical" mode (keep-marked items go too) and change what this tests.
    monkeypatch.setattr(jn, "free_gb", lambda path=None: 400.0)
    jn.main(["--force"])
    assert not os.path.exists(os.path.join(home, "work/push-old"))
    for keep in ("work/push-new", "work/kept", ".cache/uv/archive-v0/newpkg", ".cache/ms-playwright", ".cache/lb/snap/job1"):
        assert os.path.exists(os.path.join(home, keep)), keep
