"""End-to-end t4-guard tests for version-bump-only and RELEASING docs."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

evaluate_t4_guard = None
make_base_checkout = None
make_snapshot = None


def setUpModule():
    global evaluate_t4_guard, make_base_checkout, make_snapshot
    from test_t4_guard import make_base_checkout as _base
    from test_t4_guard import make_snapshot as _snap

    from rules.t4_guard import evaluate_t4_guard as _eval
    evaluate_t4_guard = _eval
    make_base_checkout = _base
    make_snapshot = _snap


class VersionBumpGuardTest(unittest.TestCase):
    def test_version_bump_only_and_releasing_doc_pass_t4_guard_with_auto_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            bump_patch = '@@ -2,3 +2,3 @@\n   "name": "demo",\n-  "version": "0.1.0",\n+  "version": "0.1.1",\n'
            ok_files = [
                {"filename": ".claude-plugin/plugin.json", "status": "modified", "additions": 1, "deletions": 1, "patch": bump_patch},
                {"filename": "package.json", "status": "modified", "additions": 1, "deletions": 1, "patch": bump_patch},
                {"filename": "CHANGELOG.md", "status": "modified", "additions": 2, "deletions": 0, "patch": "@@ -1 +1,3 @@\n+## 0.1.1\n+- fix: ok\n"},
                {"filename": "RELEASING.md", "status": "modified", "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-a\n+b\n"},
            ]
            ok_res = evaluate_t4_guard(make_snapshot(base, files=ok_files, auto_merge={"enabled_by": {"login": "maintainer"}}))
            self.assertTrue(ok_res["ok"], ok_res)
            self.assertFalse(ok_res["t4"])
            self.assertEqual(ok_res["reason"], "non-t4")

            for bad_patch in (
                '@@ -2,3 +2,3 @@\n-    "version": "0.1.0",\n+    "version": "0.1.1",\n',
                '@@ -2,3 +2,3 @@\n-  "version": "0.2.0",\n+  "version": "0.1.9",\n',
            ):
                with self.subTest(bad_patch=bad_patch):
                    bad_files = [{"filename": "package.json", "status": "modified", "additions": 1, "deletions": 1, "patch": bad_patch}]
                    bad_res = evaluate_t4_guard(make_snapshot(base, files=bad_files, auto_merge={"enabled_by": {"login": "maintainer"}}))
                    self.assertFalse(bad_res["ok"])
                    self.assertTrue(bad_res["t4"])
                    self.assertEqual(bad_res["reason"], "t4-auto-merge-queued")


if __name__ == "__main__":
    unittest.main()
