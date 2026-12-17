"""Unit tests for the cross-repo true-ratchet rule `rules/hygiene_budget.py`."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def write_lines(path: Path, count: int, prefix: str = "x = 1") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"{prefix}  # {i}" for i in range(1, count + 1)) + "\n", encoding="utf-8")


def init_git(root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=root, check=True)


def commit_all(root: Path, message: str) -> None:
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", message], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run_cli(*argv: str) -> tuple[int, str]:
    from rules import hygiene_budget as hb

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = hb.main(list(argv))
    return rc, out.getvalue()


class HygieneBudgetTest(unittest.TestCase):
    def test_pr_files_small_files_pass_and_exempt_ignored_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "base"
            write_lines(base / "src/app.py", 100)
            write_lines(base / "tests/test_app.py", 120)
            write_lines(base / "plugins/kb/scripts/vendor/upstream.py", 900)
            write_lines(base / "research/big.md", 900, prefix="line")

            pr_files = root / "files.json"
            pr_files.write_text(json.dumps([
                {"filename": "src/new_helper.py", "status": "added", "additions": 80, "deletions": 0},
                {"filename": "plugins/kb/scripts/vendor/upstream.py", "status": "modified", "additions": 50, "deletions": 0},
                {"filename": "tests/fixtures/huge.py", "status": "added", "additions": 999, "deletions": 0},
            ]), encoding="utf-8")

            rc, out = run_cli("--pr-files", str(pr_files), "--base-dir", str(base))
            self.assertEqual(rc, 0, out)
            self.assertIn("hygiene-budget: 通过", out)
            self.assertIn("src=100", out)
            self.assertIn("tests=120", out)

    def test_pr_files_new_oversized_src_and_test_fail_with_guidance(self):
        cases = [
            ("src", "plugins/demo/scripts/big.py", 501, ("501", "500", "为什么：", "改成：")),
            ("test", "plugins/demo/tests/test-big.py", 601, ("601", "600", "为什么：", "改成：")),
        ]
        for label, rel, additions, tokens in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base = root / "base"
                base.mkdir()
                pr_files = root / "files.json"
                pr_files.write_text(json.dumps([
                    {"filename": rel, "status": "added", "additions": additions, "deletions": 0},
                ]), encoding="utf-8")

                rc, out = run_cli("--pr-files", str(pr_files), "--base-dir", str(base))
                self.assertEqual(rc, 1, out)
                for tok in tokens:
                    self.assertIn(tok, out)

    def test_pr_files_true_ratchet_allows_shrink_and_blocks_net_growth(self):
        cases = [
            ("same-size", 5, 5, 0),
            ("shrunk", 2, 12, 0),
            ("bloated", 5, 2, 1),
        ]
        for label, add, dele, expected_rc in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base = root / "base"
                write_lines(base / "plugins/spec-guard/hooks/project_config.py", 1343)
                pr_files = root / "files.json"
                pr_files.write_text(json.dumps([
                    {
                        "filename": "plugins/spec-guard/hooks/project_config.py",
                        "status": "modified",
                        "additions": add,
                        "deletions": dele,
                    },
                ]), encoding="utf-8")

                rc, out = run_cli("--pr-files", str(pr_files), "--base-dir", str(base))
                self.assertEqual(rc, expected_rc, out)
                if expected_rc == 1:
                    self.assertIn("存量超限文件继续膨胀", out)

    def test_pr_files_renamed_inherits_previous_filename_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "base"
            write_lines(base / "tests/old_big.py", 700)
            pr_files = root / "files.json"
            pr_files.write_text(json.dumps([
                {
                    "filename": "tests/new_big.py",
                    "previous_filename": "tests/old_big.py",
                    "status": "renamed",
                    "additions": 2,
                    "deletions": 2,
                },
            ]), encoding="utf-8")

            rc, out = run_cli("--pr-files", str(pr_files), "--base-dir", str(base))
            self.assertEqual(rc, 0, out)

    def test_repo_diff_true_ratchet_and_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_git(root)
            legacy = root / "plugins/demo/scripts/legacy.py"
            write_lines(legacy, 650)
            commit_all(root, "init legacy")

            rc_skip, out_skip = run_cli("--repo", str(root), "--diff", "--base", "main")
            self.assertEqual(rc_skip, 0, out_skip)
            self.assertIn("SKIPPED", out_skip)

            # Edit legacy without net line growth -> allowed by true ratchet.
            lines = legacy.read_text(encoding="utf-8").splitlines()
            lines[0] = "x = 2  # edited"
            legacy.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rc_same, out_same = run_cli("--repo", str(root), "--diff", "--base", "main")
            self.assertEqual(rc_same, 0, out_same)

            # Grow legacy by 1 line -> blocked.
            legacy.write_text(legacy.read_text(encoding="utf-8") + "x = 3\n", encoding="utf-8")
            rc_grow, out_grow = run_cli("--repo", str(root), "--diff", "--base", "main")
            self.assertEqual(rc_grow, 1, out_grow)
            self.assertIn("legacy.py", out_grow)

            # New oversized test file -> blocked.
            write_lines(root / "tests/test_new_big.py", 605)
            rc_new, out_new = run_cli("--repo", str(root), "--diff", "--base", "main")
            self.assertEqual(rc_new, 1, out_new)
            self.assertIn("test_new_big.py", out_new)

    def test_warn_only_exits_zero_with_marker_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_lines(root / "src/huge.ts", 510, prefix="export const n = 1;")
            rc, out = run_cli("--repo", str(root), "--all", "--warn-only")
            self.assertEqual(rc, 0, out)
            self.assertIn("WARN_ONLY", out)
            self.assertIn("src=510", out)


if __name__ == "__main__":
    unittest.main()
