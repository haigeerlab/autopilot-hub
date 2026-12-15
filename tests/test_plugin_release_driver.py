"""Tests for module `plugin-release-driver` (`pipeline/drivers/plugin_driver.py` & `pipeline/solo.py`)."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ReleaseDriverError = None
HOST_VERIFY_VERSION = None
run_plugin_release = None
_default_host_installer = None
_default_wait_release = None
SoloReleaseError = None
run_solo = None


def setUpModule():
    global ReleaseDriverError, HOST_VERIFY_VERSION, run_plugin_release
    global _default_host_installer, _default_wait_release, SoloReleaseError, run_solo
    from pipeline.drivers.plugin_driver import (
        HOST_VERIFY_VERSION as _HVV,
        ReleaseDriverError as _RDE,
        _default_host_installer as _dhi,
        _default_wait_release as _dwr,
        run_plugin_release as _rpr,
    )
    from pipeline.solo import SoloReleaseError as _SRE, run_solo as _rs

    ReleaseDriverError = _RDE
    HOST_VERIFY_VERSION = _HVV
    _default_host_installer = _dhi
    _default_wait_release = _dwr
    run_plugin_release = _rpr
    SoloReleaseError = _SRE
    run_solo = _rs


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def init_plugin_repo(
    tmp: str,
    *,
    yml_text: str,
    plugin_name: str = "demo",
    dirty: bool = False,
    agent_preset: str | None = "autopilot",
    with_marketplace: bool = False,
) -> tuple[Path, str]:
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
    if with_marketplace:
        (repo / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        (repo / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"name": "demo-mkt", "plugins": [{"name": plugin_name, "source": f"./plugins/{plugin_name}"}]}),
            encoding="utf-8",
        )
    for manifest_dir in (".claude-plugin", ".codex-plugin", ".antigravity-plugin"):
        mdir = repo / "plugins" / plugin_name / manifest_dir
        mdir.mkdir(parents=True, exist_ok=True)
        ver = "1.0.1" if with_marketplace else "1.0.0"
        (mdir / "plugin.json").write_text(json.dumps({"name": plugin_name, "version": ver}), encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init: demo plugin")
    head_sha = _git(repo, "rev-parse", "HEAD")
    if dirty:
        (repo / "dirty.txt").write_text("uncommitted", encoding="utf-8")
    return repo, head_sha


def _write_confirm(path: Path, repo_slug: str, version: str, head_sha: str, **overrides: str) -> Path:
    payload = {
        "repo": repo_slug,
        "version": version,
        "head_sha": head_sha,
        "confirmed_by": "maintainer",
        "confirmed_at": "2026-12-13T10:00:00Z",
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _make_cli_runner(
    *,
    claude_mkts=None,
    claude_plugins=None,
    codex_mkts=None,
    codex_installed=None,
    agy_list=None,
    fail_cmds=None,
    recorded=None,
):
    """Strict mock runner matching real local `claude` / `codex` / `agy` CLI flags and sanitized JSON shapes."""
    c_mkts = [{"name": "demo-mkt", "source": "github", "repo": "haigeerlab/demo", "installLocation": "/tmp/claude/marketplaces/demo-mkt"}] if claude_mkts is None else claude_mkts
    c_list = [{"id": "demo@demo-mkt", "version": "1.0.1", "scope": "user", "enabled": True, "installPath": "/tmp/claude/cache/demo"}] if claude_plugins is None else claude_plugins
    x_mkts = [{"name": "demo-mkt", "root": "/tmp/demo", "marketplaceSource": {"sourceType": "local", "source": "/tmp/demo"}}] if codex_mkts is None else codex_mkts
    x_list = [{"pluginId": "demo@demo-mkt", "name": "demo", "marketplaceName": "demo-mkt", "version": "1.0.1", "installed": True, "enabled": True, "source": {"source": "local", "path": "/tmp/demo/plugins/demo"}, "installPolicy": "AVAILABLE", "authPolicy": "ON_INSTALL"}] if codex_installed is None else codex_installed
    a_list = [{"name": "demo", "enabled": True, "version": "1.0.1", "path": "/tmp/demo", "skills": []}] if agy_list is None else agy_list
    fails = fail_cmds or {}

    def _run(cmd, cwd, env):
        if recorded is not None:
            recorded.append(cmd if isinstance(cmd, str) else list(cmd))
        if isinstance(cmd, str):
            if cmd in ("echo check-ok", "echo impact-hook", "echo prepare-hook", "echo verify-hook"):
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")
            raise AssertionError(f"Unexpected shell command: {cmd!r}")
        if isinstance(cmd, list) and cmd:
            prog = Path(cmd[0]).name
            key = f"{prog}:{' '.join(cmd[1:3])}"
            if key in fails:
                err = fails[key]
                return err() if callable(err) else SimpleNamespace(returncode=1, stdout="", stderr=str(err))
            if prog == "claude":
                if cmd[1:] == ["plugin", "marketplace", "list", "--json"]:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(c_mkts), stderr="")
                if len(cmd) == 5 and cmd[1:4] == ["plugin", "marketplace", "update"]:
                    return SimpleNamespace(returncode=0, stdout="{}", stderr="")
                if len(cmd) == 4 and cmd[1:3] == ["plugin", "update"]:
                    return SimpleNamespace(returncode=0, stdout="{}", stderr="")
                if cmd[1:] == ["plugin", "list", "--json"]:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(c_list), stderr="")
            if prog == "codex":
                if cmd[1:] == ["plugin", "marketplace", "list", "--json"]:
                    return SimpleNamespace(returncode=0, stdout=json.dumps({"marketplaces": x_mkts}), stderr="")
                if len(cmd) == 5 and cmd[1:4] == ["plugin", "marketplace", "upgrade"]:
                    return SimpleNamespace(returncode=0, stdout="{}", stderr="")
                if len(cmd) == 5 and cmd[1:3] == ["plugin", "add"] and cmd[4] == "--json":
                    return SimpleNamespace(returncode=0, stdout="{}", stderr="")
                if len(cmd) == 6 and cmd[1:4] == ["plugin", "list", "--marketplace"] and cmd[5] == "--json":
                    return SimpleNamespace(returncode=0, stdout=json.dumps({"installed": x_list, "available": []}), stderr="")
            if prog == "agy":
                if len(cmd) == 5 and cmd[1:4] == ["plugin", "validate", "--json"]:
                    return SimpleNamespace(returncode=0, stdout="{}", stderr="")
                if len(cmd) == 4 and cmd[1:3] == ["plugin", "install"]:
                    return SimpleNamespace(returncode=0, stdout="{}", stderr="")
                if cmd[1:] == ["plugin", "list", "--json"]:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(a_list), stderr="")
        raise AssertionError(f"Unexpected CLI command: {cmd!r}")

    return _run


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

YML_AUTO_WITH_MKT = YML_AUTO_CONFIRM.replace(
    "  pluginName: demo\n",
    "  pluginName: demo\n  marketplace: .claude-plugin/marketplace.json\n",
)


class PluginReleaseDriverTest(unittest.TestCase):
    def test_dirty_worktree_blocks_before_any_hook_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = init_plugin_repo(tmp, yml_text=YML_AUTO_CONFIRM, dirty=True)
            ran = []
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    runner=lambda cmd, cwd, env: ran.append(cmd) or SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                    state_dir=Path(tmp) / "state",
                )
            self.assertEqual(ran, [])

    def test_takeover_modes_and_confirm_file_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_off, _ = init_plugin_repo(tmp + "/off", yml_text=YML_AUTO_CONFIRM.replace("enabled: true", "enabled: false"))
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_off, "1.0.1", repo_slug="haigeerlab/demo", state_dir=Path(tmp) / "s0")

            repo_h, _ = init_plugin_repo(tmp + "/human", yml_text=YML_AUTO_CONFIRM.replace("release: auto-confirm", "release: human"))
            dry_h = run_plugin_release(repo_h, "1.0.1", repo_slug="haigeerlab/demo", execute=False, state_dir=Path(tmp) / "s1")
            self.assertTrue(dry_h["manual_only"])
            with self.assertRaises(ReleaseDriverError):
                run_plugin_release(repo_h, "1.0.1", repo_slug="haigeerlab/demo", execute=True, state_dir=Path(tmp) / "s1")

            repo_p, _ = init_plugin_repo(tmp + "/prep", yml_text=YML_AUTO_CONFIRM.replace("release: auto-confirm", "release: prepare"))
            pushed = []
            res_p = run_plugin_release(
                repo_p,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                runner=lambda c, d, e: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                push_tag=lambda r, t, sha: pushed.append(t) or (True, "ok"),
                state_dir=Path(tmp) / "s2",
            )
            self.assertFalse(res_p["ok"])
            self.assertEqual(res_p["mode"], "prepare-only")
            self.assertEqual(res_p["failed_step"], "tag")
            self.assertEqual(pushed, [])

            stub_installer = lambda h, **kw: {"installed": True, "verified": True, "method": "stub"}
            repo_ac, sha_ac = init_plugin_repo(tmp + "/ac", yml_text=YML_AUTO_CONFIRM)
            with self.assertRaisesRegex(ReleaseDriverError, "--confirm-file"):
                run_plugin_release(repo_ac, "1.0.1", repo_slug="haigeerlab/demo", execute=True, host_installer=stub_installer, state_dir=Path(tmp) / "s3")
            bad_cf = _write_confirm(Path(tmp) / "bad.json", "haigeerlab/demo", "1.0.1", "0" * 40)
            with self.assertRaisesRegex(ReleaseDriverError, "目标不匹配"):
                run_plugin_release(repo_ac, "1.0.1", repo_slug="haigeerlab/demo", execute=True, confirm_file=bad_cf, host_installer=stub_installer, state_dir=Path(tmp) / "s3")
            no_auth = Path(tmp) / "no_auth.json"
            no_auth.write_text(json.dumps({"repo": "haigeerlab/demo", "version": "1.0.1", "head_sha": sha_ac}), encoding="utf-8")
            with self.assertRaisesRegex(ReleaseDriverError, "confirmed_by"):
                run_plugin_release(repo_ac, "1.0.1", repo_slug="haigeerlab/demo", execute=True, confirm_file=no_auth, host_installer=stub_installer, state_dir=Path(tmp) / "s3")

            repo_strict, sha_strict = init_plugin_repo(tmp + "/strict", yml_text=YML_AUTO_CONFIRM, agent_preset="merge")
            strict_cf = _write_confirm(Path(tmp) / "strict.json", "haigeerlab/demo", "1.0.1", sha_strict)
            with self.assertRaisesRegex(ReleaseDriverError, "human"):
                run_plugin_release(repo_strict, "1.0.1", repo_slug="haigeerlab/demo", execute=True, confirm_file=strict_cf, host_installer=stub_installer, state_dir=Path(tmp) / "s3")

            # Single-file cold start (no .agent/config.json) with YML auto-confirm + confirm_file succeeds
            repo_single, sha_single = init_plugin_repo(tmp + "/single", yml_text=YML_AUTO_CONFIRM, agent_preset=None)
            single_cf = _write_confirm(Path(tmp) / "single.json", "haigeerlab/demo", "1.0.1", sha_single)
            ok_single = run_plugin_release(
                repo_single,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                confirm_file=single_cf,
                runner=lambda c, d, e: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                push_tag=lambda r, t, sha: (True, "pushed"),
                wait_release=lambda r, t, s: (True, "ready"),
                host_installer=stub_installer,
                notifier=lambda t, m: None,
                state_dir=Path(tmp) / "s3_single",
            )
            self.assertTrue(ok_single["ok"])
            self.assertIn("record", ok_single["completed_steps"])

            good_cf = _write_confirm(Path(tmp) / "good.json", "haigeerlab/demo", "1.0.1", sha_ac)
            _git(repo_ac, "remote", "add", "origin", "https://github.com/other/wrong.git")
            with self.assertRaisesRegex(ReleaseDriverError, "origin"):
                run_plugin_release(repo_ac, "1.0.1", repo_slug="haigeerlab/demo", execute=True, confirm_file=good_cf, host_installer=stub_installer, state_dir=Path(tmp) / "s3")
            _git(repo_ac, "remote", "remove", "origin")
            ok_ac = run_plugin_release(
                repo_ac,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                confirm_file=good_cf,
                runner=lambda c, d, e: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                push_tag=lambda r, t, sha: (True, "pushed"),
                wait_release=lambda r, t, s: (True, "ready"),
                host_installer=stub_installer,
                notifier=lambda t, m: None,
                state_dir=Path(tmp) / "s3",
            )
            self.assertTrue(ok_ac["ok"])
            self.assertIn("record", ok_ac["completed_steps"])

    def test_annotated_tag_reconciliation_and_hook_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad_hook in ("tag", "publish_wait", "record", "custom_step"):
                yml = YML_AUTO_CONFIRM.replace("post_install_verify:", f"{bad_hook}:")
                repo_bad, _ = init_plugin_repo(tmp + f"/bad_{bad_hook}", yml_text=yml)
                with self.assertRaises(ReleaseDriverError):
                    run_plugin_release(repo_bad, "1.0.1", repo_slug="haigeerlab/demo", state_dir=Path(tmp) / "s_bad")

            repo, head_sha = init_plugin_repo(tmp + "/ok", yml_text=YML_AUTO_CONFIRM)
            _git(repo, "tag", "-a", "v1.0.1", "-m", "release v1.0.1")
            cf = _write_confirm(Path(tmp) / "cf.json", "haigeerlab/demo", "1.0.1", head_sha)
            pushed = []
            res_match = run_plugin_release(
                repo,
                "1.0.1",
                repo_slug="haigeerlab/demo",
                execute=True,
                confirm_file=cf,
                runner=lambda c, d, e: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                push_tag=lambda r, t, sha: pushed.append(t) or (True, "pushed"),
                wait_release=lambda r, t, s: (True, "ready"),
                host_installer=lambda h, **kw: {"installed": True, "verified": True, "method": "stub"},
                notifier=lambda t, m: None,
                state_dir=Path(tmp) / "s1",
            )
            self.assertTrue(res_match["ok"])
            self.assertEqual(pushed, [])

            mismatch_pushed = []
            with self.assertRaisesRegex(ReleaseDriverError, "不一致"):
                run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    confirm_file=cf,
                    tag_resolver=lambda r, t: "f" * 40,
                    push_tag=lambda r, t, sha: mismatch_pushed.append(t) or (True, "ok"),
                    host_installer=lambda h, **kw: {"installed": True, "verified": True, "method": "stub"},
                    runner=lambda c, d, e: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                    state_dir=Path(tmp) / "s2",
                )
            self.assertEqual(mismatch_pushed, [])

    def test_per_host_resume_and_crash_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, head_sha = init_plugin_repo(tmp, yml_text=YML_AUTO_WITH_MKT, with_marketplace=True)
            cf = _write_confirm(Path(tmp) / "cf.json", "haigeerlab/demo", "1.0.1", head_sha)
            state_dir = Path(tmp) / "state"
            fails = {"agy:plugin install": "transient agy error"}
            cmds_1 = []
            with mock.patch("shutil.which", side_effect=lambda n: f"/usr/bin/{n}"):
                res1 = run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    confirm_file=cf,
                    runner=_make_cli_runner(fail_cmds=fails, recorded=cmds_1),
                    push_tag=lambda r, t, s: (True, "ok"),
                    wait_release=lambda r, t, s: (True, "ok"),
                    notifier=lambda t, m: None,
                    state_dir=state_dir,
                )
            self.assertFalse(res1["ok"])
            self.assertEqual(res1["failed_step"], "install:agy")

            # Resume completes run 1 -> writes `post_install_verify`, `record`, and `recorded=True`
            fails.clear()
            cmds_2 = []
            with mock.patch("shutil.which", side_effect=lambda n: f"/usr/bin/{n}"):
                res2 = run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    resume=True,
                    confirm_file=cf,
                    runner=_make_cli_runner(recorded=cmds_2),
                    push_tag=lambda r, t, s: (True, "ok"),
                    wait_release=lambda r, t, s: (True, "ok"),
                    notifier=lambda t, m: None,
                    state_dir=state_dir,
                )
            self.assertTrue(res2["ok"])
            self.assertFalse(any(isinstance(c, list) and "claude" in c[0] for c in cmds_2))
            self.assertFalse(any(isinstance(c, list) and "codex" in c[0] for c in cmds_2))
            self.assertIn("echo verify-hook", cmds_2)
            done_state = json.loads(Path(res1["state_file"]).read_text(encoding="utf-8"))
            self.assertTrue(done_state["stages"]["post_install_verify"])
            self.assertTrue(done_state["stages"]["record"])
            self.assertTrue(done_state["recorded"])

            # Switching marketplace & crashing during codex reinstall clears persisted post_install_verify/record/recorded on disk
            def _boom():
                raise RuntimeError("boom codex")

            with mock.patch("shutil.which", side_effect=lambda n: f"/usr/bin/{n}"):
                with self.assertRaisesRegex(RuntimeError, "boom codex"):
                    run_plugin_release(
                        repo,
                        "1.0.1",
                        repo_slug="haigeerlab/demo",
                        execute=True,
                        resume=True,
                        codex_marketplace="other-mkt",
                        confirm_file=cf,
                        runner=_make_cli_runner(
                            codex_mkts=[{"name": "other-mkt", "marketplaceSource": {"sourceType": "local", "source": "/tmp/o"}}],
                            fail_cmds={"codex:plugin add": _boom},
                        ),
                        push_tag=lambda r, t, s: (True, "ok"),
                        wait_release=lambda r, t, s: (True, "ok"),
                        notifier=lambda t, m: None,
                        state_dir=state_dir,
                    )
            state_data = json.loads(Path(res1["state_file"]).read_text(encoding="utf-8"))
            self.assertEqual(state_data["hosts"]["codex"], {"installed": False, "verified": False})
            self.assertNotIn("post_install_verify", state_data["stages"])
            self.assertNotIn("record", state_data["stages"])
            self.assertFalse(state_data["recorded"])

            # Subsequent resume recovers: reinstalls codex (`other-mkt`) and re-runs `post_install_verify`
            cmds_recover = []
            with mock.patch("shutil.which", side_effect=lambda n: f"/usr/bin/{n}"):
                res_rec = run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    resume=True,
                    codex_marketplace="other-mkt",
                    confirm_file=cf,
                    runner=_make_cli_runner(
                        codex_mkts=[{"name": "other-mkt", "marketplaceSource": {"sourceType": "local", "source": "/tmp/o"}}],
                        codex_installed=[{"pluginId": "demo@other-mkt", "marketplaceName": "other-mkt", "name": "demo", "version": "1.0.1", "installed": True, "enabled": True}],
                        recorded=cmds_recover,
                    ),
                    push_tag=lambda r, t, s: (True, "ok"),
                    wait_release=lambda r, t, s: (True, "ok"),
                    notifier=lambda t, m: None,
                    state_dir=state_dir,
                )
            self.assertTrue(res_rec["ok"])
            self.assertIn(["/usr/bin/codex", "plugin", "add", "demo@other-mkt", "--json"], cmds_recover)
            self.assertIn("echo verify-hook", cmds_recover)

            # Stale verify_version (< HOST_VERIFY_VERSION) or verifier mismatch (custom -> default) forces reinstall
            state_data["hosts"]["claude"] = {"installed": True, "verified": True, "verify_version": HOST_VERIFY_VERSION - 1, "verifier": "default"}
            state_data["hosts"]["codex"] = {"installed": True, "verified": True, "verify_version": HOST_VERIFY_VERSION, "verifier": "custom"}
            Path(res1["state_file"]).write_text(json.dumps(state_data), encoding="utf-8")
            cmds_3 = []
            with mock.patch("shutil.which", side_effect=lambda n: f"/usr/bin/{n}"):
                res3 = run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    resume=True,
                    confirm_file=cf,
                    runner=_make_cli_runner(recorded=cmds_3),
                    push_tag=lambda r, t, s: (True, "ok"),
                    wait_release=lambda r, t, s: (True, "ok"),
                    notifier=lambda t, m: None,
                    state_dir=state_dir,
                )
            self.assertTrue(res3["ok"])
            self.assertIn(["/usr/bin/claude", "plugin", "update", "demo@demo-mkt"], cmds_3)
            self.assertIn(["/usr/bin/codex", "plugin", "add", "demo@demo-mkt", "--json"], cmds_3)

    def test_solo_dispatch_uses_plugin_driver_for_v2_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = init_plugin_repo(tmp, yml_text=YML_AUTO_CONFIRM)
            preview = run_solo(repo, "1.0.1", execute=False)
            self.assertEqual(preview["driver"], "plugin")
            self.assertEqual(preview["mode"], "dry-run")
            with self.assertRaises(SoloReleaseError):
                run_solo(repo, "1.0.1", execute=True)
            repo_none, _ = init_plugin_repo(tmp + "/none", yml_text=YML_AUTO_CONFIRM.replace("  mode: solo\n", "  mode: none\n"))
            with self.assertRaises(SoloReleaseError):
                run_solo(repo_none, "1.0.1", execute=False)

    def test_local_tag_leftover_still_pushes_to_remote_and_prepare_cli_text_safe(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "autopilot_plugin_cli_rel_driver",
            Path(__file__).resolve().parents[1] / "plugins" / "autopilot" / "scripts" / "cli.py",
        )
        assert spec is not None and spec.loader is not None
        plugin_cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin_cli)

        with tempfile.TemporaryDirectory() as tmp:
            repo, head_sha = init_plugin_repo(tmp + "/bare_case", yml_text=YML_AUTO_CONFIRM)
            bare = Path(tmp) / "origin.git"
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            _git(repo, "remote", "add", "origin", str(bare))
            _git(repo, "tag", "-a", "v1.0.1", "-m", "v1.0.1")
            cf = _write_confirm(Path(tmp) / "cf.json", "repo", "1.0.1", head_sha)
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

            repo_prep, _ = init_plugin_repo(tmp + "/prep_cli", yml_text=YML_AUTO_CONFIRM.replace("release: auto-confirm", "release: prepare"))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = plugin_cli.main(["solo-release", "--repo", str(repo_prep), "--repo-slug", "haigeerlab/demo", "--version", "1.0.1", "--execute", "--json"])
            self.assertEqual(rc, 1)
            self.assertIn("prepare-only", out.getvalue())

    def test_claude_explicit_cli_install_and_fail_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = init_plugin_repo(tmp, yml_text=YML_AUTO_WITH_MKT, with_marketplace=True)
            r_miss = _default_host_installer("claude", repo_dir=repo, version="1.0.1", release_cfg={"pluginName": "demo"}, which_fn=lambda _: None)
            self.assertFalse(r_miss["verified"])

            cmds = []
            r_ok = _default_host_installer(
                "claude",
                repo_dir=repo,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "marketplace": ".claude-plugin/marketplace.json"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(recorded=cmds),
            )
            self.assertTrue(r_ok["installed"] and r_ok["verified"])
            self.assertEqual(cmds[1][1:], ["plugin", "marketplace", "update", "demo-mkt"])
            self.assertEqual(cmds[2][1:], ["plugin", "update", "demo@demo-mkt"])
            self.assertEqual(cmds[3][1:], ["plugin", "list", "--json"])

            r_dis = _default_host_installer(
                "claude",
                repo_dir=repo,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "marketplace": ".claude-plugin/marketplace.json"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(claude_plugins=[{"id": "demo@demo-mkt", "version": "1.0.1", "enabled": False}]),
            )
            self.assertTrue(r_dis["installed"])
            self.assertFalse(r_dis["verified"])

            r_no_mkt = _default_host_installer(
                "claude",
                repo_dir=repo,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "marketplace": ".claude-plugin/marketplace.json"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(claude_mkts=[]),
            )
            self.assertFalse(r_no_mkt["installed"] or r_no_mkt["verified"])

    def test_codex_explicit_cli_install_local_and_git_and_fail_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = init_plugin_repo(tmp, yml_text=YML_AUTO_WITH_MKT, with_marketplace=True)
            r_miss = _default_host_installer("codex", repo_dir=repo, version="1.0.1", release_cfg={"pluginName": "demo"}, which_fn=lambda _: None)
            self.assertFalse(r_miss["verified"])

            # Local skips `marketplace upgrade`, git executes `marketplace upgrade` before `plugin add`
            local_cmds = []
            r_local = _default_host_installer(
                "codex",
                repo_dir=repo,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "marketplace": ".claude-plugin/marketplace.json"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(recorded=local_cmds),
            )
            self.assertTrue(r_local["installed"] and r_local["verified"])
            self.assertEqual([c[1:] for c in local_cmds[1:]], [["plugin", "add", "demo@demo-mkt", "--json"], ["plugin", "list", "--marketplace", "demo-mkt", "--json"]])

            git_cmds = []
            r_git = _default_host_installer(
                "codex",
                repo_dir=repo,
                version="1.0.1",
                codex_marketplace="git-mkt",
                release_cfg={"pluginName": "demo", "codex_marketplace": "cfg-mkt", "marketplace": ".claude-plugin/marketplace.json"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(
                    codex_mkts=[{"name": "git-mkt", "marketplaceSource": {"sourceType": "git", "source": "https://github.com/haigeerlab/demo.git"}}],
                    codex_installed=[{"pluginId": "demo@git-mkt", "marketplaceName": "git-mkt", "name": "demo", "version": "1.0.1", "installed": True, "enabled": True}],
                    recorded=git_cmds,
                ),
            )
            self.assertTrue(r_git["installed"] and r_git["verified"])
            self.assertEqual(git_cmds[1][1:], ["plugin", "marketplace", "upgrade", "git-mkt"])
            self.assertEqual(git_cmds[2][1:], ["plugin", "add", "demo@git-mkt", "--json"])

            # Disabled plugin in list fails verification even when installed=True
            r_dis = _default_host_installer(
                "codex",
                repo_dir=repo,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "marketplace": ".claude-plugin/marketplace.json"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(codex_installed=[{"pluginId": "demo@demo-mkt", "marketplaceName": "demo-mkt", "name": "demo", "version": "1.0.1", "installed": True, "enabled": False}]),
            )
            self.assertTrue(r_dis["installed"])
            self.assertFalse(r_dis["verified"])

            # Env overrides release.codex_marketplace / release.marketplace; non-string fails fast
            env_cmds = []
            with mock.patch.dict(os.environ, {"AUTOPILOT_CODEX_MARKETPLACE": "env-mkt"}):
                r_env = _default_host_installer(
                    "codex",
                    repo_dir=repo,
                    version="1.0.1",
                    release_cfg={"pluginName": "demo", "codex_marketplace": "cfg-mkt", "marketplace": ".claude-plugin/marketplace.json"},
                    which_fn=lambda n: f"/usr/bin/{n}",
                    run_fn=_make_cli_runner(
                        codex_mkts=[{"name": "env-mkt", "marketplaceSource": {"sourceType": "local", "source": "/tmp/e"}}],
                        codex_installed=[{"pluginId": "demo@env-mkt", "marketplaceName": "env-mkt", "name": "demo", "version": "1.0.1", "installed": True, "enabled": True}],
                        recorded=env_cmds,
                    ),
                )
            self.assertTrue(r_env["verified"])
            r_bad_cfg = _default_host_installer(
                "codex",
                repo_dir=repo,
                version="1.0.1",
                codex_marketplace={"source_type": "local"},
                release_cfg={"pluginName": "demo"},
                which_fn=lambda n: f"/usr/bin/{n}",
            )
            self.assertFalse(r_bad_cfg["installed"] or r_bad_cfg["verified"])

    def test_agy_explicit_cli_install_and_fail_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = init_plugin_repo(tmp, yml_text=YML_AUTO_WITH_MKT, with_marketplace=True)
            r_miss = _default_host_installer("agy", repo_dir=repo, version="1.0.1", release_cfg={"pluginName": "demo"}, which_fn=lambda _: None)
            self.assertFalse(r_miss["verified"])

            r_stale = _default_host_installer(
                "agy",
                repo_dir=repo,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "pluginDir": "plugins/demo"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(agy_list=[{"name": "demo", "enabled": True, "version": "1.0.0", "path": "/tmp/demo"}]),
            )
            self.assertTrue(r_stale["installed"])
            self.assertFalse(r_stale["verified"])

            r_disabled = _default_host_installer(
                "agy",
                repo_dir=repo,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "pluginDir": "plugins/demo"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(agy_list=[{"name": "demo", "enabled": False, "version": "1.0.1", "path": "/tmp/demo"}]),
            )
            self.assertTrue(r_disabled["installed"])
            self.assertFalse(r_disabled["verified"])

            cmds = []
            r_ok = _default_host_installer(
                "agy",
                repo_dir=repo,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "pluginDir": "plugins/demo"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(recorded=cmds),
            )
            self.assertTrue(r_ok["installed"] and r_ok["verified"])
            self.assertEqual(cmds[0][1:3], ["plugin", "validate"])
            self.assertEqual(cmds[1][1:3], ["plugin", "install"])
            self.assertEqual(cmds[2][1:4], ["plugin", "list", "--json"])

            (repo / "plugins" / "demo" / ".antigravity-plugin" / "plugin.json").write_text('{"name": "other-plugin", "version": "1.0.1"}', encoding="utf-8")
            bad_name_cmds = []
            r_bad_name = _default_host_installer(
                "agy",
                repo_dir=repo,
                version="1.0.1",
                release_cfg={"pluginName": "demo", "pluginDir": "plugins/demo"},
                which_fn=lambda n: f"/usr/bin/{n}",
                run_fn=_make_cli_runner(recorded=bad_name_cmds),
            )
            self.assertFalse(r_bad_name["installed"] or r_bad_name["verified"])
            self.assertIn("不一致", r_bad_name["detail"])
            self.assertEqual(bad_name_cmds, [])

            attempts = {"n": 0}

            def fake_view(r, t):
                attempts["n"] += 1
                return (attempts["n"] >= 3, "pending" if attempts["n"] < 3 else "ready")

            ready, detail = _default_wait_release(repo, "v1.0.1", 5, view_fn=fake_view, sleep_fn=lambda _: None)
            self.assertTrue(ready)
            self.assertEqual(attempts["n"], 3)
            self.assertEqual(detail, "ready")

    def test_preflight_blocks_before_tagging_and_sanitizes_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, head_sha = init_plugin_repo(tmp, yml_text=YML_AUTO_WITH_MKT, with_marketplace=True)
            cf = _write_confirm(Path(tmp) / "cf.json", "haigeerlab/demo", "1.0.1", head_sha)
            pushed = []

            with mock.patch("shutil.which", side_effect=lambda n: f"/usr/bin/{n}"):
                with self.assertRaisesRegex(ReleaseDriverError, "Claude CLI 本机未注册"):
                    run_plugin_release(
                        repo,
                        "1.0.1",
                        repo_slug="haigeerlab/demo",
                        execute=True,
                        confirm_file=cf,
                        runner=_make_cli_runner(claude_mkts=[]),
                        push_tag=lambda r, t, s: pushed.append(t) or (True, "ok"),
                        state_dir=Path(tmp) / "s_claude",
                    )
                with self.assertRaisesRegex(ReleaseDriverError, "sourceType 无效"):
                    run_plugin_release(
                        repo,
                        "1.0.1",
                        repo_slug="haigeerlab/demo",
                        execute=True,
                        confirm_file=cf,
                        runner=_make_cli_runner(codex_mkts=[{"name": "demo-mkt", "marketplaceSource": {"sourceType": "http"}}]),
                        push_tag=lambda r, t, s: pushed.append(t) or (True, "ok"),
                        state_dir=Path(tmp) / "s_codex",
                    )
                (repo / "plugins" / "demo" / ".antigravity-plugin" / "plugin.json").write_text('{"name": "demo", "version": "1.0.0"}', encoding="utf-8")
                _git(repo, "add", "-A")
                _git(repo, "commit", "-m", "stale agy manifest")
                stale_sha = _git(repo, "rev-parse", "HEAD")
                stale_cf = _write_confirm(Path(tmp) / "stale_cf.json", "haigeerlab/demo", "1.0.1", stale_sha)
                with self.assertRaisesRegex(ReleaseDriverError, "AGY 源清单版本"):
                    run_plugin_release(
                        repo,
                        "1.0.1",
                        repo_slug="haigeerlab/demo",
                        execute=True,
                        confirm_file=stale_cf,
                        runner=_make_cli_runner(),
                        push_tag=lambda r, t, s: pushed.append(t) or (True, "ok"),
                        state_dir=Path(tmp) / "s_agy_stale",
                    )
            self.assertEqual(pushed, [])

            (repo / "plugins" / "demo" / ".antigravity-plugin" / "plugin.json").write_text('{"name": "demo", "version": "1.0.1"}', encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "restore valid agy manifest")
            sec_sha = _git(repo, "rev-parse", "HEAD")
            sec_cf = _write_confirm(Path(tmp) / "sec_cf.json", "haigeerlab/demo", "1.0.1", sec_sha)
            secret_err = "fetch https://u:mysecret@git.example.com/repo.git?token=tok999#frag failed"
            with mock.patch("shutil.which", side_effect=lambda n: f"/usr/bin/{n}"):
                res_fail = run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    confirm_file=sec_cf,
                    runner=_make_cli_runner(fail_cmds={"claude:plugin update": secret_err}),
                    push_tag=lambda r, t, s: (True, "ok"),
                    wait_release=lambda r, t, s: (True, "ok"),
                    state_dir=Path(tmp) / "s_sec",
                )
            self.assertFalse(res_fail["ok"])
            self.assertNotIn("mysecret", res_fail["detail"])
            self.assertNotIn("tok999", res_fail["detail"])
            persisted = Path(res_fail["state_file"]).read_text(encoding="utf-8")
            self.assertNotIn("mysecret", persisted)
            self.assertNotIn("tok999", persisted)

            with self.assertRaises(ReleaseDriverError) as cm_mkt_sec:
                run_plugin_release(
                    repo,
                    "1.0.1",
                    repo_slug="haigeerlab/demo",
                    execute=True,
                    confirm_file=sec_cf,
                    codex_marketplace="https://u:mktsecret@git.example.com/x?token=mkttok",
                    runner=_make_cli_runner(),
                    push_tag=lambda r, t, s: (True, "ok"),
                    state_dir=Path(tmp) / "s_mkt_sec",
                )
            self.assertIn("--codex-marketplace", str(cm_mkt_sec.exception))
            self.assertNotIn("mktsecret", str(cm_mkt_sec.exception))
            self.assertNotIn("mkttok", str(cm_mkt_sec.exception))

    def test_custom_driver_migration_tag_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            iface_yml = (
                "version: 1\nentries:\n  check:\n    run: 'echo check-ok'\n  release_prepare:\n    run: 'echo p'\n"
                "  release_publish:\n    run: 'echo pub'\n  install_local:\n    run: 'echo in'\n"
                "  verify_install:\n    run: 'echo v'\n  release_record:\n    run: 'echo r'\n"
            )
            custom_yml = YML_AUTO_CONFIRM.replace("enabled: true\n", "enabled: true\nmigration_mode: true\n").replace(
                "mode: solo\n  driver: plugin\n", "mode: solo\n  driver: custom\n"
            )
            legacy_custom, _ = init_plugin_repo(tmp + "/leg_missing_tag", yml_text=custom_yml)
            (legacy_custom / ".github" / "autopr").mkdir(parents=True, exist_ok=True)
            (legacy_custom / ".github" / "autopr" / "interface.yml").write_text(iface_yml, encoding="utf-8")
            _git(legacy_custom, "add", "-A")
            _git(legacy_custom, "commit", "-m", "add legacy iface")
            head_c = _git(legacy_custom, "rev-parse", "HEAD")
            cf_c = _write_confirm(root / "cf_c.json", "haigeerlab/demo", "1.0.1", head_c)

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

            legacy_repo, leg_sha = init_plugin_repo(tmp + "/leg_mismatch", yml_text=custom_yml)
            (legacy_repo / ".github" / "autopr").mkdir(parents=True, exist_ok=True)
            (legacy_repo / ".github" / "autopr" / "interface.yml").write_text(iface_yml, encoding="utf-8")
            _git(legacy_repo, "add", "-A")
            _git(legacy_repo, "commit", "-m", "add legacy iface")
            new_sha = _git(legacy_repo, "rev-parse", "HEAD")
            _git(legacy_repo, "tag", "-a", "v1.0.1", "-m", "wrong target", leg_sha)
            cf_leg = _write_confirm(root / "cf_leg.json", "haigeerlab/demo", "1.0.1", new_sha)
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
