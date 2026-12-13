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
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ReleaseDriverError = None
refresh_codex_marketplace = None
run_plugin_release = None
_default_host_installer = None
_default_wait_release = None
SoloReleaseError = None
run_solo = None


def setUpModule():
    global ReleaseDriverError, refresh_codex_marketplace, run_plugin_release
    global _default_host_installer, _default_wait_release, SoloReleaseError, run_solo
    from pipeline.drivers.plugin_driver import (
        ReleaseDriverError as _RDE,
        _default_host_installer as _dhi,
        _default_wait_release as _dwr,
        refresh_codex_marketplace as _rcm,
        run_plugin_release as _rpr,
    )
    from pipeline.solo import SoloReleaseError as _SRE, run_solo as _rs
    ReleaseDriverError = _RDE
    _default_host_installer = _dhi
    _default_wait_release = _dwr
    refresh_codex_marketplace = _rcm
    run_plugin_release = _rpr
    SoloReleaseError = _SRE
    run_solo = _rs


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def init_plugin_repo(tmp: str, *, yml_text: str, plugin_name: str = "demo", dirty: bool = False, agent_preset: str | None = "autopilot") -> tuple[Path, str]:
    repo = Path(tmp) / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    (repo / ".github").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "autopilot.yml").write_text(yml_text, encoding="utf-8")
    if agent_preset is not None:
        (repo / ".agent").mkdir(parents=True, exist_ok=True)
        (repo / ".agent" / "config.json").write_text(json.dumps({"takeover": {"preset": agent_preset}}), encoding="utf-8")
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
            bad_cf.write_text(
                json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": "0" * 40, "confirmed_by": "maintainer", "confirmed_at": "2026-12-13T10:00:00Z"}),
                encoding="utf-8",
            )
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_ac, "1.0.1", repo_slug="haigeerlab/demo", execute=True, confirm_file=bad_cf, state_dir=Path(tmp) / "s3")

            # Missing confirmed_by/confirmed_at rejected
            no_auth_cf = Path(tmp) / "no_auth_confirm.json"
            no_auth_cf.write_text(json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": sha_ac}), encoding="utf-8")
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_ac, "1.0.1", repo_slug="haigeerlab/demo", execute=True, confirm_file=no_auth_cf, state_dir=Path(tmp) / "s3")

            # Missing or stricter .agent/config.json blocks auto-confirm via strict-min
            repo_strict, sha_strict = init_plugin_repo(tmp + "/ac_strict", yml_text=YML_AUTO_CONFIRM, agent_preset=None)
            strict_cf = Path(tmp) / "strict_confirm.json"
            strict_cf.write_text(
                json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": sha_strict, "confirmed_by": "maintainer", "confirmed_at": "2026-12-13T10:00:00Z"}),
                encoding="utf-8",
            )
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_strict, "1.0.1", repo_slug="haigeerlab/demo", execute=True, confirm_file=strict_cf, state_dir=Path(tmp) / "s3")

            good_cf = Path(tmp) / "good_confirm.json"
            good_cf.write_text(
                json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": sha_ac, "confirmed_by": "maintainer", "confirmed_at": "2026-12-13T10:00:00Z"}),
                encoding="utf-8",
            )

            # Origin remote mismatch rejected
            _git(repo_ac, "remote", "add", "origin", "https://github.com/other/wrong.git")
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_ac, "1.0.1", repo_slug="haigeerlab/demo", execute=True, confirm_file=good_cf, state_dir=Path(tmp) / "s3")
            _git(repo_ac, "remote", "remove", "origin")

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
            cf.write_text(
                json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": head_sha, "confirmed_by": "maintainer", "confirmed_at": "2026-12-13T10:00:00Z"}),
                encoding="utf-8",
            )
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

            # Different tag SHA must fail closed specifically at tag reconciliation (not preflight), without pushing
            mismatch_pushed = []
            with self.assertRaises(ReleaseDriverError) as ctx:
                run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    confirm_file=cf,
                    tag_resolver=lambda r, t: "f" * 40,
                    push_tag=lambda r, t, sha: mismatch_pushed.append(t) or (True, "ok"),
                    host_installer=lambda h, **kw: {"installed": True, "verified": True, "method": "stub"},
                    runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                    state_dir=Path(tmp) / "state2",
                )
            self.assertIn("不一致", str(ctx.exception))
            self.assertEqual(mismatch_pushed, [])

    def test_per_host_resume_and_codex_marketplace_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, head_sha = init_plugin_repo(tmp, yml_text=YML_AUTO_CONFIRM)
            cf = Path(tmp) / "confirm.json"
            cf.write_text(
                json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": head_sha, "confirmed_by": "maintainer", "confirmed_at": "2026-12-13T10:00:00Z"}),
                encoding="utf-8",
            )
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

            git_mkt = Path(tmp) / "git_mkt"
            git_mkt.mkdir()
            subprocess.run(["git", "-C", str(git_mkt), "init", "-q"], check=True)
            git_cmds = []
            r_git = refresh_codex_marketplace(
                {"source_type": "git", "path": str(git_mkt)},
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

            # release.mode: none must refuse solo-release
            yml_none = YML_AUTO_CONFIRM.replace("  mode: solo\n", "  mode: none\n")
            repo_none, _ = init_plugin_repo(tmp + "/none", yml_text=yml_none)
            with self.assertRaises(SoloReleaseError):
                run_solo(repo_none, "1.0.1", execute=False)

    def test_local_tag_leftover_still_pushes_to_remote_and_prepare_cli_text_safe(self):
        import contextlib
        import io
        from orchestrator import cli as hub_cli

        with tempfile.TemporaryDirectory() as tmp:
            repo, head_sha = init_plugin_repo(tmp + "/bare_case", yml_text=YML_AUTO_CONFIRM)
            bare = Path(tmp) / "origin.git"
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            _git(repo, "remote", "add", "origin", str(bare))
            # Simulate interrupted run where local annotated tag exists, but origin lacks it
            _git(repo, "tag", "-a", "v1.0.1", "-m", "v1.0.1")
            cf = Path(tmp) / "cf.json"
            cf.write_text(
                json.dumps({"repo": "repo", "version": "1.0.1", "head_sha": head_sha, "confirmed_by": "maintainer", "confirmed_at": "2026-12-13T10:00:00Z"}),
                encoding="utf-8",
            )
            pushed = []

            def fake_push(r, tag, sha):
                pushed.append(tag)
                _git(r, "push", "origin", tag)
                return True, "pushed"

            res = run_plugin_release(
                repo,
                "1.0.1",
                repo_slug="repo",
                execute=True,
                confirm_file=cf,
                push_tag=fake_push,
                wait_release=lambda r, t, s: (True, "ok"),
                host_installer=lambda h, **kw: {"installed": True, "verified": True, "method": "stub"},
                notifier=lambda t, m: None,
                state_dir=Path(tmp) / "state",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(pushed, ["v1.0.1"])

            # Non-JSON prepare-only CLI must not crash with KeyError
            repo_prep, _ = init_plugin_repo(tmp + "/prep_cli", yml_text=YML_AUTO_CONFIRM.replace("release: auto-confirm", "release: prepare"))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = hub_cli.main(["solo-release", "--repo", "haigeerlab/demo", "--version", "1.0.1", "--checkout", str(repo_prep), "--execute"])
            self.assertEqual(rc, 1)
            self.assertIn("prepare-only", out.getvalue())

    def test_default_installer_fails_closed_and_wait_release_polls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Missing CLI/marketplace fails closed with verified=False
            r_claude_miss = _default_host_installer("claude", repo_dir=root, version="1.0.1", release_cfg={"pluginName": "demo"}, which_fn=lambda _: None)
            self.assertFalse(r_claude_miss["verified"])
            r_codex_miss = _default_host_installer("codex", repo_dir=root, version="1.0.1", release_cfg={"pluginName": "demo"})
            self.assertFalse(r_codex_miss["verified"])
            r_agy_miss = _default_host_installer("agy", repo_dir=root, version="1.0.1", release_cfg={"pluginName": "demo"}, which_fn=lambda _: None)
            self.assertFalse(r_agy_miss["verified"])

            # Verified claude path succeeds only when version matches
            def fake_run(cmd, cwd, env):
                if "list" in cmd:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([{"name": "demo@mkt", "version": "1.0.1"}]), stderr="")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            r_claude_ok = _default_host_installer(
                "claude",
                repo_dir=root,
                version="1.0.1",
                release_cfg={"pluginName": "demo"},
                which_fn=lambda name: f"/usr/bin/{name}",
                run_fn=fake_run,
            )
            self.assertTrue(r_claude_ok["installed"] and r_claude_ok["verified"])

            # Polling wait_release retries across sleep intervals until ready
            attempts = {"n": 0}

            def fake_view(r, t):
                attempts["n"] += 1
                return (attempts["n"] >= 3, "pending" if attempts["n"] < 3 else "ready")

            ready, detail = _default_wait_release(root, "v1.0.1", 5, view_fn=fake_view, sleep_fn=lambda _: None)
            self.assertTrue(ready)
            self.assertEqual(attempts["n"], 3)
            self.assertEqual(detail, "ready")

            # Source manifest valid (1.0.1), test distinct validate/install/list responses for AGY
            p_src = root / "plugins" / "demo" / ".antigravity-plugin"
            p_src.mkdir(parents=True)
            (p_src / "plugin.json").write_text('{"name": "demo", "version": "1.0.1"}', encoding="utf-8")

            def agy_runner(stale_list=True):
                def _run(cmd, cwd, env):
                    sub = cmd[2] if len(cmd) > 2 else ""
                    if sub == "validate":
                        return SimpleNamespace(returncode=0, stdout='{"findings": []}', stderr="")
                    if sub == "install":
                        return SimpleNamespace(returncode=0, stdout="installed", stderr="")
                    if sub == "list":
                        ver = "1.0.0" if stale_list else "1.0.1"
                        return SimpleNamespace(returncode=0, stdout=json.dumps([{"name": "demo", "version": ver, "path": "/tmp/demo"}]), stderr="")
                    return SimpleNamespace(returncode=1, stdout="", stderr="unexpected")
                return _run

            r_agy_stale = _default_host_installer(
                "agy",
                repo_dir=root,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "pluginDir": "plugins/demo"},
                which_fn=lambda name: f"/usr/bin/{name}",
                run_fn=agy_runner(stale_list=True),
            )
            self.assertFalse(r_agy_stale["verified"])
            r_agy_ok = _default_host_installer(
                "agy",
                repo_dir=root,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "pluginDir": "plugins/demo"},
                which_fn=lambda name: f"/usr/bin/{name}",
                run_fn=agy_runner(stale_list=False),
            )
            self.assertTrue(r_agy_ok["installed"] and r_agy_ok["verified"])

            # Codex marketplace update alone without installed manifest fails; cached layout matching version passes
            local_mkt = root / "mkt_ok"
            local_mkt.mkdir()
            (root / "plugins" / "demo" / ".codex-plugin").mkdir(parents=True)
            (root / "plugins" / "demo" / ".codex-plugin" / "plugin.json").write_text('{"name": "demo", "version": "1.0.1"}', encoding="utf-8")
            r_codex_uninst = _default_host_installer(
                "codex",
                repo_dir=root,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "pluginDir": "plugins/demo"},
                codex_marketplace={"source_type": "local", "path": str(local_mkt), "plugin_name": "demo", "plugin_src": str(root / "plugins" / "demo")},
                codex_plugins_dir=root / "empty_codex_installed",
            )
            self.assertFalse(r_codex_uninst["installed"])
            self.assertFalse(r_codex_uninst["verified"])

            cached_codex = root / "codex_cache_dir" / "cache" / "mkt" / "demo" / "1.0.1" / ".codex-plugin"
            cached_codex.mkdir(parents=True)
            (cached_codex / "plugin.json").write_text('{"name": "demo", "version": "1.0.1"}', encoding="utf-8")
            r_codex_ok = _default_host_installer(
                "codex",
                repo_dir=root,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "pluginDir": "plugins/demo"},
                codex_marketplace={"source_type": "local", "path": str(local_mkt), "plugin_name": "demo", "plugin_src": str(root / "plugins" / "demo")},
                codex_plugins_dir=root / "codex_cache_dir",
            )
            self.assertTrue(r_codex_ok["installed"] and r_codex_ok["verified"])

            # Legacy old-schema state missing verify_version=2 forces codex re-verification on resume
            legacy_repo, leg_sha = init_plugin_repo(
                tmp + "/leg_resume",
                yml_text=YML_AUTO_CONFIRM,
            )
            cf_leg_r = root / "cf_leg_r.json"
            cf_leg_r.write_text(
                json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": leg_sha, "confirmed_by": "m", "confirmed_at": "2026-12-13T10:00:00Z"}),
                encoding="utf-8",
            )
            st_dir = root / "old_schema_state" / "haigeerlab__demo"
            st_dir.mkdir(parents=True)
            (st_dir / "1.0.1.json").write_text(
                json.dumps({
                    "repo": "haigeerlab/demo",
                    "version": "1.0.1",
                    "tag": "v1.0.1",
                    "target": leg_sha,
                    "stages": {"check": True, "impact": True, "pre_prepare": True, "tag": True, "publish_wait": True},
                    "hosts": {"claude": {"installed": True, "verified": True}, "codex": {"installed": True, "verified": True}, "agy": {"installed": True, "verified": True}},
                    "recorded": False,
                }),
                encoding="utf-8",
            )
            reverified = []
            res_re = run_plugin_release(
                legacy_repo,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                resume=True,
                confirm_file=cf_leg_r,
                host_installer=lambda h, **kw: reverified.append(h) or {"installed": True, "verified": True, "method": "v2"},
                notifier=lambda t, m: None,
                state_dir=root / "old_schema_state",
            )
            self.assertTrue(res_re["ok"])
            self.assertEqual(reverified, ["claude", "codex", "agy"])

            # Legacy custom path refuses when tag is missing OR points to non-commit blob object OR mismatched commit
            legacy_custom, leg_c_sha = init_plugin_repo(
                tmp + "/leg_missing_tag",
                yml_text=YML_AUTO_CONFIRM.replace("enabled: true\n", "enabled: true\nmigration_mode: true\n").replace("mode: solo\n  driver: plugin\n", "mode: solo\n  driver: custom\n"),
            )
            (legacy_custom / ".github" / "autopr").mkdir(parents=True, exist_ok=True)
            (legacy_custom / ".github" / "autopr" / "interface.yml").write_text(
                "version: 1\nentries:\n  check:\n    run: 'echo check-ok'\n  release_prepare:\n    run: 'echo p'\n"
                "  release_publish:\n    run: 'echo pub'\n  install_local:\n    run: 'echo in'\n"
                "  verify_install:\n    run: 'echo v'\n  release_record:\n    run: 'echo r'\n",
                encoding="utf-8",
            )
            _git(legacy_custom, "add", "-A")
            _git(legacy_custom, "commit", "-m", "add legacy iface")
            head_c = _git(legacy_custom, "rev-parse", "HEAD")
            cf_c = root / "cf_c.json"
            cf_c.write_text(
                json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": head_c, "confirmed_by": "m", "confirmed_at": "2026-12-13T10:00:00Z"}),
                encoding="utf-8",
            )
            missing_pushed = []
            res_missing = run_solo(
                legacy_custom,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                confirm_file=cf_c,
                runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="", stderr=""),
                push_tag=lambda r, t: missing_pushed.append(t) or (True, "ok"),
            )
            self.assertFalse(res_missing["ok"])
            self.assertEqual(res_missing["failed_step"], "push_tag")
            self.assertEqual(missing_pushed, [])

            # Tag pointing to a non-commit blob object must also fail cleanly without push
            blob_oid = _git(legacy_custom, "rev-parse", "HEAD:README.md")
            _git(legacy_custom, "tag", "v1.0.1", blob_oid)
            blob_pushed = []
            res_blob = run_solo(
                legacy_custom,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                confirm_file=cf_c,
                runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="", stderr=""),
                push_tag=lambda r, t: blob_pushed.append(t) or (True, "ok"),
            )
            self.assertFalse(res_blob["ok"])
            self.assertEqual(res_blob["failed_step"], "push_tag")
            self.assertEqual(blob_pushed, [])

            # Local Codex marketplace blocks path traversal and src/dest overlap
            bad_mkt = root / "mkt"
            bad_mkt.mkdir()
            src_local = root / "plugins" / "demo"
            with self.assertRaises(ReleaseDriverError):
                refresh_codex_marketplace({"source_type": "local", "path": str(bad_mkt), "plugin_name": "../escape", "plugin_src": str(src_local)})
            with self.assertRaises(ReleaseDriverError):
                refresh_codex_marketplace({"source_type": "local", "path": str(bad_mkt), "plugin_name": "demo", "plugin_src": str(bad_mkt / "plugins" / "demo")})

            # Legacy custom path refuses to push tag pointing to unconfirmed commit
            legacy_repo, leg_sha = init_plugin_repo(
                tmp + "/leg_mismatch",
                yml_text=YML_AUTO_CONFIRM.replace("enabled: true\n", "enabled: true\nmigration_mode: true\n").replace("mode: solo\n  driver: plugin\n", "mode: solo\n  driver: custom\n"),
            )
            (legacy_repo / ".github" / "autopr").mkdir(parents=True, exist_ok=True)
            (legacy_repo / ".github" / "autopr" / "interface.yml").write_text(
                "version: 1\nentries:\n  check:\n    run: 'echo check-ok'\n  release_prepare:\n    run: 'echo p'\n"
                "  release_publish:\n    run: 'echo pub'\n  install_local:\n    run: 'echo in'\n"
                "  verify_install:\n    run: 'echo v'\n  release_record:\n    run: 'echo r'\n",
                encoding="utf-8",
            )
            _git(legacy_repo, "add", "-A")
            _git(legacy_repo, "commit", "-m", "add legacy iface")
            new_sha = _git(legacy_repo, "rev-parse", "HEAD")
            (legacy_repo / "other.txt").write_text("older", encoding="utf-8")
            _git(legacy_repo, "tag", "-a", "v1.0.1", "-m", "wrong target", leg_sha)
            cf_leg = root / "cf_leg.json"
            cf_leg.write_text(
                json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": new_sha, "confirmed_by": "m", "confirmed_at": "2026-12-13T10:00:00Z"}),
                encoding="utf-8",
            )
            leg_pushed = []
            res_leg = run_solo(
                legacy_repo,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                confirm_file=cf_leg,
                runner=lambda cmd, cwd, env: SimpleNamespace(returncode=0, stdout="", stderr=""),
                push_tag=lambda r, t: leg_pushed.append(t) or (True, "ok"),
            )
            self.assertFalse(res_leg["ok"])
            self.assertEqual(res_leg["failed_step"], "push_tag")
            self.assertEqual(leg_pushed, [])


if __name__ == "__main__":
    unittest.main()
