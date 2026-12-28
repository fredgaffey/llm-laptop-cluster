"""Heat limits: the laptop's controller and root helper against fake /sys folders and a
simulated laptop, the hub's mode/targets/learning, battery readings, dashboard states."""
import json
import os
import pathlib
import subprocess
import time
import urllib.error
import urllib.request
from unittest import mock

import pytest

from lb import heat, heathub, sched
from lb.sched import Scheduler
from tests.test_sched_service import FakeNomad, nomad_node

REPO = pathlib.Path(__file__).parent.parent


def write(root, files):
    for k, v in files.items():
        p = root / k
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(v))


def cpu(root, tops, no_turbo=None, base=None, steps=None):
    c = "devices/system/cpu/"
    if no_turbo is not None:
        write(root, {c + "intel_pstate/no_turbo": f"{no_turbo}\n"})
    for i, t in enumerate(tops):
        write(root, {f"{c}cpufreq/policy{i}/cpuinfo_max_freq": f"{t}\n", f"{c}cpufreq/policy{i}/scaling_max_freq": f"{t}\n"})
        if base:
            write(root, {f"{c}cpufreq/policy{i}/base_frequency": f"{base}\n"})
        if steps:
            write(root, {f"{c}cpufreq/policy{i}/scaling_available_frequencies": steps})


# ------------------------------------------------------------------ root helper
def run_helper(root, *args):
    h = root / "helper"
    h.write_text((REPO / "setup/files/lb-heat-cap").read_text().replace("CPU=/sys/", f"CPU={root}/"))
    return subprocess.run(["sh", str(h), *args], capture_output=True, text=True).returncode


def caps(root):
    d = root / "devices/system/cpu/cpufreq"
    return [int((p / "scaling_max_freq").read_text()) for p in sorted(d.iterdir())]


def test_helper_caps_each_core_group_and_resets(tmp_path):
    cpu(tmp_path, [5000000, 3700000], no_turbo=0, base=1700000)
    assert run_helper(tmp_path, "set", "60") == 0
    assert caps(tmp_path) == [3000000, 2220000]
    assert heat.effective_pct(str(tmp_path)) == 60
    assert run_helper(tmp_path, "reset") == 0
    assert caps(tmp_path) == [5000000, 3700000]


def test_helper_with_turbo_off_caps_below_the_base_clock_and_leaves_turbo_off(tmp_path):
    cpu(tmp_path, [4800000], no_turbo=1, base=1700000)
    assert run_helper(tmp_path, "set", "80") == 0
    assert caps(tmp_path) == [1360000]
    assert heat.effective_pct(str(tmp_path)) == 80
    assert (tmp_path / "devices/system/cpu/intel_pstate/no_turbo").read_text() == "1\n"


@pytest.mark.parametrize("args", [(), ("set",), ("set", "39"), ("set", "101"), ("set", "5"), ("set", "60;id"),
                                  ("set", "60 "), ("set", "60\n"), ("set", "../x"), ("set", "-1"), ("set", "060"),
                                  ("set", "60", "x"), ("reset", "x"), ("on",), ("",)])
def test_helper_refuses_everything_else(tmp_path, args):
    cpu(tmp_path, [5000000])
    assert run_helper(tmp_path, *args) == 2
    assert caps(tmp_path) == [5000000]


def test_effective_pct_rounds_down_to_a_speed_the_amd_laptop_has(tmp_path):
    cpu(tmp_path, [2375000], steps="2375000 1700000 1400000")
    run_helper(tmp_path, "set", "95")
    assert heat.effective_pct(str(tmp_path)) == 72


# ------------------------------------------------------------------ controller
def simulate(ctl, target, minutes, busy=1.0, floor=45, start=50.0, full_c=92.0):
    """A laptop that settles at full_c with every core busy and no cap; clocks itself to 60%."""
    t, out = start, []
    for i in range(int(minutes * 12)):
        clock = min(1.0, ctl.cap / 100 / 0.6)
        settle = 35 + (full_c - 35) * busy * clock ** 2.4
        t += (settle - t) * 5 / 40
        ctl.step(i * 5.0, t, target, floor)
        out.append((t, ctl.cap))
    return out


