"""Tests for module `autopilot-plugin-cli` (`adapters/`, `core/lifecycle.py`, `plugins/autopilot/`, `orchestrator/cli.py`)."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SHA_A = "a" * 40
SHA_B = "b" * 40

get_forge_adapter = None
get_project_adapter = None
LifecycleError = None
lifecycle_doctor = None
lifecycle_init = None
lifecycle_sync_pin = None
lifecycle_teardown = None
lifecycle_upgrade = None
hub_cli = None
frontmatter = None
version_consistency = None


def setUpModule():
    global get_forge_adapter, get_project_adapter, LifecycleError
    global lifecycle_doctor, lifecycle_init, lifecycle_sync_pin, lifecycle_teardown, lifecycle_upgrade
    global hub_cli, frontmatter, version_consistency
    from adapters.forge import get_forge_adapter as _gfa
    from adapters.project import get_project_adapter as _gpa
    from core.lifecycle import (
        LifecycleError as _LE,
        lifecycle_doctor as _ld,
        lifecycle_init as _li,
        lifecycle_sync_pin as _lsp,
        lifecycle_teardown as _lt,
        lifecycle_upgrade as _lu,
    )
    from orchestrator import cli as _hc
    from rules import frontmatter as _fm, version_consistency as _vc
    get_forge_adapter = _gfa
    get_project_adapter = _gpa
    LifecycleError = _LE
    lifecycle_doctor = _ld
    lifecycle_init = _li
    lifecycle_sync_pin = _lsp
    lifecycle_teardown = _lt
    lifecycle_upgrade = _lu
    hub_cli = _hc
    frontmatter = _fm
    version_consistency = _vc


class AutopilotPluginCliTest(unittest.TestCase):
    def test_forge_adapters_github_vs_gitlab_manual_only(self):
        gh = get_forge_adapter("github")
        gl = get_forge_adapter("gitlab")
        self.assertEqual(gh.governance_relpath, ".github/autopilot.yml")
        self.assertEqual(gl.governance_relpath, ".gitlab/autopilot.yml")
        self.assertIn("auto", gh.allowed_merge_modes)
        self.assertEqual(gl.allowed_merge_modes, ("human",))
        self.assertTrue(gl.manual_only)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lifecycle_init(root, forge="gitlab", template="service", hub_sha=SHA_A)
            self.assertTrue((root / ".gitlab" / "autopilot.yml").is_file())
            self.assertFalse((root / ".github" / "workflows" / "t4-guard.yml").exists())
            doc = lifecycle_doctor(root, expected_hub_sha=SHA_A)
            self.assertTrue(doc["ok"])
            self.assertEqual(doc["forge"], "gitlab")
            na_items = [c for c in doc["checks"] if c["status"] == "N/A"]
            self.assertTrue(any("t4-guard" in c["id"] for c in na_items))

    def test_project_adapters_generate_valid_configs(self):
        for tpl in ("plugin", "frontend", "service"):
            adapter = get_project_adapter(tpl)
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                if tpl == "plugin":
                    (root / "plugins" / "sample" / ".claude-plugin").mkdir(parents=True)
                    (root / "plugins" / "sample" / ".claude-plugin" / "plugin.json").write_text(
                        '{"name": "sample", "version": "0.1.0"}', encoding="utf-8"
                    )
                res = lifecycle_init(root, forge="github", template=tpl, hub_sha=SHA_A)
                self.assertEqual(res["template"], tpl)
                doc = lifecycle_doctor(root, expected_hub_sha=SHA_A)
                self.assertTrue(doc["ok"], doc)
                self.assertIn(adapter.template, str(doc))

    def test_init_rejects_cross_forge_and_legacy_conflicts_and_doctor_checks_per_job_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root_cf = Path(tmp) / "cross"
            root_cf.mkdir()
            (root_cf / ".gitlab").mkdir()
            (root_cf / ".gitlab" / "autopilot.yml").write_text("version: 1\n", encoding="utf-8")
            with self.assertRaises(LifecycleError):
                lifecycle_init(root_cf, forge="github", template="service", hub_sha=SHA_A)

            root_leg = Path(tmp) / "legacy"
            root_leg.mkdir()
            (root_leg / ".github" / "autopr").mkdir(parents=True)
            (root_leg / ".github" / "autopr" / "risk-tiers.yml").write_text("extends: service\n", encoding="utf-8")
            with self.assertRaises(LifecycleError):
                lifecycle_init(root_leg, forge="github", template="service", hub_sha=SHA_A)
            self.assertFalse((root_leg / ".github" / "autopilot.yml").exists())

            # doctor detects missing/wrong workflow target and inconsistent uses vs hub_ref even without expected_hub_sha
            root_pin = Path(tmp) / "pin"
            root_pin.mkdir()
            lifecycle_init(root_pin, forge="github", template="service", hub_sha=SHA_A)
            t4_wf = root_pin / ".github" / "workflows" / "t4-guard.yml"
            orig_t4 = t4_wf.read_text(encoding="utf-8")
            t4_wf.write_text(orig_t4.replace(f"hub_ref: {SHA_A}", f"hub_ref: {SHA_B}"), encoding="utf-8")
            doc_bad = lifecycle_doctor(root_pin)
            self.assertFalse(doc_bad["ok"])
            self.assertTrue(any(c["status"] == "fail" and c["id"] == "forge:t4-guard" for c in doc_bad["checks"]))

            # doctor fails if t4-guard.yml calls rules.yml instead of t4-guard.yml, drops required triggers, or disables job
            t4_wf.write_text(orig_t4.replace("/.github/workflows/t4-guard.yml@", "/.github/workflows/rules.yml@"), encoding="utf-8")
            self.assertFalse(lifecycle_doctor(root_pin)["ok"])
            t4_wf.write_text(orig_t4.replace("[created, edited, deleted]", "[created]"), encoding="utf-8")
            self.assertFalse(lifecycle_doctor(root_pin)["ok"])
            t4_wf.write_text(orig_t4.replace("  t4-guard:\n", "  t4-guard:\n    if: false\n"), encoding="utf-8")
            self.assertFalse(lifecycle_doctor(root_pin)["ok"])
            t4_wf.write_text("name: custom\non: [pull_request]\njobs:\n  noop:\n    runs-on: ubuntu-latest\n", encoding="utf-8")
            self.assertFalse(lifecycle_doctor(root_pin)["ok"])

            # Pre-v2 standard-target requires explicit --hub-sha when omitted
            root_no_sha = Path(tmp) / "no_sha"
            root_no_sha.mkdir()
            with self.assertRaises(LifecycleError):
                lifecycle_init(root_no_sha, forge="github", template="service")

            # Pre-existing custom workflow not generated by init is preserved by teardown
            root_keep = Path(tmp) / "keep_wf"
            (root_keep / ".github" / "workflows").mkdir(parents=True)
            custom_wf = root_keep / ".github" / "workflows" / "t4-guard.yml"
            custom_wf.write_text("# custom existing workflow\nname: custom\n", encoding="utf-8")
            lifecycle_init(root_keep, forge="github", template="service", hub_sha=SHA_A)
            td_res = lifecycle_teardown(root_keep)
            self.assertTrue(custom_wf.is_file())
            self.assertIn(".github/workflows/t4-guard.yml", td_res["preserved"])
            self.assertIn(".github/workflows/autopilot-rules.yml", td_res["removed"])

    def test_init_sync_pin_upgrade_and_teardown_preserves_agent_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent_cfg = root / ".agent" / "config.json"
            agent_cfg.parent.mkdir(parents=True)
            original_agent = '{"spec_guard": {"workflow": "lite"}, "takeover": {"preset": "autopilot"}}\n'
            agent_cfg.write_text(original_agent, encoding="utf-8")

            lifecycle_init(root, forge="github", template="service", hub_sha=SHA_A)
            t4_wf = root / ".github" / "workflows" / "t4-guard.yml"
            self.assertIn(SHA_A, t4_wf.read_text(encoding="utf-8"))

            bad_doc = lifecycle_doctor(root, expected_hub_sha=SHA_B)
            self.assertFalse(bad_doc["ok"])

            lifecycle_sync_pin(root, hub_sha=SHA_B)
            self.assertIn(SHA_B, t4_wf.read_text(encoding="utf-8"))
            self.assertNotIn(SHA_A, t4_wf.read_text(encoding="utf-8"))
            self.assertTrue(lifecycle_doctor(root, expected_hub_sha=SHA_B)["ok"])

            with self.assertRaises(LifecycleError):
                lifecycle_sync_pin(root, hub_sha="not-a-sha")

            up_dry = lifecycle_upgrade(root, hub_sha=SHA_A, dry_run=True)
            self.assertIn(SHA_B, t4_wf.read_text(encoding="utf-8"))
            self.assertTrue(up_dry["changed"])
            lifecycle_upgrade(root, hub_sha=SHA_A, dry_run=False)
            self.assertIn(SHA_A, t4_wf.read_text(encoding="utf-8"))

            lifecycle_teardown(root)
            self.assertFalse((root / ".github" / "autopilot.yml").exists())
            self.assertFalse(t4_wf.exists())
            self.assertTrue(agent_cfg.is_file())
            self.assertEqual(agent_cfg.read_text(encoding="utf-8"), original_agent)

    def test_standalone_plugin_bundle_works_without_hub_checkout(self):
        # Copy plugins/autopilot to an isolated directory outside autopilot-hub to verify zero external dependency
        src_plugin = ROOT / "plugins" / "autopilot"
        with tempfile.TemporaryDirectory() as tmp:
            isolated_plugin = Path(tmp) / "cache" / "autopilot" / "0.1.0"
            shutil.copytree(src_plugin, isolated_plugin)
            proj = Path(tmp) / "target_proj"
            proj.mkdir()

            hook_script = isolated_plugin / "hooks" / "session-protocol.py"
            plugin_cli = isolated_plugin / "scripts" / "cli.py"

            # Absent governance -> silent exit 0
            p_absent = subprocess.run(
                [sys.executable, "-B", str(hook_script), "--project-dir", str(proj)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_absent.returncode, 0)
            self.assertEqual(p_absent.stdout.strip(), "")

            # Init from standalone plugin bundle
            p_init = subprocess.run(
                [sys.executable, "-B", str(plugin_cli), "init", "--repo", str(proj), "--template", "service", "--hub-sha", SHA_A, "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_init.returncode, 0, p_init.stderr)

            # SessionStart outputs effective takeover context
            (proj / ".agent").mkdir()
            (proj / ".agent" / "config.json").write_text('{"takeover": {"preset": "design"}}', encoding="utf-8")
            p_active = subprocess.run(
                [sys.executable, "-B", str(hook_script), "--project-dir", str(proj)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_active.returncode, 0, p_active.stderr)
            payload = json.loads(p_active.stdout)
            ctx = payload["hookSpecificOutput"]["additionalContext"]
            self.assertIn("merge=human", ctx)
            self.assertIn("本地已收紧", ctx)

            # Release dry-run from standalone plugin bundle (no autopilot-hub checkout parent needed)
            plugin_proj = Path(tmp) / "sample_plugin_repo"
            plugin_proj.mkdir()
            subprocess.run(["git", "-C", str(plugin_proj), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(plugin_proj), "config", "user.email", "ci@example.com"], check=True)
            subprocess.run(["git", "-C", str(plugin_proj), "config", "user.name", "CI Bot"], check=True)
            (plugin_proj / "plugins" / "sample" / ".claude-plugin").mkdir(parents=True)
            (plugin_proj / "plugins" / "sample" / ".claude-plugin" / "plugin.json").write_text('{"name": "sample", "version": "1.0.0"}', encoding="utf-8")
            subprocess.run(["git", "-C", str(plugin_proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(plugin_proj), "commit", "-q", "-m", "init: sample"], check=True)
            subprocess.run(
                [sys.executable, "-B", str(plugin_cli), "init", "--repo", str(plugin_proj), "--template", "plugin", "--hub-sha", SHA_A, "--json"],
                check=True,
                capture_output=True,
            )
            p_rel = subprocess.run(
                [sys.executable, "-B", str(plugin_cli), "release", "--repo", str(plugin_proj), "--version", "1.0.1", "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_rel.returncode, 0, p_rel.stderr)
            self.assertEqual(json.loads(p_rel.stdout)["driver"], "plugin")

            # enabled: false -> silent exit 0
            yml_path = proj / ".github" / "autopilot.yml"
            yml_path.write_text(yml_path.read_text(encoding="utf-8").replace("enabled: true", "enabled: false"), encoding="utf-8")
            p_off = subprocess.run(
                [sys.executable, "-B", str(hook_script), "--project-dir", str(proj)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_off.returncode, 0)
            self.assertEqual(p_off.stdout.strip(), "")

    def test_bundled_runtime_parity_orchestrator_fail_closed_and_manifests(self):
        # 1. Bundled runtime parity check
        rt = ROOT / "plugins" / "autopilot" / "runtime"
        for rel in (
            "core/__init__.py", "core/config.py", "core/lifecycle.py",
            "adapters/__init__.py",
            "adapters/forge/__init__.py", "adapters/forge/github.py", "adapters/forge/gitlab.py",
            "adapters/project/__init__.py", "adapters/project/plugin.py", "adapters/project/frontend.py", "adapters/project/service.py",
            "checkup/__init__.py", "checkup/yamlsub.py",
            "admission/__init__.py", "admission/decide.py",
            "risk/__init__.py", "risk/tiers.py", "risk/templates.json",
            "pipeline/__init__.py", "pipeline/solo.py",
            "pipeline/drivers/__init__.py", "pipeline/drivers/plugin_driver.py",
            "standard-target.json",
        ):
            self.assertEqual((rt / rel).read_bytes(), (ROOT / rel).read_bytes(), f"runtime drift: {rel}")

        # 2. orchestrator/cli explicit --repo lookup failure must NOT fall back to CWD
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = hub_cli.main(["doctor", "--repo", "unknown/missing-repo"])
            self.assertEqual(rc, 2)
            self.assertIn("找不到", err.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc2 = hub_cli.main(["init", "--checkout", tmp, "--template", "service", "--hub-sha", SHA_A, "--json"])
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(out.getvalue())["ok"])

        self.assertEqual(version_consistency.check(str(ROOT)), [])
        self.assertEqual(frontmatter.check(str(ROOT)), [])


if __name__ == "__main__":
    unittest.main()
