"""Tests for module `autopilot-plugin-cli` (`adapters/`, `core/lifecycle.py`, `plugins/autopilot/`, `orchestrator/cli.py`)."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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
            t4_wf.write_text(orig_t4.replace("    types: [opened,", "    branches-ignore: ['**']\n    types: [opened,"), encoding="utf-8")
            self.assertFalse(lifecycle_doctor(root_pin)["ok"])

            # Default standard-target.json resolves cleanly to declared target SHA without explicit --hub-sha
            declared_target = json.loads((ROOT / "standard-target.json").read_text(encoding="utf-8"))["hub_target"]
            root_auto_sha = Path(tmp) / "auto_sha"
            root_auto_sha.mkdir()
            auto_res = lifecycle_init(root_auto_sha, forge="github", template="service")
            self.assertTrue(auto_res["ok"])
            self.assertEqual(auto_res["hub_sha"], declared_target)
            self.assertTrue(lifecycle_doctor(root_auto_sha, expected_hub_sha=declared_target, codex_config_path=Path(tmp) / "none")["ok"])

            # Pre-v2 standard-target still requires explicit --hub-sha when omitted
            root_no_sha = Path(tmp) / "no_sha"
            root_no_sha.mkdir()
            pre_hub = Path(tmp) / "pre_hub"
            pre_hub.mkdir()
            (pre_hub / "standard-target.json").write_text(
                '{"hub_target": "b34560f8d398cd946f2fc3f0cd7526d336f59a01"}\n',
                encoding="utf-8",
            )
            with mock.patch("core.lifecycle.HUB_ROOT", pre_hub):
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
            self.assertIn("autopilot-protocol: v2", ctx)
            self.assertIn("merge=human", ctx)
            self.assertIn("本地已收紧", ctx)
            rules_txt = (isolated_plugin / "rules" / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("autopilot-protocol: v2", rules_txt)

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

    def test_hub_self_doctor_and_codex_hook_approval_states(self):
        hub_target = json.loads((ROOT / "standard-target.json").read_text(encoding="utf-8"))["hub_target"]
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Consumer repo spoofing ALL hub markers AND suffix-matching or malformed remote must NOT trigger hub self-mode or crash
            for idx, bad_remote in enumerate((
                "https://github.com/other/consumer.git",
                "https://evil.example/haigeerlab/autopilot-hub.git",
                "https://github.com/evil-haigeerlab/autopilot-hub.git",
                "http://[::1/invalid",
                "https://github.com:notaport/haigeerlab/autopilot-hub.git",
            )):
                spoof = Path(tmp) / f"spoof_{idx}"
                spoof.mkdir()
                subprocess.run(["git", "-C", str(spoof), "init", "-q"], check=True)
                subprocess.run(["git", "-C", str(spoof), "remote", "add", "origin", bad_remote], check=True)
                lifecycle_init(spoof, forge="github", template="service", hub_sha=SHA_A)
                (spoof / "rules").mkdir()
                (spoof / "rules" / "t4_guard.py").write_text("# spoof\n", encoding="utf-8")
                (spoof / "standard-target.json").write_text('{"hub_target": "' + SHA_A + '"}\n', encoding="utf-8")
                (spoof / ".github" / "workflows" / "t4-guard.yml").write_text(
                    "name: t4-guard\non:\n  workflow_call: {}\njobs:\n  noop:\n    runs-on: ubuntu-latest\n",
                    encoding="utf-8",
                )
                (spoof / ".github" / "workflows" / "self-t4-guard.yml").write_text(
                    (ROOT / ".github" / "workflows" / "self-t4-guard.yml").read_text(encoding="utf-8"),
                    encoding="utf-8",
                )
                spoof_doc = lifecycle_doctor(spoof, expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")
                self.assertFalse(spoof_doc["ok"])
                spoof_ids = {c["id"] for c in spoof_doc["checks"]}
                self.assertIn("forge:t4-guard", spoof_ids)
                self.assertNotIn("forge:self-t4-guard", spoof_ids)

            # TimeoutExpired on git remote check falls back cleanly instead of crashing doctor
            with mock.patch("adapters.forge.github.subprocess.run", side_effect=subprocess.TimeoutExpired(["git"], 5)):
                timeout_doc = lifecycle_doctor(Path(tmp) / "spoof_0", expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")
                self.assertFalse(timeout_doc["ok"])
                self.assertIn("forge:t4-guard", {c["id"] for c in timeout_doc["checks"]})

            # 2. Hermetic Hub self-doctor fixture (independent of outer repo checkout remote)
            fake_hub = Path(tmp) / "fake_hub"
            fake_hub.mkdir()
            subprocess.run(["git", "-C", str(fake_hub), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(fake_hub), "remote", "add", "origin", "https://github.com/haigeerlab/autopilot-hub.git"], check=True)
            (fake_hub / "rules").mkdir()
            (fake_hub / "rules" / "t4_guard.py").write_text("# hub\n", encoding="utf-8")
            (fake_hub / "standard-target.json").write_text('{"hub_target": "' + hub_target + '"}\n', encoding="utf-8")
            (fake_hub / ".github" / "workflows").mkdir(parents=True)
            (fake_hub / ".github" / "autopilot.yml").write_text((ROOT / ".github" / "autopilot.yml").read_text(encoding="utf-8"), encoding="utf-8")
            (fake_hub / ".github" / "workflows" / "t4-guard.yml").write_text(
                (ROOT / ".github" / "workflows" / "t4-guard.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (fake_hub / ".github" / "workflows" / "self-t4-guard.yml").write_text(
                (ROOT / ".github" / "workflows" / "self-t4-guard.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (fake_hub / ".github" / "workflows" / "self-rules.yml").write_text(
                (ROOT / ".github" / "workflows" / "self-rules.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            # Missing rules.yml -> fail specifically on forge:self-rules
            doc_miss_rules = lifecycle_doctor(fake_hub, expected_hub_sha=hub_target, codex_config_path=Path(tmp) / "none")
            self.assertFalse(doc_miss_rules["ok"])
            r_miss = next(c for c in doc_miss_rules["checks"] if c["id"] == "forge:self-rules")
            self.assertEqual(r_miss["status"], "fail")

            # Missing jobs in local rules.yml -> fail specifically on forge:self-rules
            (fake_hub / ".github" / "workflows" / "self-rules.yml").write_text(
                (ROOT / ".github" / "workflows" / "self-rules.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (fake_hub / ".github" / "workflows" / "rules.yml").write_text(
                "name: rules\non:\n  workflow_call: {}\n",
                encoding="utf-8",
            )
            self.assertEqual(
                next(c for c in lifecycle_doctor(fake_hub, expected_hub_sha=hub_target, codex_config_path=Path(tmp) / "none")["checks"] if c["id"] == "forge:self-rules")["status"],
                "fail",
            )

            # Local rules.yml with all callee jobs disabled -> fail on forge:self-rules
            (fake_hub / ".github" / "workflows" / "rules.yml").write_text(
                "name: rules\non:\n  workflow_call: {}\njobs:\n  r1:\n    if: false\n    runs-on: ubuntu-latest\n",
                encoding="utf-8",
            )
            self.assertEqual(
                next(c for c in lifecycle_doctor(fake_hub, expected_hub_sha=hub_target, codex_config_path=Path(tmp) / "none")["checks"] if c["id"] == "forge:self-rules")["status"],
                "fail",
            )

            # rules.yml present with jobs, test `workflow_dispatch`-only trigger -> fail on forge:self-rules
            (fake_hub / ".github" / "workflows" / "rules.yml").write_text(
                (ROOT / ".github" / "workflows" / "rules.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (fake_hub / ".github" / "workflows" / "self-rules.yml").write_text(
                "name: self-rules\non: [workflow_dispatch]\njobs:\n  rules:\n    uses: ./.github/workflows/rules.yml\n",
                encoding="utf-8",
            )
            doc_no_pr = lifecycle_doctor(fake_hub, expected_hub_sha=hub_target, codex_config_path=Path(tmp) / "none")
            self.assertFalse(doc_no_pr["ok"])
            self.assertEqual(next(c for c in doc_no_pr["checks"] if c["id"] == "forge:self-rules")["status"], "fail")

            # branches-ignore / paths-ignore filtering out PRs, or invalid scalar PR triggers -> fail on forge:self-rules
            (fake_hub / ".github" / "workflows" / "self-rules.yml").write_text(
                "name: self-rules\non:\n  pull_request:\n    branches-ignore:\n      - '**'\njobs:\n  rules:\n    uses: ./.github/workflows/rules.yml\n",
                encoding="utf-8",
            )
            doc_filtered = lifecycle_doctor(fake_hub, expected_hub_sha=hub_target, codex_config_path=Path(tmp) / "none")
            self.assertFalse(doc_filtered["ok"])
            self.assertEqual(next(c for c in doc_filtered["checks"] if c["id"] == "forge:self-rules")["status"], "fail")

            (fake_hub / ".github" / "workflows" / "self-rules.yml").write_text(
                "name: self-rules\non:\n  pull_request:\n    types: opened\njobs:\n  rules:\n    uses: ./.github/workflows/rules.yml\n",
                encoding="utf-8",
            )
            self.assertEqual(
                next(c for c in lifecycle_doctor(fake_hub, expected_hub_sha=hub_target, codex_config_path=Path(tmp) / "none")["checks"] if c["id"] == "forge:self-rules")["status"],
                "fail",
            )

            # Job disabled with `if: false` or `${{ false }}` -> fail specifically on forge:self-rules
            for cond in ("false", "${{ false }}"):
                (fake_hub / ".github" / "workflows" / "self-rules.yml").write_text(
                    f"name: self-rules\non: [pull_request]\njobs:\n  rules:\n    if: {cond}\n    uses: ./.github/workflows/rules.yml\n",
                    encoding="utf-8",
                )
                doc_dis_rules = lifecycle_doctor(fake_hub, expected_hub_sha=hub_target, codex_config_path=Path(tmp) / "none")
                self.assertFalse(doc_dis_rules["ok"])
                r_dis = next(c for c in doc_dis_rules["checks"] if c["id"] == "forge:self-rules")
                self.assertEqual(r_dis["status"], "fail")

            # Valid hub self workflows -> ok with expected check IDs; T4 caller with branches-ignore must fail
            bad_self_t4 = (ROOT / ".github" / "workflows" / "self-t4-guard.yml").read_text(encoding="utf-8").replace(
                "    types: [opened,", "    branches-ignore:\n      - '**'\n    types: [opened,"
            )
            (fake_hub / ".github" / "workflows" / "self-t4-guard.yml").write_text(bad_self_t4, encoding="utf-8")
            (fake_hub / ".github" / "workflows" / "self-rules.yml").write_text(
                (ROOT / ".github" / "workflows" / "self-rules.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            doc_t4_filt = lifecycle_doctor(fake_hub, expected_hub_sha=hub_target, codex_config_path=Path(tmp) / "none")
            self.assertFalse(doc_t4_filt["ok"])
            self.assertEqual(next(c for c in doc_t4_filt["checks"] if c["id"] == "forge:self-t4-guard")["status"], "fail")

            (fake_hub / ".github" / "workflows" / "self-t4-guard.yml").write_text(
                (ROOT / ".github" / "workflows" / "self-t4-guard.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            hub_doc = lifecycle_doctor(fake_hub, expected_hub_sha=hub_target, codex_config_path=Path(tmp) / "none")
            self.assertTrue(hub_doc["ok"], hub_doc)
            ids = {c["id"]: c["status"] for c in hub_doc["checks"]}
            self.assertEqual(ids.get("forge:self-t4-guard"), "ok")
            self.assertEqual(ids.get("forge:self-rules"), "ok")

            # Verify t4_guard evaluates ROOT's migration_mode=false .github/autopilot.yml cleanly after legacy removal
            from rules import t4_guard
            base_gov, base_risk_cfg = t4_guard._load_base_config(fake_hub)
            self.assertIsNotNone(base_gov)
            self.assertFalse(base_gov["migration_mode"])
            self.assertEqual(base_risk_cfg["T4"], ["orchestrator/token.py", "risk/templates.json"])

            subprocess.run(["git", "-C", str(fake_hub), "config", "user.email", "ci@example.com"], check=True)
            subprocess.run(["git", "-C", str(fake_hub), "config", "user.name", "CI Bot"], check=True)
            subprocess.run(["git", "-C", str(fake_hub), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(fake_hub), "commit", "-q", "-m", "init: hub"], check=True)
            fake_base_sha = subprocess.check_output(["git", "-C", str(fake_hub), "rev-parse", "HEAD"], text=True).strip()

            for t4_file in ("orchestrator/token.py", "risk/templates.json"):
                res_t4 = t4_guard.evaluate_t4_guard({
                    "repo": "haigeerlab/autopilot-hub",
                    "pr_number": 999,
                    "base_ref": "main",
                    "base_sha": fake_base_sha,
                    "head_sha": "b" * 40,
                    "pr_author": "dev",
                    "base_checkout": str(fake_hub),
                    "files": [{"filename": t4_file, "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@\n+x\n"}],
                    "reviews": [],
                    "comments": [],
                    "timeline_events": [],
                    "permissions": {},
                    "auto_merge": None,
                })
                self.assertFalse(res_t4["ok"], t4_file)
                self.assertTrue(res_t4["t4"], t4_file)
                self.assertEqual(res_t4["reason"], "t4-approval-required", t4_file)
            res_low = t4_guard.evaluate_t4_guard({
                "repo": "haigeerlab/autopilot-hub",
                "pr_number": 999,
                "base_ref": "main",
                "base_sha": fake_base_sha,
                "head_sha": "b" * 40,
                "pr_author": "dev",
                "base_checkout": str(fake_hub),
                "files": [{"filename": "README.md", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@\n+x\n"}],
                "reviews": [],
                "comments": [],
                "timeline_events": [],
                "permissions": {},
                "auto_merge": None,
            })
            self.assertTrue(res_low["ok"], res_low)
            self.assertFalse(res_low["t4"], res_low)

            # Paired control on a custom ordinary path: passes by default, blocked as T4 when declared in risk.T4
            res_custom_default = t4_guard.evaluate_t4_guard({
                "repo": "haigeerlab/autopilot-hub",
                "pr_number": 999,
                "base_ref": "main",
                "base_sha": fake_base_sha,
                "head_sha": "b" * 40,
                "pr_author": "dev",
                "base_checkout": str(fake_hub),
                "files": [{"filename": "tools/custom_helper.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@\n+x\n"}],
                "reviews": [],
                "comments": [],
                "timeline_events": [],
                "permissions": {},
                "auto_merge": None,
            })
            self.assertTrue(res_custom_default["ok"])
            self.assertFalse(res_custom_default["t4"])

            orig_yml = (fake_hub / ".github" / "autopilot.yml").read_text(encoding="utf-8")
            (fake_hub / ".github" / "autopilot.yml").write_text(
                orig_yml.replace('    - "risk/templates.json"', '    - "risk/templates.json"\n    - "tools/custom_helper.py"'),
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(fake_hub), "add", ".github/autopilot.yml"], check=True)
            subprocess.run(["git", "-C", str(fake_hub), "commit", "-q", "-m", "feat: protect custom helper"], check=True)
            fake_base_sha_2 = subprocess.check_output(["git", "-C", str(fake_hub), "rev-parse", "HEAD"], text=True).strip()
            res_custom_t4 = t4_guard.evaluate_t4_guard({
                "repo": "haigeerlab/autopilot-hub",
                "pr_number": 999,
                "base_ref": "main",
                "base_sha": fake_base_sha_2,
                "head_sha": "b" * 40,
                "pr_author": "dev",
                "base_checkout": str(fake_hub),
                "files": [{"filename": "tools/custom_helper.py", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@\n+x\n"}],
                "reviews": [],
                "comments": [],
                "timeline_events": [],
                "permissions": {},
                "auto_merge": None,
            })
            self.assertFalse(res_custom_t4["ok"])
            self.assertTrue(res_custom_t4["t4"])
            self.assertEqual(res_custom_t4["reason"], "t4-approval-required")

            # 3. Codex hook states (never false-green `ok`):
            #    quoted/commented keys, multiline TOML strings containing `enabled = true`, invalid TOML, disabled, unknown record
            proj = Path(tmp) / "codex_proj"
            proj.mkdir()
            lifecycle_init(proj, forge="github", template="service", hub_sha=SHA_A)
            cfg = Path(tmp) / "config.toml"
            sec_key = 'hooks.state."autopilot@autopilot-marketplace:hooks/hooks.json:session_start:0:0"'

            # Quoted `"enabled" = true # active` with missing hooks.state -> warn (pending-approval)
            cfg.write_text('[plugins."autopilot@autopilot-marketplace"]\n"enabled" = true # active\n', encoding="utf-8")
            c_pending = next(c for c in lifecycle_doctor(proj, expected_hub_sha=SHA_A, codex_config_path=cfg)["checks"] if c["id"] == "host:codex-hook")
            self.assertEqual(c_pending["status"], "warn")
            self.assertIn("pending-approval", c_pending["detail"])

            # Real disabled hook followed by multiline TOML string containing `enabled = true` MUST still report disabled
            cfg.write_text(
                '[plugins."autopilot@autopilot-marketplace"]\nenabled = true # active\n'
                f'[{sec_key}] # comment\n'
                'trusted_hash = "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"\n'
                '"enabled" = false # disabled\n'
                'note = """\n'
                'enabled = true\n'
                '"""\n',
                encoding="utf-8",
            )
            c_dis = next(c for c in lifecycle_doctor(proj, expected_hub_sha=SHA_A, codex_config_path=cfg)["checks"] if c["id"] == "host:codex-hook")
            self.assertEqual(c_dis["status"], "warn")
            self.assertIn("disabled", c_dis["detail"])

            # Invalid TOML syntax -> fail-closed warn (unknown), never crashes doctor
            cfg.write_text('[plugins."autopilot@autopilot-marketplace"\nenabled = true\n', encoding="utf-8")
            c_bad_toml = next(c for c in lifecycle_doctor(proj, expected_hub_sha=SHA_A, codex_config_path=cfg)["checks"] if c["id"] == "host:codex-hook")
            self.assertEqual(c_bad_toml["status"], "warn")
            self.assertIn("unknown", c_bad_toml["detail"])

            # Quoted `'...'` TOML table header, spaces around dots, and inline table under `[plugins]` behave identically on both paths
            from core.lifecycle import _parse_codex_tables
            parsed_sq = _parse_codex_tables("[plugins . 'autopilot@autopilot-marketplace']\nenabled = true\n", force_fallback=True)
            self.assertTrue(parsed_sq["plugins"]["autopilot@autopilot-marketplace"]["enabled"])
            inline_toml = '[plugins]\n"autopilot@autopilot-marketplace" = { enabled = true }\n'
            self.assertTrue(_parse_codex_tables(inline_toml, force_fallback=True)["plugins"]["autopilot@autopilot-marketplace"]["enabled"])
            self.assertTrue(_parse_codex_tables(inline_toml)["plugins"]["autopilot@autopilot-marketplace"]["enabled"])

            # Verify doctor sets repo_ok=True, host_ready=False, and surfaces host pending warning in summary
            cfg.write_text('[plugins . "autopilot@autopilot-marketplace"]\nenabled = true\n', encoding="utf-8")
            doc_host_warn = lifecycle_doctor(proj, expected_hub_sha=SHA_A, codex_config_path=cfg)
            self.assertTrue(doc_host_warn["repo_ok"])
            self.assertFalse(doc_host_warn["host_ready"])
            self.assertIn("宿主提醒", doc_host_warn["summary"])

            # Top-level dotted keys + CODEX_HOME override -> same doctor output across both parsers
            dotted_toml = 'plugins."autopilot@autopilot-marketplace".enabled = true\n'
            self.assertTrue(_parse_codex_tables(dotted_toml, force_fallback=True)["plugins"]["autopilot@autopilot-marketplace"]["enabled"])
            self.assertTrue(_parse_codex_tables(dotted_toml)["plugins"]["autopilot@autopilot-marketplace"]["enabled"])

            # Multiline TOML array in unrelated section must parse cleanly on Python 3.9/3.10 fallback
            ml_arr_toml = (
                '[other]\nroots = [\n  "/a",\n  "/b"\n]\n'
                '[plugins."autopilot@autopilot-marketplace"]\nenabled = true\n'
            )
            self.assertTrue(_parse_codex_tables(ml_arr_toml, force_fallback=True)["plugins"]["autopilot@autopilot-marketplace"]["enabled"])
            self.assertTrue(_parse_codex_tables(ml_arr_toml)["plugins"]["autopilot@autopilot-marketplace"]["enabled"])

            codex_home_dir = Path(tmp) / "custom_codex_home"
            codex_home_dir.mkdir()
            (codex_home_dir / "config.toml").write_text(dotted_toml, encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home_dir)}):
                doc_custom_home = lifecycle_doctor(proj, expected_hub_sha=SHA_A)
                self.assertFalse(doc_custom_home["host_ready"])
                self.assertEqual(next(c for c in doc_custom_home["checks"] if c["id"] == "host:codex-hook")["status"], "warn")

            # Path.home() RuntimeError must report warn(unknown) instead of crashing doctor
            with mock.patch.dict(os.environ, {"CODEX_HOME": ""}):
                with mock.patch("core.lifecycle.Path.home", side_effect=RuntimeError("HOME unavailable")):
                    home_err_doc = lifecycle_doctor(proj, expected_hub_sha=SHA_A)
                    self.assertEqual(
                        next(c for c in home_err_doc["checks"] if c["id"] == "host:codex-hook")["status"],
                        "warn",
                    )

            # Invalid UTF-8 bytes in config.toml -> fail-closed warn (unknown), never crashes doctor
            cfg.write_bytes(b"\xff\xfeinvalid-utf8")
            c_bad_utf8 = next(c for c in lifecycle_doctor(proj, expected_hub_sha=SHA_A, codex_config_path=cfg)["checks"] if c["id"] == "host:codex-hook")
            self.assertEqual(c_bad_utf8["status"], "warn")
            self.assertIn("unknown", c_bad_utf8["detail"])

            # Existing real-format trusted_hash + enabled = true -> warn (unknown) because Codex private digest is unverified externally
            cfg.write_text(
                '[plugins."autopilot@autopilot-marketplace"]\nenabled = true\n'
                f'[{sec_key}]\n'
                'trusted_hash = "sha256:a0e3c3b2962cc28ecd5c6a9b04bbda9a135326ec294f5204519fb796b9f5da60"\n'
                'trusted_content_hash = "sha256:1094546673f6dcad1729bc59fe63fcfee705299a837751795e2d03595ee3d67d"\n'
                'enabled = true\n',
                encoding="utf-8",
            )
            c_rec = next(c for c in lifecycle_doctor(proj, expected_hub_sha=SHA_A, codex_config_path=cfg)["checks"] if c["id"] == "host:codex-hook")
            self.assertEqual(c_rec["status"], "warn")
            self.assertIn("unknown", c_rec["detail"])
            self.assertIn("绝不假报绿", c_rec["detail"])


if __name__ == "__main__":
    unittest.main()
