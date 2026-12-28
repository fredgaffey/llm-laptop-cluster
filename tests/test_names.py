"""Advice on job names: clear names pass quietly, unclear ones get a hint."""
import unittest

from lb.submit import name_hints


class NameHintTest(unittest.TestCase):
    def test_clear_names_are_quiet(self):
        for name, kind in (("relift-check-structs-2of8", "relift-check"), ("hbc2js-hunt-loops-c12", "hbc2js-hunt"),
                           ("lb-replay-24dec-2of4", "lb-replay"), ("flex-h17-tpu", "flex-h17")):
            self.assertEqual(name_hints(name, kind), [], name)

    def test_unclear_names_get_one_hint(self):
        for name in (None, "bash", "python3", "plc-synth", "mytests", "plcy-1797858000-2"):
            self.assertEqual(len(name_hints(name, None)), 1, name)

    def test_a_kind_per_piece_is_pointed_out(self):
        self.assertIn("--kind hunttry", name_hints("hbc2js-hunt-try-r3-1", "hunttry-r3-1")[0])


if __name__ == "__main__":
    unittest.main()