@pytest.mark.parametrize("full_c", [80, 84, 88, 92, 96])
def test_controller_settles_near_target_without_swinging(full_c):
    out = simulate(heat.Controller(), 75, 60, full_c=full_c)
    late = out[-120:]
    assert max(t for t, _ in late) <= 78 and min(t for t, _ in late) >= 68
    assert max(c for _, c in late) - min(c for _, c in late) <= 10
    assert late[-1][1] >= 45


def test_cool_laptop_is_never_capped_and_a_capped_one_recovers():
    c = heat.Controller()
    assert {cap for _, cap in simulate(c, 75, 10, busy=0.4)} == {100}
    c.cap = 50
    for i in range(400):
        c.step(5000 + i * 5.0, 50, 75, 45)
    assert c.cap == 100


def test_ceiling_goes_straight_to_the_floor_even_in_sprint_but_one_spike_does_not():
    c = heat.Controller()
    c.step(0, 80, 90, 45)
    c.step(5, 96, 90, 45)
    c.step(10, 80, 90, 45)
    assert c.cap == 100
    c.step(15, 96, 90, 45)
    c.step(20, 97, 90, 45)
    assert c.cap == 45


def test_lost_sensor_lifts_the_cap():
    c = heat.Controller()
    c.cap = 60
    for i in range(20):
        c.step(i * 5.0, None, 75, 45)
    assert c.cap == 100


def test_settings_are_clamped_and_a_sprint_ends_without_the_hub():
    s = heat.Settings()
    s.update({"target": 200, "sprint_target": 200, "floor": 1, "sprint_left_s": 100}, 1000.0)
    assert (s.normal, s.sprint, s.floor) == (90, 92, 40)
    s.update({"target": 75, "sprint_target": 90, "floor": "x", "sprint_left_s": 100}, 1000.0)
    assert (s.target(1050.0), s.target(1101.0)) == (90, 75)


def agent(root, send=None):
    calls = []
    a = heat.Agent("http://hub", "dingo", str(root), run=lambda *x: calls.append(x) or True,
                   send=send or (lambda url, body: {}))
    return a, calls


def test_agent_applies_reports_and_survives_a_missing_hub(tmp_path):
    cpu(tmp_path, [5000000])
    write(tmp_path, {"class/thermal/thermal_zone0/temp": "90000", "class/thermal/thermal_zone1/temp": "0"})
    a, calls = agent(tmp_path)
    for i in range(20):
        a.tick(i * 5.0)
    assert calls[0] == ("set", "90") and calls[-1][0] == "set"

    def broken(url, body):
        raise OSError("no route")
    b, calls = agent(tmp_path, broken)
    for i in range(20):
        b.tick(i * 5.0)
    assert calls


