"""Tests for deterministic single-user `solo-release` runner and CLI integration."""
import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from pipeline.solo import (
    RELOAD_NOTICE,
    SoloReleaseError,
    _default_notifier,
    _default_push_tag,
    _default_runner,
    load_steps,
    normalize_version,
    run_solo,
)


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


def make_repo(parent, iface=INTERFACE_YAML, *, with_git=True):
    root = Path(parent) / "repo"
    root.mkdir(parents=True, exist_ok=True)
    if iface is not None:
        autopr = root / ".github" / "autopr"
        autopr.mkdir(parents=True, exist_ok=True)
        (autopr / "interface.yml").write_text(iface, encoding="utf-8")
    if with_git:
        subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "Tester"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.invalid"], check=True)
        (root / "README.md").write_text("demo\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True)
    return root


class SoloReleaseTest(unittest.TestCase):
    def test_version_normalization_and_validation(self):
        self.assertEqual(normalize_version("1.2.3"), ("1.2.3", "v1.2.3"))
        self.assertEqual(normalize_version("v0.16.1-rc1"), ("0.16.1-rc1", "v0.16.1-rc1"))
        self.assertEqual(normalize_version("0.17.0-alpha.1+build.2"), ("0.17.0-alpha.1+build.2", "v0.17.0-alpha.1+build.2"))
        for bad in ("", "latest", "1.2", "1.2.3-..", "1.2.3-a..b", 123):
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
            self.assertRegex(result["target"], r"^[0-9a-f]{40}$")
            self.assertEqual([s["id"] for s in result["steps"]], [
                "check", "release_prepare", "release_publish",
                "install_local", "verify_install", "release_record",
            ])
            self.assertEqual(ran, [])
            self.assertEqual(result["notice"], RELOAD_NOTICE)

    def test_execute_runs_in_order_pushes_tag_waits_release_and_notifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            expected_sha = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
            ).strip().lower()
            events = []

            def runner(cmd, cwd, env):
                events.append((
                    "run", cmd, env["AUTOPILOT_RELEASE_VERSION"],
                    env["AUTOPILOT_RELEASE_TARGET"], str(cwd),
                ))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def push_tag(repo_path, tag):
                events.append(("push_tag", str(repo_path), tag))
                return True, "tag-pushed"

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
                push_tag=push_tag,
                wait_release=wait_release,
                notifier=notifier,
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["target"], expected_sha)
            self.assertEqual(result["completed_steps"], [
                "check", "release_prepare", "release_publish", "push_tag",
                "install_local", "verify_install", "release_record",
            ])
            resolved_root = str(root.resolve())
            self.assertEqual(events, [
                ("run", "echo check", "2.1.0", expected_sha, resolved_root),
                ("run", "echo prepare", "2.1.0", expected_sha, resolved_root),
                ("run", "echo publish", "2.1.0", expected_sha, resolved_root),
                ("push_tag", resolved_root, "v2.1.0"),
                ("wait", "v2.1.0", 120),
                ("run", "echo install", "2.1.0", expected_sha, resolved_root),
                ("run", "echo verify", "2.1.0", expected_sha, resolved_root),
                ("run", "echo record", "2.1.0", expected_sha, resolved_root),
                ("notify", "发版 v2.1.0 完成", RELOAD_NOTICE),
            ])

    def test_push_tag_failure_stops_before_wait_or_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            ran = []

            def runner(cmd, cwd, env):
                ran.append(cmd)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            result = run_solo(
                root,
                "1.0.2",
                execute=True,
                skip_check=True,
                runner=runner,
                push_tag=lambda repo_path, tag: (False, "push rejected"),
                wait_release=lambda repo_path, tag, sec: self.fail("wait_release should not run"),
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result["failed_step"], "push_tag")
            self.assertEqual(result["completed_steps"], ["release_prepare", "release_publish"])
            self.assertEqual(ran, ["echo prepare", "echo publish"])
            self.assertIn("push rejected", result["detail"])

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

    def test_missing_interface_or_non_git_raises_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            non_git = make_repo(Path(tmp) / "non_git", with_git=False)
            with self.assertRaises(SoloReleaseError):
                run_solo(non_git, "1.0.0", execute=False)
            missing_root = make_repo(Path(tmp) / "missing_iface", iface=None, with_git=False)
            with self.assertRaises(SoloReleaseError):
                load_steps(missing_root)
            partial_root = make_repo(
                Path(tmp) / "partial_iface",
                iface="schema: 1\nentries:\n  check:\n    run: ok\n",
                with_git=False,
            )
            with self.assertRaises(SoloReleaseError):
                load_steps(partial_root)

    def test_cli_solo_release_dry_run_json(self):
        spec = importlib.util.spec_from_file_location(
            "autopilot_plugin_cli_solo",
            Path(__file__).resolve().parents[1] / "plugins" / "autopilot" / "scripts" / "cli.py",
        )
        assert spec is not None and spec.loader is not None
        plugin_cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin_cli)
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = plugin_cli.main([
                    "solo-release", "--repo", str(root), "--repo-slug", "haigeerlab/example",
                    "--version", "1.2.3", "--json",
                ])
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["mode"], "dry-run")
            self.assertEqual(payload["tag"], "v1.2.3")
            self.assertRegex(payload["target"], r"^[0-9a-f]{40}$")

    def test_default_push_tag_handles_missing_origin_bare_remote_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = make_repo(tmp_path / "work")
            self.assertEqual(_default_push_tag(root, "v1.0.0"), (True, "no-origin-skipped"))

            bare = tmp_path / "remote.git"
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(bare)], check=True)
            subprocess.run(["git", "-C", str(root), "tag", "-a", "v1.0.0", "-m", "v1.0.0"], check=True)
            self.assertEqual(_default_push_tag(root, "v1.0.0"), (True, "tag-pushed"))

            pushed = subprocess.check_output(
                ["git", "-C", str(bare), "tag", "-l", "v1.0.0"], text=True
            ).strip()
            self.assertEqual(pushed, "v1.0.0")

            subprocess.run(["git", "-C", str(root), "remote", "set-url", "origin", str(tmp_path / "missing.git")], check=True)
            ok, detail = _default_push_tag(root, "v1.0.0")
            self.assertFalse(ok)
            self.assertTrue(detail)

    def test_default_runner_restores_default_sighup_for_child(self):
        if not hasattr(signal, "SIGHUP"):
            self.skipTest("SIGHUP not available")
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            previous = signal.getsignal(signal.SIGHUP)
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            try:
                cmd = f'{sys.executable} -c "import signal; print(signal.getsignal(signal.SIGHUP) == signal.SIG_DFL)"'
                proc = _default_runner(cmd, root, dict(os.environ))
            finally:
                signal.signal(signal.SIGHUP, previous)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "True")

    def test_default_notifier_passes_title_and_message_via_argv(self):
        from unittest.mock import patch
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return SimpleNamespace(returncode=0)

        with patch("pipeline.solo.sys.platform", "darwin"), patch("pipeline.solo.subprocess.run", side_effect=fake_run):
            _default_notifier('Title "A"\nB', 'Msg "C"\nD\\E')
        self.assertEqual(len(calls), 1)
        argv = calls[0][0]
        self.assertEqual(argv[0:2], ["osascript", "-e"])
        self.assertIn("on run argv", argv[2])
        self.assertEqual(argv[3:], ['Title "A"\nB', 'Msg "C"\nD\\E'])


if __name__ == "__main__":
    unittest.main()
