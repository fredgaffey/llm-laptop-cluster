import os
import tempfile
import unittest

from lb.power import Policy, linux_on_ac, parse_pmset

# Real readouts captured 2026-12-21.
PMSET_AC = """Now drawing from 'AC Power'
 -InternalBattery-0 (id=25559139)	100%; charged; 0:00 remaining present: true
"""
PMSET_BATT = """Now drawing from 'Battery Power'
 -InternalBattery-0 (id=25559139)	97%; discharging; 6:12 remaining present: true
"""


def alloc(id, origin=None, status="running", desired="run", battery_ok=False):
    meta = {}
    if origin:
        meta["lb_origin"] = origin
    if battery_ok:
        meta["lb_battery_ok"] = "true"
    return {"ID": id, "ClientStatus": status, "DesiredStatus": desired, "Job": {"Meta": meta}}


class PmsetTest(unittest.TestCase):
    def test_ac(self):
        self.assertTrue(parse_pmset(PMSET_AC))

    def test_battery(self):
        self.assertFalse(parse_pmset(PMSET_BATT))


class LinuxPowerTest(unittest.TestCase):
    def make(self, supplies):
        root = tempfile.mkdtemp()
        for name, kind, online in supplies:
            os.makedirs(f"{root}/{name}")
            open(f"{root}/{name}/type", "w").write(kind + "\n")
            if online is not None:
                open(f"{root}/{name}/online", "w").write(online + "\n")
        return root

    def test_deb_plugged_in(self):  # deb's real layout
        root = self.make([("ACAD", "Mains", "1"), ("BAT1", "Battery", None),
                          ("ucsi-1", "USB", "0"), ("ucsi-2", "USB", "0")])
        self.assertTrue(linux_on_ac(root))

    def test_deb_unplugged(self):
        root = self.make([("ACAD", "Mains", "0"), ("BAT1", "Battery", None),
                          ("ucsi-1", "USB", "0")])
        self.assertFalse(linux_on_ac(root))

    def test_usb_c_charging(self):
        root = self.make([("ACAD", "Mains", "0"), ("BAT1", "Battery", None), ("ucsi-1", "USB", "1")])
        self.assertTrue(linux_on_ac(root))

    def test_desktop_without_battery(self):
        self.assertTrue(linux_on_ac(self.make([])))


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.p = Policy("deb", grace=60)
        self.allocs = [alloc("own", origin="deb"), alloc("mac-job", origin="fred-mac"),
                       alloc("unknown"), alloc("tunnel", origin="fred-mac", battery_ok=True),
                       alloc("done", origin="fred-mac", status="complete"),
                       alloc("stopping", origin="fred-mac", desired="stop")]

    def test_ac_accepts_any(self):
        self.assertEqual(self.p.step(0, True, self.allocs), ("any", []))

    def test_battery_tags_immediately_but_waits_to_stop(self):
        self.assertEqual(self.p.step(0, False, self.allocs), ("deb", []))
        self.assertEqual(self.p.step(59, False, self.allocs), ("deb", []))

    def test_after_grace_stops_only_foreign_active_jobs(self):
        self.p.step(0, False, self.allocs)
        accepts, stop = self.p.step(60, False, self.allocs)
        self.assertEqual(accepts, "deb")
        self.assertEqual(sorted(stop), ["mac-job", "unknown"])

    def test_plug_wiggle_resets_grace(self):
        self.p.step(0, False, self.allocs)
        self.p.step(30, True, self.allocs)           # plugged back in
        self.assertEqual(self.p.step(70, False, self.allocs), ("deb", []))  # grace restarts
        self.assertEqual(sorted(self.p.step(130, False, self.allocs)[1]), ["mac-job", "unknown"])


if __name__ == "__main__":
    unittest.main()
