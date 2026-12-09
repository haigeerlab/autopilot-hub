"""Tests for deterministic single-user `solo-release` runner and CLI integration."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from orchestrator import cli
from pipeline.solo import RELOAD_NOTICE, SoloReleaseError, load_steps, normalize_version, run_solo


INTERFACE_YAML = """schema: 1
entries:
  check:
    run: "echo check"
  release_prepare:
    run: "echo prepare"
  release_publish:
    run: "echo publish"
  install_local:
    run: "echo install"
  verify_install:
    run: "echo verify"
  release_record:
    run: "echo record"
"""


def make_repo(parent, iface=INTERFACE_YAML):
    root = Path(parent) / "repo"
    root.mkdir(parents=True, exist_ok=True)
    if iface is not None:
        autopr = root / ".github" / "autopr"
        autopr.mkdir(parents=True, exist_ok=True)
        (autopr / "interface.yml").write_text(iface, encoding="utf-8")
    return root


class SoloReleaseTest(unittest.TestCase):
    def test_version_normalization_and_validation(self):
        self.assertEqual(normalize_version("1.2.3"), ("1.2.3", "v1.2.3"))
        self.assertEqual(normalize_version("v0.16.1-rc1"), ("0.16.1-rc1", "v0.16.1-rc1"))
        for bad in ("", "latest", "1.2", 123):
            with self.assertRaises(SoloReleaseError):
                normalize_version(bad)

    def test_dry_run_previews_all_steps_without_executing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            ran = []
            result = run_solo(
                root,
                "1.0.0",
                execute=False,
                runner=lambda cmd, cwd, env: ran.append(cmd) or SimpleNamespace(returncode=0),
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["mode"], "dry-run")
            self.assertEqual([s["id"] for s in result["steps"]], [
                "check", "release_prepare", "release_publish",
                "install_local", "verify_install", "release_record",
            ])
            self.assertEqual(ran, [])
            self.assertEqual(result["notice"], RELOAD_NOTICE)

    def test_execute_runs_in_order_waits_release_and_notifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            events = []

            def runner(cmd, cwd, env):
                events.append(("run", cmd, env["AUTOPILOT_RELEASE_VERSION"], str(cwd)))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def wait_release(repo_path, tag, sec):
                events.append(("wait", tag, sec))
                return True, "release-visible"

            def notifier(title, msg):
                events.append(("notify", title, msg))

            result = run_solo(
                root,
                "v2.1.0",
                execute=True,
                wait_release_sec=120,
                runner=runner,
                wait_release=wait_release,
                notifier=notifier,
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["completed_steps"], [
                "check", "release_prepare", "release_publish",
                "install_local", "verify_install", "release_record",
            ])
            self.assertEqual(events, [
                ("run", "echo check", "2.1.0", str(root.resolve())),
                ("run", "echo prepare", "2.1.0", str(root.resolve())),
                ("run", "echo publish", "2.1.0", str(root.resolve())),
                ("wait", "v2.1.0", 120),
                ("run", "echo install", "2.1.0", str(root.resolve())),
                ("run", "echo verify", "2.1.0", str(root.resolve())),
                ("run", "echo record", "2.1.0", str(root.resolve())),
                ("notify", "发版 v2.1.0 完成", RELOAD_NOTICE),
            ])

    def test_skip_check_and_fail_fast_before_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            ran = []

            def runner(cmd, cwd, env):
                ran.append(cmd)
                rc = 1 if cmd == "echo prepare" else 0
                return SimpleNamespace(returncode=rc, stdout="", stderr="changelog missing")

            result = run_solo(root, "1.0.1", execute=True, skip_check=True, runner=runner)
            self.assertFalse(result["ok"])
            self.assertEqual(result["failed_step"], "release_prepare")
            self.assertEqual(ran, ["echo prepare"])
            self.assertEqual(result["completed_steps"], [])
            self.assertIn("changelog missing", result["detail"])

    def test_missing_interface_or_entry_raises_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_root = make_repo(tmp, iface=None)
            with self.assertRaises(SoloReleaseError):
                load_steps(missing_root)
            partial_root = make_repo(tmp, iface="schema: 1\nentries:\n  check:\n    run: ok\n")
            with self.assertRaises(SoloReleaseError):
                load_steps(partial_root)

    def test_cli_solo_release_dry_run_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = cli.main([
                    "solo-release", "--repo", "haigeerlab/example",
                    "--version", "1.2.3", "--checkout", str(root), "--json",
                ])
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["mode"], "dry-run")
            self.assertEqual(payload["tag"], "v1.2.3")


if __name__ == "__main__":
    unittest.main()
