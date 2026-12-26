"""End-to-end t4-guard tests for version-bump-only and RELEASING docs."""
import difflib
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


def _make_patch(old_text, new_text, context=3):
    diff_lines = list(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), n=context, lineterm=""))
    return "\n".join(diff_lines[2:]) + "\n" if len(diff_lines) > 2 else ""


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

    def test_pyproject_version_bump_only_allow_and_fail_closed_cases(self):
        from risk.tiers import classify, load_templates

        templates = load_templates()
        project_old = (
            "[build-system]\n"
            'requires = ["setuptools>=68"]\n'
            'build-backend = "setuptools.build_meta"\n'
            "\n"
            "[project]\n"
            'name = "demo"\n'
            'version = "0.1.8"\n'
            'description = "ok"\n'
            'requires-python = ">=3.10"\n'
        )
        project_new = project_old.replace('version = "0.1.8"', 'version = "0.1.9"')
        project_patch = _make_patch(project_old, project_new)

        poetry_old = (
            "[tool.poetry]\n"
            'name = "demo"\n'
            'version = "1.2.3"\n'
            'description = "ok"\n'
        )
        poetry_new = poetry_old.replace('version = "1.2.3"', 'version = "1.2.4"')
        poetry_patch = _make_patch(poetry_old, poetry_new)

        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            for rel, old_text, patch in (
                ("pyproject.toml", project_old, project_patch),
                ("pyproject.toml", poetry_old, poetry_patch),
                ("sub/pyproject.toml", project_old, project_patch),
            ):
                with self.subTest(path=rel, starts=patch.splitlines()[0]):
                    target = Path(base) / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(old_text, encoding="utf-8")
                    files = [{"filename": rel, "status": "modified", "additions": 1, "deletions": 1, "patch": patch, "mode_unchanged": True}]
                    cls_res = classify(files, templates, base_root=base)
                    self.assertEqual(cls_res["tier"], "T2", cls_res)
                    self.assertTrue(cls_res["auto_merge_eligible"])
                    self.assertFalse(cls_res["stop"])
                    guard_res = evaluate_t4_guard(
                        make_snapshot(base, files=files, auto_merge={"enabled_by": {"login": "maintainer"}})
                    )
                    self.assertTrue(guard_res["ok"], guard_res)
                    self.assertFalse(guard_res["t4"])
                    self.assertEqual(guard_res["reason"], "non-t4")

            # Missing/changed mode or backslash path must fail closed.
            from risk.pyproject_bump import (
                _scan_toml_prefix_section,
                verify_pyproject_mode_unchanged,
                verify_pyproject_version_bump,
            )

            # Escaped quote handling inside _scan_toml_prefix_section (also covers py3.9/3.10 fallback path).
            self.assertEqual(_scan_toml_prefix_section(["[project]", 'desc = "a\\"b"']), "[project]")
            self.assertEqual(_scan_toml_prefix_section(["[project]", 'desc = "a\\"[x"']), "[project]")
            self.assertEqual(_scan_toml_prefix_section(["[project]", 'desc = "a\\"]x"']), "[project]")
            self.assertEqual(
                _scan_toml_prefix_section(["[project]", 'desc = "a\\"[\\""', "[tool.ruff]"]),
                "__other__",
            )
            self.assertIsNone(_scan_toml_prefix_section(["[project]", 'desc = "a\\"']))
            self.assertEqual(_scan_toml_prefix_section(["[project]", 'desc = "ok\\\\"']), "[project]")
            self.assertEqual(
                _scan_toml_prefix_section(["[project]", 'desc = "escaped \\"[tool.ruff]\\""']),
                "[project]",
            )
            esc_old = "[project]\n" + 'desc = "a\\"[\\""\n' + 'version = "0.1.8"\n'
            esc_new = esc_old.replace('version = "0.1.8"', 'version = "0.1.9"')
            esc_patch = _make_patch(esc_old, esc_new)
            self.assertEqual(
                classify(
                    [{"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": esc_patch}],
                    templates,
                )["tier"],
                "T2",
            )
            esc_bad_old = "[project]\n" + 'desc = "a\\""\n' + "[tool.ruff]\n" + 'version = "0.1.8"\n'
            esc_bad_new = esc_bad_old.replace('version = "0.1.8"', 'version = "0.1.9"')
            esc_bad_patch = _make_patch(esc_bad_old, esc_bad_new)
            self.assertEqual(
                classify(
                    [{"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": esc_bad_patch}],
                    templates,
                )["tier"],
                "T4",
            )

            # When base_root is provided, unreadable/missing/oversized/non-UTF-8 base files must fail closed (never fallback to patch-only).
            empty_base = Path(tmp) / "empty_base"
            empty_base.mkdir(exist_ok=True)
            self.assertIsNone(
                verify_pyproject_version_bump("pyproject.toml", poetry_patch, str(empty_base), mode_unchanged=True)
            )
            bad_utf8_base = Path(tmp) / "bad_utf8_base"
            bad_utf8_base.mkdir(exist_ok=True)
            (bad_utf8_base / "pyproject.toml").write_bytes(b"\xff\xfe[tool.poetry]\n")
            self.assertIsNone(
                verify_pyproject_version_bump("pyproject.toml", poetry_patch, str(bad_utf8_base), mode_unchanged=True)
            )
            oversized_base = Path(tmp) / "oversized_base"
            oversized_base.mkdir(exist_ok=True)
            (oversized_base / "pyproject.toml").write_text(poetry_old + "#" + ("x" * (260 * 1024)), encoding="utf-8")
            self.assertIsNone(
                verify_pyproject_version_bump("pyproject.toml", poetry_patch, str(oversized_base), mode_unchanged=True)
            )

            (Path(base) / "pyproject.toml").write_text(project_old, encoding="utf-8")
            self.assertEqual(
                classify([{"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": project_patch}], templates, base_root=base)["tier"],
                "T4",
            )
            self.assertEqual(
                classify([{"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": project_patch, "mode_unchanged": False}], templates, base_root=base)["tier"],
                "T4",
            )
            self.assertIsNone(
                verify_pyproject_version_bump("dir\\sub/pyproject.toml", project_patch, base, mode_unchanged=True)
            )
            bs_res = classify(
                [{"filename": "dir\\sub/pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": project_patch, "mode_unchanged": True}],
                templates,
                base_root=base,
            )
            self.assertFalse(bs_res["auto_merge_eligible"])
            self.assertEqual(bs_res["tier"], "T3")
            self.assertTrue(
                verify_pyproject_mode_unchanged(
                    {"truncated": False, "tree": [{"path": "pyproject.toml", "type": "blob", "mode": "100644"}]},
                    {"truncated": False, "tree": [{"path": "pyproject.toml", "type": "blob", "mode": "100644"}]},
                    "pyproject.toml",
                )
            )
            for bt, ht in (
                ({"truncated": False, "tree": [{"path": "pyproject.toml", "type": "blob", "mode": "100644"}]},
                 {"truncated": False, "tree": [{"path": "pyproject.toml", "type": "blob", "mode": "100755"}]}),
                ({"truncated": False, "tree": [{"path": "pyproject.toml", "type": "blob", "mode": "120000"}]},
                 {"truncated": False, "tree": [{"path": "pyproject.toml", "type": "blob", "mode": "120000"}]}),
                ({"truncated": True, "tree": [{"path": "pyproject.toml", "type": "blob", "mode": "100644"}]},
                 {"truncated": False, "tree": [{"path": "pyproject.toml", "type": "blob", "mode": "100644"}]}),
                ({"truncated": False, "tree": []},
                 {"truncated": False, "tree": [{"path": "pyproject.toml", "type": "blob", "mode": "100644"}]}),
            ):
                self.assertFalse(verify_pyproject_mode_unchanged(bt, ht, "pyproject.toml"))

            # Without base_root: old_start == 4 fails closed (T4), old_start == 1 ([tool.poetry]) passes (T2).
            self.assertEqual(
                classify([{"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": project_patch}], templates)["tier"],
                "T4",
            )
            self.assertEqual(
                classify([{"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": poetry_patch}], templates)["tier"],
                "T2",
            )

            # Multiline string attack: delimiters outside the -U3 hunk window must stay T4 with and without base_root.
            sneaky_old = (
                "[project]\n"
                'name = "demo"\n'
                'version = "0.1.0"\n'
                'description = """\n'
                "line 5\n"
                "line 6\n"
                "line 7\n"
                "line 8\n"
                "line 9\n"
                "line 10\n"
                "line 11\n"
                "[project]\n"
                'name = "fake"\n'
                'version = "0.1.8"\n'
                "line 15\n"
                "line 16\n"
                "line 17\n"
                "line 18\n"
                "line 19\n"
                '"""\n'
            )
            sneaky_new = sneaky_old.replace('version = "0.1.8"', 'version = "0.1.9"')
            sneaky_patch = _make_patch(sneaky_old, sneaky_new)
            (Path(base) / "pyproject.toml").write_text(sneaky_old, encoding="utf-8")
            sneaky_files = [{"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": sneaky_patch, "mode_unchanged": True}]
            self.assertEqual(classify(sneaky_files, templates, base_root=base)["tier"], "T4")
            self.assertEqual(classify(sneaky_files, templates)["tier"], "T4")
            sneaky_guard = evaluate_t4_guard(
                make_snapshot(base, files=sneaky_files, auto_merge={"enabled_by": {"login": "maintainer"}})
            )
            self.assertFalse(sneaky_guard["ok"])
            self.assertEqual(sneaky_guard["reason"], "t4-auto-merge-queued")

            (Path(base) / "pyproject.toml").write_text(project_old, encoding="utf-8")
            combo = classify(
                [
                    {"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": project_patch, "mode_unchanged": True},
                    {"filename": "CHANGELOG.md", "status": "modified", "additions": 2, "deletions": 0, "patch": "@@ -1 +1,3 @@\n+## 0.1.9\n+- fix: ok\n"},
                    {"filename": "src/app.py", "status": "modified", "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-a = 1\n+a = 2\n"},
                ],
                templates,
                base_root=base,
            )
            self.assertEqual(combo["tier"], "T2")
            self.assertTrue(combo["auto_merge_eligible"])

            with_lock = classify(
                [
                    {"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": project_patch, "mode_unchanged": True},
                    {"filename": "uv.lock", "status": "modified", "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-a\n+b\n"},
                ],
                templates,
                base_root=base,
            )
            self.assertEqual(with_lock["tier"], "T3")
            self.assertFalse(with_lock["auto_merge_eligible"])

            repo_locked = classify(
                [{"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1, "patch": project_patch, "mode_unchanged": True}],
                templates,
                config={"T4": ["pyproject.toml"]},
                base_root=base,
            )
            self.assertEqual(repo_locked["tier"], "T4")
            self.assertTrue(repo_locked["stop"])

            bad_cases = (
                ("ctx_header_only", "modified", '@@ -10,1 +10,1 @@ [project]\n-version = "0.1.8"\n+version = "0.1.9"\n'),
                ("wrong_section_deps", "modified", '@@ -1,2 +1,2 @@\n [tool.poetry.dependencies]\n-version = "1.0.0"\n+version = "1.0.1"\n'),
                ("wrong_section_ruff", "modified", '@@ -1,2 +1,2 @@\n [tool.ruff]\n-version = "1.0.0"\n+version = "1.0.1"\n'),
                ("mismatched_hunk_count", "modified", '@@ -1,9 +1,9 @@\n [project]\n-version = "0.1.8"\n+version = "0.1.9"\n'),
                ("indented_version", "modified", '@@ -1,2 +1,2 @@\n [project]\n-  version = "0.1.8"\n+  version = "0.1.9"\n'),
                ("trailing_comment", "modified", '@@ -1,2 +1,2 @@\n [project]\n-version = "0.1.8" # old\n+version = "0.1.9" # new\n'),
                ("downgrade", "modified", '@@ -1,2 +1,2 @@\n [project]\n-version = "0.2.0"\n+version = "0.1.9"\n'),
                ("same_version", "modified", '@@ -1,2 +1,2 @@\n [project]\n-version = "0.1.9"\n+version = "0.1.9"\n'),
                ("extra_change", "modified", '@@ -1,3 +1,3 @@\n [project]\n-name = "a"\n+name = "b"\n-version = "0.1.8"\n+version = "0.1.9"\n'),
                ("two_hunks", "modified", poetry_patch + '@@ -12,2 +12,2 @@\n [tool.poetry]\n-version = "1.0.0"\n+version = "1.0.1"\n'),
                ("non_modified_added", "added", poetry_patch),
                ("non_modified_renamed", "renamed", poetry_patch),
            )
            for label, status, bad_patch in bad_cases:
                with self.subTest(case=label):
                    bad_files = [{"filename": "pyproject.toml", "status": status, "additions": 1, "deletions": 1, "patch": bad_patch, "mode_unchanged": True}]
                    cls_res = classify(bad_files, templates, base_root=base)
                    self.assertEqual(cls_res["tier"], "T4", f"{label}: {cls_res}")
                    self.assertTrue(cls_res["stop"])
                    self.assertFalse(cls_res["auto_merge_eligible"])
                    guard_res = evaluate_t4_guard(
                        make_snapshot(base, files=bad_files, auto_merge={"enabled_by": {"login": "maintainer"}})
                    )
                    self.assertFalse(guard_res["ok"], f"{label}: {guard_res}")
                    self.assertTrue(guard_res["t4"])
                    self.assertEqual(guard_res["reason"], "t4-auto-merge-queued")


if __name__ == "__main__":
    unittest.main()