def test_agent_restores_on_exit(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setenv("LB_SCHED_URL", "http://hub")
    monkeypatch.setattr(heat.Agent, "tick", mock.Mock(side_effect=RuntimeError("bug")))
    monkeypatch.setattr(heat.Agent.__init__, "__defaults__", ("/sys", lambda *x: calls.append(x) or True, heat.post))
    with pytest.raises(RuntimeError):
        heat.main()
    assert calls == [("reset",), ("reset",)]
    assert "ExecStopPost=+/usr/local/sbin/lb-heat-cap reset" in (REPO / "setup/heat.yml").read_text()


# ------------------------------------------------------------------ battery
def test_battery_reading_and_charge_limit(tmp_path):
    b = "class/power_supply/BAT0/"
    write(tmp_path, {b + "charge_full": 3170, b + "charge_full_design": 3170, b + "cycle_count": 0,
                     b + "capacity": 70, b + "status": "Not charging"})
    r = heat.battery_health(str(tmp_path))
    assert (r["full"], r["design"], r["limit"], r["battery_temp_c"]) == (3170, 3170, "probably on (holding at 70%)", None)
    write(tmp_path, {b + "charge_control_end_threshold": 80, b + "temp": 312})
    r = heat.battery_health(str(tmp_path))
    assert (r["limit"], r["battery_temp_c"]) == ("on (80%)", 31.2)


def test_mac_battery():
    r = heat.parse_ioreg('  "AppleRawCurrentCapacity" = 2850\n  "Temperature" = 3075\n  "DesignCapacity" = 6249\n'
                         '  "CycleCount" = 157\n  "AppleRawMaxCapacity" = 5700\n')
    assert (r["full"], r["design"], r["cycles"], r["charge_pct"], r["battery_temp_c"]) == (5700, 6249, 157, 50, 30.8)


def test_made_up_readings_are_marked():
    j = lambda f, d, c: heathub.judge({"full": f, "design": d, "cycles": c})
    assert not j(3170, 3170, 0)["health_ok"]                    # wombat
    emu = j(30750, 51050, 0)
    assert emu["health_ok"] and emu["health_pct"] == 60.2 and not emu["cycles_ok"]
    assert j(7909, 8810, 37)["doubts"] == []                    # dingo
    assert not j(None, 8810, 3)["health_ok"]


# ------------------------------------------------------------------ hub
@pytest.fixture
def hub(tmp_path):
    nomad = FakeNomad([nomad_node("dingo", 4, 4000, 8000), nomad_node("koala", 4, 4000, 8000)])
    with mock.patch.object(sched, "load_speeds", return_value={"dingo": 1.0, "koala": 1.0}), \
            mock.patch.object(sched, "TIMEOUT_MIN_S", 100 * 365 * 86400):
        s = Scheduler(str(tmp_path / "db"), nomad)
        s.step()
        yield s


def test_sprint_has_an_end_and_falls_back(hub):
    assert heathub.mode(hub)["mode"] == "normal"
    with pytest.raises(ValueError):
        heathub.set_mode(hub, "sprint", "t", 2 * 86400 + 60)
    assert heathub.set_mode(hub, "sprint", "t", 3600)["mode"] == "sprint"
    r = heathub.put(hub, "dingo", {"cap_pct": 100})
    assert (r["target"], r["sprint_target"]) == (75, 90) and 3500 < r["sprint_left_s"] <= 3600
    assert heathub.target(hub, "dingo") == 90
    assert heathub.mode(hub, time.time() + 3601)["mode"] == "normal"
    first = heathub.mode(hub)["since"]
    m = heathub.set_mode(hub, "sprint", "nomad:agents", by="burn", reason="week needs it")      # renewed
    assert m["left_s"] == 2 * 86400 and (m["by"], m["reason"], m["since"]) == ("burn", "week needs it", first)
    assert heathub.set_mode(hub, "normal", "t")["mode"] == "normal"
    assert [(x["mode"], x["login"]) for x in heathub.view(hub)["log"]] == [
        ("normal", "t"), ("sprint", "nomad:agents"), ("sprint", "t")]


def test_an_agent_cannot_raise_the_ceiling(hub):
    heathub.set_mode(hub, "sprint", "agent")
    s = heat.Settings()
    s.update({**heathub.put(hub, "dingo", {}), "ceiling": 120, "sprint_target": 120}, 0.0)
    c = heat.Controller()
    for t in (0, 5):
        c.step(t, 95, s.target(t), s.floor)
    assert c.cap == s.floor


def test_heat_command(capsys):
    calls = []

    def api(method, path, body=None, timeout=15):
        calls.append((method, path, body))
        return {"mode": "sprint", "until": time.time() + 72000, "left_s": 72000, "by": "me", "reason": "why",
                "ceiling_c": 95, "laptops": {}, "battery": []}
    with mock.patch.object(sched, "api", api), mock.patch.dict(os.environ, LB_NO_SKILL_CHECK="1"):
        assert sched.main(["heat", "sprint", "--for", "20h", "--reason", "why", "--by", "me"]) == 0
        assert calls[0] == ("POST", "/heat", {"mode": "sprint", "by": "me", "reason": "why", "seconds": 72000.0})
        assert "set by me: why" in capsys.readouterr().out
        assert sched.main(["heat", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["mode"] == "sprint"


def test_reports_known_laptops_and_sane_numbers_only(hub):
    with pytest.raises(LookupError):
        heathub.put(hub, "stranger", {})
    heathub.put(hub, "dingo", {"cap_pct": float("nan"), "battery": {"full": "x", "design": 10, "cycles": -4}})
    assert hub.heat["dingo"]["cap_pct"] == 100
    b = heathub.battery_view(hub)[0]
    assert (b["full"], b["cycles"], b["health_ok"]) == (None, None, False)


def test_battery_history_keeps_one_row_a_day(hub):
    now = time.time()
    for day, full in ((3, 9000), (3, 8990), (0, 8900)):
        heathub.put_battery(hub, "dingo", {"full": full, "design": 10000, "cycles": 30}, now - day * 86400)
    b, = heathub.battery_view(hub)
    assert len(b["history"]) == 2 and (b["health_pct"], b["change_pct"]) == (89.0, -0.9)


def test_cap_costs_a_busy_laptop_less():
    assert heathub.speed(100, 1, 0.6) == 1.0
    assert heathub.speed(60, 1, 0.6) == 1.0             # a full laptop clocks that low anyway
    assert heathub.speed(60, 0, 0.6) == 0.6
    assert heathub.speed(80, 1, 1.0) == 0.8             # turbo off: every step counts


def finish(hub, jid):
    r = hub.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    hub.nomad.start(r["nomad_id"])
    hub.step()
    hub.nomad.end(r["nomad_id"])
    hub.step()
    return hub.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()


def test_a_cap_does_not_spoil_learned_times(hub):
    t0 = sched.nomad_time("2026-12-21T05:00:00.250000000Z")
    hub.db().execute("INSERT INTO heat_samples VALUES (?,?,?,?)", (t0 + 5, "dingo", 50, 0.5))
    jid = hub.enqueue({"command": ["x"], "kind": "k", "est_s": 100, "node": "dingo"}, "t")["id"]
    hub.step()
    r = finish(hub, jid)
    assert (r["state"], r["run_s"], r["heat_speed"]) == ("done", 10.0, 0.5)
    assert hub.history().get("k", "dingo") == pytest.approx(5.0)        # what it takes uncapped
    j = sched.Job("a", "k")
    n = sched.Node("dingo", 4000, 8000, 4000, 8000, cores=4)
    assert sched.run_s(j, n, hub.history(), {}) == pytest.approx(5.0)
    n.heat_speed = 0.5
    assert sched.run_s(j, n, hub.history(), {}) == pytest.approx(10.0)  # ... and capped again
    assert "50% speed" in sched.report_card(hub.job_view(r))["time"]


def test_time_lost_to_heat_does_not_count_towards_the_limit(hub):
    t0 = sched.nomad_time("2026-12-21T05:00:00.250000000Z")
    ran = time.time() - t0
    jid = hub.enqueue({"command": ["x"], "kind": "k"}, "t")["id"]
    hub.step()
    r = hub.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    hub.nomad.start(r["nomad_id"])
    hub.db().execute("UPDATE jobs SET timeout_s=? WHERE id=?", (ran * 0.8, jid))
    hub.db().execute("INSERT INTO heat_samples VALUES (?,?,?,?)", (t0 + 5, r["node"], 50, 0.5))
    hub.step()
    state = lambda: hub.db().execute("SELECT state FROM jobs WHERE id=?", (jid,)).fetchone()[0]
    assert state() == "running"
    hub.db().execute("DELETE FROM heat_samples")
    hub.step()
    assert state() == "failed"


def test_hot_laptop_takes_fewer_new_jobs_after_its_cap_ran_out(hub):
    now = time.time()
    n = lambda free=3000: sched.Node("dingo", free, 8000, 4000, 8000, cores=4)

    def hold(t, temp, floor, node=None):
        hub.hw["dingo"] = {"temp_c": temp, "at": t}
        hub.heat["dingo"] = {"cap_pct": 45, "smooth_c": temp, "at_floor": floor, "at": t}
        return heathub.hold_back(hub, [node or n()], t)[0]
    for i in range(80):
        out = hold(now + i * 5, 88, False)
    assert out.cpu_free == 3000                         # the cap still has room: placement untouched
    for i in range(80, 200):
        out = hold(now + i * 5, 88, True)
    assert out.cpu_free < 3000
    assert out.cpu_free + out.running[-1][1] == 3000    # held, not lost: the planner sees it come back
    for i in range(200, 400):
        out = hold(now + i * 5, 60, False)
    assert out.cpu_free == 3000


def test_hot_but_empty_laptop_is_not_locked_out_for_ever(hub):
    now = time.time()
    hub.heat_gate["dingo"] = {"level": 3, "t": 90, "at": now, "since": now, "zero": now - 60, "want": 1}
    hub.hw["dingo"] = {"temp_c": 90, "at": now}
    empty = sched.Node("dingo", 4000, 8000, 4000, 8000, cores=4)
    assert heathub.hold_back(hub, [empty], now)[0].cpu_free == 1000
    hub.heat_gate["dingo"]["zero"] = now - 1000
    assert heathub.hold_back(hub, [empty], now)[0].cpu_free == 4000


def test_heat_never_stops_a_running_job(hub):
    jid = hub.enqueue({"command": ["x"], "kind": "k", "est_s": 100, "cpu": 4000}, "t")["id"]
    hub.step()
    r = hub.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    hub.nomad.start(r["nomad_id"])
    now = time.time()
    hub.heat_gate[r["node"]] = {"level": 3, "t": 99, "at": now, "since": now, "zero": now, "want": 1}
    hub.hw[r["node"]] = {"temp_c": 99, "at": now}
    hub.step()
    assert hub.db().execute("SELECT state FROM jobs WHERE id=?", (jid,)).fetchone()[0] == "running"
    assert hub.nomad.purged == []


# ------------------------------------------------------------------ dashboard states
def card(hub, name):
    return next((n for n in hub.dash_data()["nodes"] if n["name"] == name), None)


@pytest.mark.parametrize("state", ["leased", "dirty", "restoring"])
def test_leased_dirty_restoring_are_shown_as_such(hub, state):
    now = time.time()
    hub.nomad.nodes[0]["SchedulingEligibility"] = "ineligible"
    hub.db().execute("INSERT INTO leases (node, owner, reason, state, created, expires) VALUES (?,?,?,?,?,?)",
                     ("dingo", "vms", "test", state, now, now + 3600))
    hub.step()
    n = card(hub, "dingo")
    assert not n.get("down") and n["state"] == state and n["lease"]["owner"] == "vms" and n["cores"] == 4
    assert (n["lease"]["left_s"] is not None) == (state == "leased")
    hub.load_tick(now)
    assert hub.db().execute("SELECT up FROM load_samples WHERE node='dingo'").fetchone()[0] == 1
    # really unreachable: DOWN, lease or not
    hub.nomad.nodes[0]["Status"] = "down"
    hub.step()
    n = card(hub, "dingo")
    assert n["down"] and n["state"] == "down" and n["lease"]["owner"] == "vms"
    # Nomad stopped by the lease holder, laptop still reporting: not down
    hub.put_hw("dingo", {"load1": 0.1})
    assert not card(hub, "dingo").get("down")


@pytest.mark.parametrize("state,title", [("leased", "Leased: VM feature test"),
                                         ("dirty", "Waiting to be put back after: VM feature test"),
                                         ("restoring", "Being put back after: VM feature test")])
def test_a_lease_reads_like_a_job_but_is_not_one(hub, state, title, capsys):
    now = time.time()
    hub.nomad.nodes[0]["SchedulingEligibility"] = "ineligible"
    hub.db().execute("INSERT INTO leases (node, owner, reason, state, created, expires) VALUES (?,?,?,?,?,?)",
                     ("dingo", "vms-feature", "VM feature test", state, now - 60, now + 3600))
    hub.step()
    l = card(hub, "dingo")["lease"]
    assert (l["title"], l["owner"], l["cores"], l["mem_mb"]) == (title, "vms-feature", 4, 8000)
    assert l["started"] == pytest.approx(now - 60)
    t = hub.dash_data()["totals"]
    assert (t["cores_booked"], t["cores_leased"], t["cores"]) == (4, 4, 8)
    # not a job anywhere: no row, no count, no history, nothing booked in the load history
    hub.load_tick(now)
    count = lambda q: hub.db().execute(q).fetchone()[0]
    assert (count("SELECT COUNT(*) FROM jobs"), count("SELECT COUNT(*) FROM runs"), count("SELECT COUNT(*) FROM history")) == (0, 0, 0)
    assert tuple(hub.db().execute("SELECT cpu_booked, jobs FROM load_samples WHERE node='dingo'").fetchone()) == (0, 0)
    assert t["running"] == t["queued"] == 0 and card(hub, "dingo")["jobs"] == []
    answers = {"/jobs": [], "/nodes": hub.nodes_view(), "/leases": hub.leases_view()}
    with mock.patch.object(sched, "api", lambda m, p, *a: answers[p.split("?")[0]]), \
            mock.patch.object(sched, "hub_now", time.time), mock.patch.dict(os.environ, LB_NO_SKILL_CHECK="1"):
        assert sched.main(["status"]) == 0
    out = capsys.readouterr().out
    assert title in out and "all 4 cores" in out and f"taken: {title}" in out and "no active jobs" not in out


def test_daily_machine_switched_off_is_off_not_down_and_not_missing(hub):
    now = time.time()
    hub.db().execute("INSERT INTO seen VALUES ('deb','daily',?)", (now - 3000,))
    hub.db().execute("INSERT INTO daily VALUES ('deb','stopped',0,'bye','{}',?)", (now - 3000,))
    hub.step()
    n = card(hub, "deb")
    assert (n["state"], n["off"], n.get("down")) == ("off", "stopped on purpose", None)
    hub.db().execute("UPDATE daily SET state='idle'")
    assert "asleep" in card(hub, "deb")["off"]
    assert hub.alerts() == []
    hub.load_tick(now)
    assert not hub.db().execute("SELECT 1 FROM load_samples WHERE node='deb'").fetchall()


def test_http_open_reports_but_mode_needs_a_login(hub):
    import threading
    api = sched.Api(("127.0.0.1", 0), hub)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{api.server_address[1]}"

    def call(path, body=None, token=None):
        req = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None,
                                     {"X-Nomad-Token": token} if token else {})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    try:
        assert call("/heat/dingo", {"cap_pct": 70})["target"] == 75
        assert call("/heat")["laptops"]["dingo"]["cap_pct"] == 70
        with pytest.raises(urllib.error.HTTPError) as e:
            call("/heat", {"mode": "sprint"})
        assert e.value.code in (401, 403) and call("/heat")["mode"] == "normal"
        with mock.patch.object(api, "check_token", return_value="fred"):
            assert call("/heat", {"mode": "sprint", "seconds": 3600}, "t")["mode"] == "sprint"
    finally:
        api.shutdown()
        api.server_close()


def test_idle_watcher_battery_reading_is_kept(hub):
    hub.daily_report("deb", {"state": "idle", "battery_health": {"full": 73, "design": 80, "cycles": 253}})
    assert heathub.battery_view(hub)[0]["cycles"] == 253
    assert "battery_health" not in hub.db().execute("SELECT report FROM daily").fetchone()[0]
