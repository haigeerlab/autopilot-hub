"""Tests for the retained `checkup.yamlsub` YAML subset parser."""
import os
import unittest

from checkup.yamlsub import YamlSubsetError, load, loads

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
WF = os.path.join(FIXTURES, "workflows")


class YamlSubsetTest(unittest.TestCase):
    def test_interface_example_parses(self):
        d = load(os.path.join(FIXTURES, "yaml", "interface.example.yml"))
        self.assertEqual(d["entries"]["check"]["run"], "/bin/bash scripts/validate.sh")
        self.assertEqual(d["entries"]["verify"]["timeout_minutes"], 20)

    def test_block_scalar_and_flow(self):
        d = loads("run: |\n  a\n  b\nlist: [1, two]\nm: {x: true}\n")
        self.assertEqual(d, {"run": "a\nb\n", "list": [1, "two"], "m": {"x": True}})

    def test_anchors_and_tabs_are_rejected(self):
        for text in ("a: &x 1\n", "a:\n\tb: 1\n", "a: 1\na: 2\n"):
            with self.assertRaises(YamlSubsetError):
                loads(text)

    def test_all_recorded_workflows_load(self):
        for f in os.listdir(WF):
            if f.endswith(".yml"):
                self.assertIsInstance(load(os.path.join(WF, f)), dict, f)


if __name__ == "__main__":
    unittest.main()
