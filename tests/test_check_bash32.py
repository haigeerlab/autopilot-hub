"""Tests for rules/check_bash32.py (plugin standard C5)."""
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rules import check_bash32 as cb


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class CheckBash32Test(unittest.TestCase):
    def run_on(self, files):
        with tempfile.TemporaryDirectory() as root:
            for rel, text in files.items():
                write(root, rel, text)
            return cb.check(root)

    def test_clean_scripts_pass(self):
        self.assertEqual(self.run_on({
            "scripts/ok.sh": "#!/bin/bash\nVAR=1\necho \"${VAR}中文\"\ngrep -q foo <<<\"$(printf bar)\"\nfalse || grep -q foo file.txt\nsed -i '' 's/a/b/' file.txt\n",
            "scripts/comment.sh": "# declare -A map\n# echo foo | grep -q bar\n# sed -i 's/a/b/' f\n",
            "docs/note.md": "sed -i 's/a/b/' file\n",
        }), [])

    def test_bad_patterns_and_extensionless_shebang_are_caught(self):
        errors = self.run_on({
            "scripts/bad.sh": "#!/bin/bash\necho \"$FOO中文\"\ncat x | grep -q y\ndeclare -A map\nsed -i 's/a/b/' f\n",
            "bin/wrapper": "#!/usr/bin/env bash\nmapfile -t arr < file\n",
        })
        self.assertEqual(len(errors), 5, errors)
        self.assertTrue(any("吞字节" in e for e in errors))
        self.assertTrue(any("SIGPIPE" in e for e in errors))
        self.assertTrue(any("Bash 4+" in e for e in errors))
        self.assertTrue(any("sed -i" in e for e in errors))
        self.assertTrue(any("bin/wrapper:2" in e for e in errors))

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as root:
            write(root, "scripts/good.sh", "#!/bin/bash\necho ok\n")
            ok = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "rules", "check_bash32.py"), "--repo", root],
                                capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            write(root, "scripts/bad.sh", "#!/bin/bash\nreadarray -t a\n")
            bad = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "rules", "check_bash32.py"), "--repo", root],
                                 capture_output=True, text=True)
            self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        missing = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "rules", "check_bash32.py"), "--repo", "/nonexistent/path/xyz"],
                                 capture_output=True, text=True)
        self.assertEqual(missing.returncode, 2)


if __name__ == "__main__":
    unittest.main()
