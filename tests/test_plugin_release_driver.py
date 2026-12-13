"""Tests for module `plugin-release-driver` (`pipeline/drivers/plugin_driver.py` & `pipeline/solo.py`)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pipeline.drivers.plugin_driver import (  # noqa: E402
    ReleaseDriverError,
    refresh_codex_marketplace,
    run_plugin_release,
)
from pipeline.solo import SoloReleaseError, run_solo  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def init_plugin_repo(tmp: str, *, yml_text: str, plugin_name: str = "demo", dirty: bool = False) -> tuple[Path, str]:
    repo = Path(tmp) / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    (repo / ".github").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "autopilot.yml").write_text(yml_text, encoding="utf-8")
    pdir = repo / "plugins" / plugin_name / ".claude-plugin"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "plugin.json").write_text(json.dumps({"name": plugin_name, "version": "1.0.0"}), encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init: demo plugin")
    head_sha = _git(repo, "rev-parse", "HEAD")
    if dirty:
        (repo / "dirty.txt").write_text("uncommitted", encoding="utf-8")
    return repo, head_sha


YML_AUTO_CONFIRM = """version: 1
enabled: true
profile: lite
forge: github
template: plugin
takeover:
  design: reviewer
  merge: auto
  release: auto-confirm
checks:
  full: "echo check-ok"
release:
  mode: solo
  driver: plugin
  pluginDir: plugins/demo
  pluginName: demo
  manifests:
    - plugins/demo/.claude-plugin/plugin.json
  hooks:
    impact: "echo impact-hook"
    pre_prepare: "echo prepare-hook"
    post_install_verify: "echo verify-hook"
"""


class PluginReleaseDriverTest(unittest.TestCase):
    def test_dirty_worktree_blocks_before_any_hook_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = init_plugin_repo(tmp, yml_text=YML_AUTO_CONFIRM, dirty=True)
            ran = []

            def spy_runner(cmd, cwd, env):
                ran.append(cmd)
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    runner=spy_runner,
                    state_dir=Path(tmp) / "state",
                )
            self.assertEqual(ran, [])

    def test_forbidden_core_hook_overrides_rejected(self):
        for bad_hook in ("tag", "publish_wait", "record"):
            yml = f"""version: 1
enabled: true
profile: lite
forge: github
template: plugin
takeover:
  design: reviewer
  merge: auto
  release: auto-confirm
release:
  mode: solo
  driver: plugin
  pluginDir: plugins/demo
  pluginName: demo
  manifests:
    - plugins/demo/.claude-plugin/plugin.json
  hooks:
    {bad_hook}: "echo hijack"
"""
            with tempfile.TemporaryDirectory() as tmp:
                repo, _ = init_plugin_repo(tmp, yml_text=yml)
                with self.assertRaises(ReleaseDriverError):
                    run_plugin_release(repo, "1.0.1", repo_slug="haigeerlab/demo", state_dir=Path(tmp) / "state")

    def test_permission_boundaries_enabled_human_prepare_and_autoconfirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. enabled: false
            yml_off = YML_AUTO_CONFIRM.replace("enabled: true", "enabled: false")
            repo_off, _ = init_plugin_repo(tmp + "/off", yml_text=yml_off)
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_off, "1.0.1", repo_slug="haigeerlab/demo", execute=False, state_dir=Path(tmp) / "s0")

            # 2. human
            yml_human = YML_AUTO_CONFIRM.replace("release: auto-confirm", "release: human")
            repo_h, _ = init_plugin_repo(tmp + "/h", yml_text=yml_human)
            dry_h = run_plugin_release(repo_h, "1.0.1", repo_slug="haigeerlab/demo", execute=False, state_dir=Path(tmp) / "s1")
            self.assertTrue(dry_h["manual_only"])
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_h, "1.0.1", repo_slug="haigeerlab/demo", execute=True, state_dir=Path(tmp) / "s1")

            # 3. prepare -> executes prepare hooks only and refuses tag push
            yml_prep = YML_AUTO_CONFIRM.replace("release: auto-confirm", "release: prepare")
            repo_p, _ = init_plugin_repo(tmp + "/p", yml_text=yml_prep)
            pushed = []
            res_p = run_plugin_release(
                repo_p,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                push_tag=lambda r, t, sha: pushed.append(t) or (True, "ok"),
                state_dir=Path(tmp) / "s2",
            )
            self.assertFalse(res_p["ok"])
            self.assertEqual(res_p["failed_step"], "tag")
            self.assertEqual(pushed, [])

            # 4. auto-confirm without/mismatched confirm_file vs valid confirm_file
            repo_ac, sha_ac = init_plugin_repo(tmp + "/ac", yml_text=YML_AUTO_CONFIRM)
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_ac, "1.0.1", repo_slug="haigeerlab/demo", execute=True, state_dir=Path(tmp) / "s3")

            bad_cf = Path(tmp) / "bad_confirm.json"
            bad_cf.write_text(json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": "0" * 40}), encoding="utf-8")
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_ac, "1.0.1", repo_slug="haigeerlab/demo", execute=True, confirm_file=bad_cf, state_dir=Path(tmp) / "s3")

            good_cf = Path(tmp) / "good_confirm.json"
            good_cf.write_text(json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": sha_ac}), encoding="utf-8")
            ok_ac = run_plugin_release(
                repo_ac,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                confirm_file=good_cf,
                runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                push_tag=lambda r, t, sha: (True, "pushed"),
                wait_release=lambda r, t, s: (True, "ready"),
                host_installer=lambda h, **kw: {"installed": True, "verified": True, "method": "stub"},
                notifier=lambda t, m: None,
                state_dir=Path(tmp) / "s3",
            )
            self.assertTrue(ok_ac["ok"])
            self.assertIn("record", ok_ac["completed_steps"])

    def test_annotated_tag_dereference_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, head_sha = init_plugin_repo(tmp, yml_text=YML_AUTO_CONFIRM)
            # Create annotated tag pointing to head_sha
            _git(repo, "tag", "-a", "v1.0.1", "-m", "release v1.0.1")
            cf = Path(tmp) / "confirm.json"
            cf.write_text(json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": head_sha}), encoding="utf-8")
            pushed = []

            res_match = run_plugin_release(
                repo,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                confirm_file=cf,
                runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                push_tag=lambda r, t, sha: pushed.append(t) or (True, "pushed"),
                wait_release=lambda r, t, s: (True, "ready"),
                host_installer=lambda h, **kw: {"installed": True, "verified": True, "method": "stub"},
                notifier=lambda t, m: None,
                state_dir=Path(tmp) / "state",
            )
            self.assertTrue(res_match["ok"])
            self.assertEqual(pushed, [])  # matching annotated tag already exists, no duplicate push

            # Different tag SHA must fail closed
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    confirm_file=cf,
                    tag_resolver=lambda r, t: "f" * 40,
                    runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                    state_dir=Path(tmp) / "state2",
                )

    def test_per_host_resume_and_codex_marketplace_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, head_sha = init_plugin_repo(tmp, yml_text=YML_AUTO_CONFIRM)
            cf = Path(tmp) / "confirm.json"
            cf.write_text(json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": head_sha}), encoding="utf-8")
            state_dir = Path(tmp) / "state"
            calls = []
            agy_attempts = {"n": 0}

            def flaky_installer(host, **kw):
                calls.append(host)
                if host == "agy":
                    agy_attempts["n"] += 1
                    if agy_attempts["n"] == 1:
                        return {"installed": False, "verified": False, "detail": "transient error"}
                return {"installed": True, "verified": True, "method": "ok"}

            res1 = run_plugin_release(
                repo,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                confirm_file=cf,
                runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                push_tag=lambda r, t, sha: (True, "pushed"),
                wait_release=lambda r, t, s: (True, "ready"),
                host_installer=flaky_installer,
                notifier=lambda t, m: None,
                state_dir=state_dir,
            )
            self.assertFalse(res1["ok"])
            self.assertEqual(res1["failed_step"], "install:agy")

            calls.clear()
            res2 = run_plugin_release(
                repo,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                resume=True,
                confirm_file=cf,
                runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                push_tag=lambda r, t, sha: (True, "pushed"),
                wait_release=lambda r, t, s: (True, "ready"),
                host_installer=flaky_installer,
                notifier=lambda t, m: None,
                state_dir=state_dir,
            )
            self.assertTrue(res2["ok"])
            # Already completed claude & codex are skipped on --resume
            self.assertEqual(calls, ["agy"])

            # Codex marketplace local vs git branches
            src_plugin = Path(tmp) / "src_p"
            src_plugin.mkdir()
            (src_plugin / "a.txt").write_text("v2", encoding="utf-8")
            local_mkt = Path(tmp) / "local_mkt"
            local_mkt.mkdir()
            r_local = refresh_codex_marketplace({"source_type": "local", "path": str(local_mkt), "plugin_name": "demo", "plugin_src": str(src_plugin)})
            self.assertEqual(r_local["method"], "local")
            self.assertTrue((local_mkt / "plugins" / "demo" / "a.txt").exists())

            git_cmds = []
            r_git = refresh_codex_marketplace(
                {"source_type": "git", "path": str(tmp)},
                runner=lambda cmd, cwd, env: git_cmds.append(cmd) or SimpleNamespace(returncode=0, stdout="ok", stderr=""),
            )
            self.assertEqual(r_git["method"], "git")
            self.assertIn("pull", git_cmds[0])

    def test_solo_dispatch_uses_plugin_driver_for_v2_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = init_plugin_repo(tmp, yml_text=YML_AUTO_CONFIRM)
            preview = run_solo(repo, "1.0.1", execute=False)
            self.assertEqual(preview["driver"], "plugin")
            self.assertEqual(preview["mode"], "dry-run")

            with self.assertRaises(SoloReleaseError):
                run_solo(repo, "1.0.1", execute=True)  # missing confirm_file wraps as SoloReleaseError


if __name__ == "__main__":
    unittest.main()
