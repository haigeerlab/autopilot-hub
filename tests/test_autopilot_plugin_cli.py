"""Tests for module `autopilot-plugin-cli` (`adapters/`, `core/lifecycle.py`, `plugins/autopilot/`)."""
from __future__ import annotations

import contextlib
import importlib.util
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
plugin_cli = None
frontmatter = None
version_consistency = None


def _load_plugin_cli():
    spec = importlib.util.spec_from_file_location(
        "autopilot_plugin_cli_under_test",
        ROOT / "plugins" / "autopilot" / "scripts" / "cli.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def setUpModule():
    global get_forge_adapter, get_project_adapter, LifecycleError
    global lifecycle_doctor, lifecycle_init, lifecycle_sync_pin, lifecycle_teardown, lifecycle_upgrade
    global plugin_cli, frontmatter, version_consistency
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
    from rules import frontmatter as _fm, version_consistency as _vc
    get_forge_adapter = _gfa
    get_project_adapter = _gpa
    LifecycleError = _LE
    lifecycle_doctor = _ld
    lifecycle_init = _li
    lifecycle_sync_pin = _lsp
    lifecycle_teardown = _lt
    lifecycle_upgrade = _lu
    plugin_cli = _load_plugin_cli()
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
            self.assertTrue("issue_comment: # zizmor: ignore[dangerous-triggers]" in orig_t4 and "statuses: write" in orig_t4 and "checks: write" not in orig_t4)
            self.assertIn("checks: write", (root_pin / ".github" / "workflows" / "autopilot-rules.yml").read_text(encoding="utf-8"))
            t4_wf.write_text(orig_t4.replace(f"hub_ref: {SHA_A}", f"hub_ref: {SHA_B}"), encoding="utf-8")
            doc_bad = lifecycle_doctor(root_pin)
            self.assertFalse(doc_bad["ok"])
            self.assertTrue(any(c["status"] == "fail" and c["id"] == "forge:t4-guard" for c in doc_bad["checks"]))

            # doctor fails if t4-guard.yml calls rules.yml instead of t4-guard.yml, drops required triggers, or disables job
            for bad in (
                orig_t4.replace("/.github/workflows/t4-guard.yml@", "/.github/workflows/rules.yml@"),
                orig_t4.replace("[created, edited, deleted]", "[created]"),
                orig_t4.replace("  t4-guard:\n", "  t4-guard:\n    if: false\n"),
                "name: custom\non: [pull_request]\njobs:\n  noop:\n    runs-on: ubuntu-latest\n",
                orig_t4.replace("    types: [opened,", "    branches-ignore: ['**']\n    types: [opened,"),
            ):
                t4_wf.write_text(bad, encoding="utf-8")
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
            iso_env = dict(os.environ, AUTOPILOT_STATE_DIR=str(Path(tmp) / "isolated_state"))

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
                [sys.executable, "-B", str(plugin_cli), "init", "--repo", str(proj), "--template", "service", "--hub-sha", SHA_A, "--confirm", "--json"],
                capture_output=True,
                text=True,
                env=iso_env,
                check=False,
            )
            self.assertEqual(p_init.returncode, 0, p_init.stderr)

            # SessionStart single-file cold start (before creating .agent/config.json)
            p_single = subprocess.run(
                [sys.executable, "-B", str(hook_script), "--project-dir", str(proj)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_single.returncode, 0, p_single.stderr)
            ctx_single = json.loads(p_single.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("autopilot-protocol: v2", ctx_single)
            self.assertIn("merge=auto", ctx_single)
            self.assertNotIn("tightened", ctx_single)

            # SessionStart outputs tightened takeover context when .agent/config.json is present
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
            ctx.encode("ascii")
            self.assertLessEqual(len(ctx.encode("ascii")), 320)
            self.assertIn("autopilot-protocol: v2", ctx)
            self.assertIn("merge=human", ctx)
            self.assertIn("tightened", ctx)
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
                [sys.executable, "-B", str(plugin_cli), "init", "--repo", str(plugin_proj), "--template", "plugin", "--hub-sha", SHA_A, "--confirm", "--json"],
                check=True,
                capture_output=True,
                env=iso_env,
            )
            p_rel = subprocess.run(
                [sys.executable, "-B", str(plugin_cli), "release", "--repo", str(plugin_proj), "--version", "1.0.1", "--json"],
                capture_output=True,
                text=True,
                env=iso_env,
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
            "core/__init__.py", "core/config.py", "core/harness.py", "core/verify.py", "core/metrics.py", "core/lifecycle.py",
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

        # 2. plugin CLI explicit --repo lookup failure must fail closed without falling back to CWD
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = plugin_cli.main(["doctor", "--repo", str(Path(tmp) / "missing-repo")])
            self.assertEqual(rc, 2)
            self.assertIn("不存在", err.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc2 = plugin_cli.main(["init", "--repo", tmp, "--template", "service", "--hub-sha", SHA_A, "--confirm", "--json"])
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(out.getvalue())["ok"])

        self.assertEqual(version_consistency.check(str(ROOT)), [])
        self.assertEqual(frontmatter.check(str(ROOT)), [])
        exposed_skills = {p.name for p in (ROOT / "plugins" / "autopilot" / "skills").iterdir() if p.is_dir()}
        self.assertEqual(exposed_skills, {"autopilot-ops"})
        ops_md = ROOT / "plugins" / "autopilot" / "references" / "maintainer-ops.md"
        promo_md = ROOT / "plugins" / "autopilot" / "references" / "correction-promotion.md"
        self.assertTrue(ops_md.is_file())
        self.assertTrue(promo_md.is_file())
        promo_text = promo_md.read_text(encoding="utf-8")
        for token in ("Q1", "Q5", "失败证明"):
            self.assertIn(token, promo_text)
        self.assertIn("correction-promotion.md", ops_md.read_text(encoding="utf-8"))
        self.assertFalse((ROOT / "skills" / "correction-promotion" / "SKILL.md").exists())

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
            self.assertEqual(base_risk_cfg["T4"], ["risk/templates.json"])

            subprocess.run(["git", "-C", str(fake_hub), "config", "user.email", "ci@example.com"], check=True)
            subprocess.run(["git", "-C", str(fake_hub), "config", "user.name", "CI Bot"], check=True)
            subprocess.run(["git", "-C", str(fake_hub), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(fake_hub), "commit", "-q", "-m", "init: hub"], check=True)
            fake_base_sha = subprocess.check_output(["git", "-C", str(fake_hub), "rev-parse", "HEAD"], text=True).strip()

            for t4_file in ("risk/templates.json",):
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

    def test_embedded_rules_in_ci_yml_and_sync_pin(self) -> None:
        from core.lifecycle import LifecycleError, lifecycle_doctor, lifecycle_init, lifecycle_sync_pin, lifecycle_upgrade

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "embedded_repo"
            repo.mkdir()
            lifecycle_init(repo, forge="github", template="service", hub_sha=SHA_A)
            # Remove standalone autopilot-rules.yml and embed rules job inside ci.yml + checkout pins in ci.yml & release-tag.yml
            (repo / ".github" / "workflows" / "autopilot-rules.yml").unlink()
            extra_ref = SHA_A + "abcde"  # 45 chars > 40: must NOT be truncated or rewritten
            ci_yml = (
                "name: CI\n"
                "on:\n"
                "  pull_request:\n"
                "    types: [opened, synchronize, reopened, edited]\n"
                "  push:\n"
                "    branches: [main]\n"
                "permissions: {}\n"
                "jobs:\n"
                "  lint:\n"
                "    runs-on: ubuntu-24.04\n"
                "    steps:\n"
                "      - name: Check out autopilot-hub (reversed key order + comment)\n"
                "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
                "        with:\n"
                f"          ref: '{SHA_A}' # keep comment\n"
                "          fetch-depth: 0\n"
                "          repository: haigeerlab/autopilot-hub\n"
                "      - name: Unrelated action with hub_ref input\n"
                "        uses: some/other-action@v1\n"
                "        with:\n"
                f"          hub_ref: {SHA_A}\n"
                f"          ref: {extra_ref}\n"
                "      - name: Decoy checkout in block scalar\n"
                "        run: |\n"
                "          repository: haigeerlab/autopilot-hub\n"
                f"          ref: {SHA_A}\n"
                "  rules:\n"
                "    if: github.event_name == 'pull_request'\n"
                "    permissions:\n"
                "      contents: read\n"
                "      checks: write\n"
                "      pull-requests: read\n"
                f"    uses: haigeerlab/autopilot-hub/.github/workflows/rules.yml@{SHA_A}\n"
                "    with:\n"
                f"      hub_ref: {SHA_A}\n"
                "      mode: report\n"
            )
            release_yml = (
                "name: release-tag\n"
                "on:\n"
                "  push:\n"
                "    tags: ['v*']\n"
                "jobs:\n"
                "  release-tag:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
                "        with:\n"
                "          repository: haigeerlab/autopilot-hub\n"
                f"          ref: {SHA_A}\n"
                "          path: .hub\n"
                "      - name: Non-hub action with hub_ref input\n"
                "        uses: some/helper@v2\n"
                "        with:\n"
                f"          hub_ref: {SHA_A}\n"
            )
            (repo / ".github" / "workflows" / "ci.yml").write_text(ci_yml, encoding="utf-8")
            (repo / ".github" / "workflows" / "release-tag.yml").write_text(release_yml, encoding="utf-8")

            doc_ok = lifecycle_doctor(repo, expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")
            self.assertTrue(doc_ok["ok"], doc_ok)
            self.assertEqual(
                next(c for c in doc_ok["checks"] if c["id"] == "forge:autopilot-rules")["status"],
                "ok",
            )

            up_dry_same = lifecycle_upgrade(repo, hub_sha=SHA_A, dry_run=True)
            self.assertFalse(up_dry_same["changed"], up_dry_same)
            self.assertNotIn("create:.github/workflows/autopilot-rules.yml", up_dry_same["actions"])

            up_dry_new = lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=True)
            self.assertTrue(up_dry_new["changed"])
            self.assertIn("sync-pin:.github/workflows/ci.yml", up_dry_new["actions"])
            self.assertIn("sync-pin:.github/workflows/release-tag.yml", up_dry_new["actions"])
            self.assertIn("sync-pin:.github/workflows/t4-guard.yml", up_dry_new["actions"])
            self.assertNotIn("create:.github/workflows/autopilot-rules.yml", up_dry_new["actions"])

            # Execute real upgrade (dry_run=False) -> updates pins, does NOT create duplicate autopilot-rules.yml
            up_exec = lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=False)
            self.assertTrue(up_exec["changed"])
            self.assertFalse((repo / ".github" / "workflows" / "autopilot-rules.yml").exists())
            self.assertNotIn("create:.github/workflows/autopilot-rules.yml", up_exec["actions"])
            self.assertTrue(lifecycle_doctor(repo, expected_hub_sha=SHA_B, codex_config_path=Path(tmp) / "none")["ok"])

            # Verify sync-pin precision (only Hub caller + Hub checkout updated; decoys/unrelated hub_ref/long ref untouched)
            sync_res = lifecycle_sync_pin(repo, hub_sha=SHA_A)
            self.assertEqual(
                sorted(sync_res["updated"]),
                [
                    ".github/workflows/ci.yml",
                    ".github/workflows/release-tag.yml",
                    ".github/workflows/t4-guard.yml",
                ],
            )
            ci_after = (repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
            self.assertIn(f"ref: '{SHA_A}' # keep comment", ci_after)
            self.assertIn(f"rules.yml@{SHA_A}", ci_after)
            self.assertIn(f"hub_ref: {SHA_A}\n      mode: report", ci_after)
            self.assertIn(f"          hub_ref: {SHA_A}", ci_after)
            self.assertIn(f"ref: {extra_ref}", ci_after)
            self.assertNotIn(SHA_B, ci_after)
            # Re-upgrade back to SHA_B so SHA_A in unrelated step stays untouched as proof against SHA_A leakage
            lifecycle_sync_pin(repo, hub_sha=SHA_B)
            ci_b = (repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
            self.assertIn(f"ref: '{SHA_B}' # keep comment", ci_b)
            self.assertIn(f"rules.yml@{SHA_B}", ci_b)
            self.assertIn(f"      hub_ref: {SHA_B}\n      mode: report", ci_b)
            self.assertIn(f"          hub_ref: {SHA_A}\n", ci_b)
            self.assertIn(f"          ref: {extra_ref}\n", ci_b)
            self.assertIn(f"        run: |\n          repository: haigeerlab/autopilot-hub\n          ref: {SHA_A}\n", ci_b)
            rel_b = (repo / ".github" / "workflows" / "release-tag.yml").read_text(encoding="utf-8")
            self.assertIn(f"          repository: haigeerlab/autopilot-hub\n          ref: {SHA_B}", rel_b)
            self.assertIn(f"      - name: Non-hub action with hub_ref input\n        uses: some/helper@v2\n        with:\n          hub_ref: {SHA_A}", rel_b)

            # Standalone bundled plugin CLI must match source behavior on embedded ci.yml
            cli_path = ROOT / "plugins" / "autopilot" / "scripts" / "cli.py"
            p_doc = subprocess.run(
                [sys.executable, "-B", str(cli_path), "doctor", "--repo", str(repo), "--expected-hub-sha", SHA_B, "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_doc.returncode, 0, p_doc.stdout + p_doc.stderr)
            self.assertTrue(json.loads(p_doc.stdout)["repo_ok"])

            # Negative fail-closed checks on embedded rules in ci.yml (doctor AND upgrade consistency)
            def _assert_invalid_embedded(bad_ci_text: str, label: str) -> None:
                (repo / ".github" / "workflows" / "ci.yml").write_text(bad_ci_text, encoding="utf-8")
                doc_bad = lifecycle_doctor(repo, expected_hub_sha=SHA_B, codex_config_path=Path(tmp) / "none")
                self.assertFalse(doc_bad["ok"], label)
                self.assertEqual(
                    next(c for c in doc_bad["checks"] if c["id"] == "forge:autopilot-rules")["status"],
                    "fail",
                    label,
                )
                for dr in (True, False):
                    with self.assertRaises(LifecycleError, msg=f"{label} dry_run={dr}"):
                        lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=dr)

            # 1) Mismatched expected_hub_sha -> doctor fail
            (repo / ".github" / "workflows" / "ci.yml").write_text(ci_b, encoding="utf-8")
            doc_bad_sha = lifecycle_doctor(repo, expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")
            self.assertFalse(doc_bad_sha["ok"])
            self.assertEqual(
                next(c for c in doc_bad_sha["checks"] if c["id"] == "forge:autopilot-rules")["status"],
                "fail",
            )

            # 2) Disallowed `if` conditions (`false`, `${{ false }}`, branch restriction)
            for cond in ("false", "${{ false }}", "github.base_ref == 'release'"):
                _assert_invalid_embedded(
                    ci_b.replace("if: github.event_name == 'pull_request'", f"if: {cond}"),
                    f"bad-if:{cond}",
                )

            # 3) `needs:` dependency on rules job -> fail
            _assert_invalid_embedded(
                ci_b.replace("  rules:\n", "  rules:\n    needs: [lint]\n"),
                "rules-needs",
            )

            # 4) Missing / excess permissions at top-level or rules job -> fail
            _assert_invalid_embedded(
                ci_b.replace("permissions: {}\n", "permissions: write-all\n"),
                "top-permissions-write-all",
            )
            _assert_invalid_embedded(
                ci_b.replace("permissions: {}\n", ""),
                "top-permissions-missing",
            )
            _assert_invalid_embedded(
                ci_b.replace("      contents: read\n", "      contents: write\n"),
                "job-permissions-excess",
            )
            _assert_invalid_embedded(
                ci_b.replace("      pull-requests: read\n", ""),
                "job-permissions-missing-key",
            )

            # 5) pull_request with forbidden paths/branches-ignore filters -> fail
            for flt in ("paths:\n      - 'src/**'", "branches-ignore:\n      - '**'"):
                _assert_invalid_embedded(
                    ci_b.replace("    types: [opened,", f"    {flt}\n    types: [opened,"),
                    f"bad-filter:{flt}",
                )

            # 6) Prefix spoof (`rules.yml-fake`) does NOT count as valid embedded caller; cross-SHA upgrade plans creation
            (repo / ".github" / "workflows" / "ci.yml").write_text(
                ci_b.replace("/rules.yml@", "/rules.yml-fake@"),
                encoding="utf-8",
            )
            up_spoof = lifecycle_upgrade(repo, hub_sha=SHA_A, dry_run=True)
            self.assertIn("create:.github/workflows/autopilot-rules.yml", up_spoof["actions"])

            # 7) Matrix axis named `steps:` (non-job steps sequence) must NOT crash pin scanner
            matrix_ci = (
                "name: CI\n"
                "on:\n"
                "  pull_request:\n"
                "    types: [opened, synchronize, reopened, edited]\n"
                "permissions: {}\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: ubuntu-24.04\n"
                "    strategy:\n"
                "      matrix:\n"
                "        steps:\n"
                "          - lint\n"
                "          - test\n"
                "    steps:\n"
                "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
                f"        with: {{ path: \"ref: {SHA_A},\", repository: haigeerlab/autopilot-hub, \"ref\": \"{SHA_A}\" }}\n"
                "  rules:\n"
                "    if: github.event_name == 'pull_request'\n"
                "    permissions:\n"
                "      contents: read\n"
                "      checks: write\n"
                "      pull-requests: read\n"
                f"    uses: haigeerlab/autopilot-hub/.github/workflows/rules.yml@{SHA_A}\n"
                f"    with: {{ \"hub_ref\": \"{SHA_A}\", mode: report }}\n"
            )
            (repo / ".github" / "workflows" / "ci.yml").write_text(matrix_ci, encoding="utf-8")
            up_flow_dry = lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=True)
            self.assertIn("sync-pin:.github/workflows/ci.yml", up_flow_dry["actions"])
            up_flow_exec = lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=False)
            self.assertIn("sync-pin:.github/workflows/ci.yml", up_flow_exec["actions"])
            ci_flow_after = (repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
            self.assertIn(f'path: "ref: {SHA_A},"', ci_flow_after)
            self.assertIn(f'"ref": "{SHA_B}"', ci_flow_after)
            self.assertIn(f'"hub_ref": "{SHA_B}"', ci_flow_after)
            self.assertTrue(lifecycle_doctor(repo, expected_hub_sha=SHA_B, codex_config_path=Path(tmp) / "none")["ok"])

            # 8) Multiple rules jobs: second over-privileged rules job MUST NOT pass behind first compliant job
            two_rules_ci = ci_b + (
                "  rules_shadow:\n"
                "    permissions:\n"
                "      contents: write\n"
                "      checks: write\n"
                "      pull-requests: read\n"
                f"    uses: haigeerlab/autopilot-hub/.github/workflows/rules.yml@{SHA_B}\n"
                "    with:\n"
                f"      hub_ref: {SHA_B}\n"
            )
            _assert_invalid_embedded(two_rules_ci, "second-overprivileged-rules-job")

            # 9) Double-quoted GitHub Actions expression literal ("pull_request") is invalid and MUST block
            _assert_invalid_embedded(
                ci_b.replace("if: github.event_name == 'pull_request'", 'if: github.event_name == "pull_request"'),
                "double-quoted-event-name",
            )

            # 10) Legacy standalone autopilot-rules.yml without top-level `permissions: {}` remains accepted
            legacy_repo = Path(tmp) / "legacy_standalone_rules"
            legacy_repo.mkdir()
            lifecycle_init(legacy_repo, forge="github", template="service", hub_sha=SHA_A)
            standalone_rules = (
                "name: autopilot-rules\n"
                "on:\n"
                "  pull_request:\n"
                "    types: [opened, synchronize]\n"
                "jobs:\n"
                "  rules:\n"
                "    permissions:\n"
                "      contents: read\n"
                "      checks: write\n"
                "      pull-requests: read\n"
                f"    uses: haigeerlab/autopilot-hub/.github/workflows/rules.yml@{SHA_A}\n"
                "    with:\n"
                f"      hub_ref: {SHA_A}\n"
            )
            (legacy_repo / ".github" / "workflows" / "autopilot-rules.yml").write_text(standalone_rules, encoding="utf-8")
            self.assertTrue(lifecycle_doctor(legacy_repo, expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")["ok"])

            # 11) Entire job as single-line flow mapping (`rules: { ... }`) & step flow item (`- { ... }`)
            #     must be diagnosed and rewritten atomically by both dry-run and real upgrade
            lifecycle_sync_pin(repo, hub_sha=SHA_A)
            flow_job_ci = (
                "name: CI\n"
                "on:\n"
                "  pull_request:\n"
                "    types: [opened, synchronize, reopened, edited]\n"
                "permissions: {}\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: ubuntu-24.04\n"
                "    steps:\n"
                f"      - {{ name: checkout, uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1, with: {{ path: \"ref: {SHA_A},\", repository: haigeerlab/autopilot-hub, \"ref\": \"{SHA_A}\" }} }}\n"
                f"  rules: {{ if: \"github.event_name == 'pull_request'\", permissions: {{ contents: read, checks: write, pull-requests: read }}, uses: \"haigeerlab/autopilot-hub/.github/workflows/rules.yml@{SHA_A}\", with: {{ \"hub_ref\": '{SHA_A}', mode: report }} }}\n"
            )
            (repo / ".github" / "workflows" / "ci.yml").write_text(flow_job_ci, encoding="utf-8")
            self.assertTrue(lifecycle_doctor(repo, expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")["ok"])
            flow_job_dry = lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=True)
            self.assertIn("sync-pin:.github/workflows/ci.yml", flow_job_dry["actions"])
            flow_job_exec = lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=False)
            self.assertIn("sync-pin:.github/workflows/ci.yml", flow_job_exec["actions"])
            flow_ci_after = (repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
            self.assertIn(f'path: "ref: {SHA_A},"', flow_ci_after)
            self.assertIn(f'"ref": "{SHA_B}"', flow_ci_after)
            self.assertIn(f'rules.yml@{SHA_B}"', flow_ci_after)
            self.assertIn(f'"hub_ref": \'{SHA_B}\'', flow_ci_after)
            self.assertTrue(lifecycle_doctor(repo, expected_hub_sha=SHA_B, codex_config_path=Path(tmp) / "none")["ok"])

            # 12) Inline flow sequence `steps: [{ ... }]` rewrites Hub checkout ref while leaving unrelated step untouched
            flow_steps_ci = (
                "name: CI\n"
                "on:\n"
                "  pull_request:\n"
                "    types: [opened, synchronize, reopened, edited]\n"
                "permissions: {}\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: ubuntu-24.04\n"
                f"    steps: [{{ name: checkout, uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1, with: {{ repository: haigeerlab/autopilot-hub, ref: {SHA_A} }} }}, {{ name: other, uses: some/action@v1, with: {{ ref: {SHA_A}, hub_ref: {SHA_A} }} }}]\n"
                "  rules:\n"
                "    if: github.event_name == 'pull_request'\n"
                "    permissions:\n"
                "      contents: read\n"
                "      checks: write\n"
                "      pull-requests: read\n"
                f"    uses: haigeerlab/autopilot-hub/.github/workflows/rules.yml@{SHA_A}\n"
                "    with:\n"
                f"      hub_ref: {SHA_A}\n"
            )
            lifecycle_sync_pin(repo, hub_sha=SHA_A)
            (repo / ".github" / "workflows" / "ci.yml").write_text(flow_steps_ci, encoding="utf-8")
            fs_dry = lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=True)
            self.assertIn("sync-pin:.github/workflows/ci.yml", fs_dry["actions"])
            fs_exec = lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=False)
            self.assertIn("sync-pin:.github/workflows/ci.yml", fs_exec["actions"])
            fs_after = (repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
            self.assertIn(f"repository: haigeerlab/autopilot-hub, ref: {SHA_B}", fs_after)
            self.assertIn(f"some/action@v1, with: {{ ref: {SHA_A}, hub_ref: {SHA_A} }}", fs_after)
            self.assertTrue(lifecycle_doctor(repo, expected_hub_sha=SHA_B, codex_config_path=Path(tmp) / "none")["ok"])

            # 13) If post-rewrite embedded validation fails, real upgrade MUST abort before writing OTHER workflows
            t4_before = (repo / ".github" / "workflows" / "t4-guard.yml").read_text(encoding="utf-8")
            with mock.patch("adapters.forge.github.GitHubForgeAdapter.validate_embedded_rules_text", return_value=(False, "simulated-post-check-fail")):
                for dr in (True, False):
                    with self.assertRaises(LifecycleError, msg=f"atomic-abort dry_run={dr}"):
                        lifecycle_upgrade(repo, hub_sha=SHA_A, dry_run=dr)
            self.assertEqual((repo / ".github" / "workflows" / "t4-guard.yml").read_text(encoding="utf-8"), t4_before)
            self.assertEqual((repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), fs_after)

            # 14) Unparseable workflow mentioning autopilot-hub MUST abort dry-run, upgrade, and sync-pin atomically
            #     without touching earlier workflows (like t4-guard.yml), whereas unrelated unparseable workflows do not block
            bad_hub_wf = repo / ".github" / "workflows" / "z-custom-hub.yml"
            bad_hub_text = (
                "name: custom-hub\n"
                "on: [push]\n"
                "jobs:\n"
                "  custom:\n"
                "    runs-on: [\n"
                "      ubuntu-latest\n"
                "    ]\n"
                "    steps:\n"
                "      - uses: actions/checkout@v4\n"
                "        with:\n"
                "          repository: haigeerlab/autopilot-hub\n"
                f"          ref: {SHA_A}\n"
            )
            bad_hub_wf.write_text(bad_hub_text, encoding="utf-8")
            for dr in (True, False):
                with self.assertRaises(LifecycleError, msg=f"unparseable-hub-wf dry_run={dr}"):
                    lifecycle_upgrade(repo, hub_sha=SHA_A, dry_run=dr)
            with self.assertRaises(LifecycleError):
                lifecycle_sync_pin(repo, hub_sha=SHA_A)
            self.assertEqual((repo / ".github" / "workflows" / "t4-guard.yml").read_text(encoding="utf-8"), t4_before)
            self.assertEqual(bad_hub_wf.read_text(encoding="utf-8"), bad_hub_text)
            bad_hub_wf.unlink()

            unrelated_wf = repo / ".github" / "workflows" / "z-unrelated.yml"
            unrelated_wf.write_text(
                "name: unrelated\non: [push]\njobs:\n  u:\n    runs-on: [\n      ubuntu-latest\n    ]\n",
                encoding="utf-8",
            )
            self.assertTrue(lifecycle_upgrade(repo, hub_sha=SHA_A, dry_run=True)["ok"])
            self.assertTrue(lifecycle_upgrade(repo, hub_sha=SHA_A, dry_run=False)["ok"])
            self.assertEqual(lifecycle_sync_pin(repo, hub_sha=SHA_B)["ok"], True)
            unrelated_wf.unlink()

            # 15) Failure on second target during batch write MUST atomically roll back earlier replaced workflows
            lifecycle_sync_pin(repo, hub_sha=SHA_A)
            ci_snap = (repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
            t4_snap = (repo / ".github" / "workflows" / "t4-guard.yml").read_text(encoding="utf-8")
            rel_snap = (repo / ".github" / "workflows" / "release-tag.yml").read_text(encoding="utf-8")
            real_replace = os.replace
            for op_name, fn in (
                ("sync-pin", lambda: lifecycle_sync_pin(repo, hub_sha=SHA_B)),
                ("upgrade", lambda: lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=False)),
            ):
                calls = {"n": 0}

                def _fail_second_replace(src, dst, _calls=calls):
                    _calls["n"] += 1
                    if _calls["n"] == 2:
                        raise OSError("simulated disk full on 2nd workflow")
                    return real_replace(src, dst)

                with mock.patch("adapters.forge.github.os.replace", side_effect=_fail_second_replace):
                    with self.assertRaises(LifecycleError, msg=op_name):
                        fn()
                self.assertEqual((repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), ci_snap, op_name)
                self.assertEqual((repo / ".github" / "workflows" / "t4-guard.yml").read_text(encoding="utf-8"), t4_snap, op_name)
                self.assertEqual((repo / ".github" / "workflows" / "release-tag.yml").read_text(encoding="utf-8"), rel_snap, op_name)
                self.assertEqual(list((repo / ".github" / "workflows").glob("*.tmp")), [], op_name)

            # 15b) KeyboardInterrupt raised AFTER 2nd real `os.replace` completes MUST still roll back BOTH 1st and 2nd targets
            calls_ki = {"n": 0}

            def _interrupt_after_second_replace(src, dst):
                calls_ki["n"] += 1
                res = real_replace(src, dst)
                if calls_ki["n"] == 2:
                    raise KeyboardInterrupt("simulated SIGINT right after 2nd replace")
                return res

            with mock.patch("adapters.forge.github.os.replace", side_effect=_interrupt_after_second_replace):
                with self.assertRaises(KeyboardInterrupt):
                    lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=False)
            self.assertEqual((repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), ci_snap)
            self.assertEqual((repo / ".github" / "workflows" / "t4-guard.yml").read_text(encoding="utf-8"), t4_snap)
            self.assertEqual((repo / ".github" / "workflows" / "release-tag.yml").read_text(encoding="utf-8"), rel_snap)
            self.assertEqual(list((repo / ".github" / "workflows").glob("*.tmp")), [])

            # 15c) Valid rules job alongside second rules job with illegal double-quoted `if` MUST fail doctor and upgrade
            bad_coexist_ci = ci_snap + (
                "  rules_shadow_bad_if:\n"
                '    if: github.event_name == "pull_request"\n'
                "    permissions:\n"
                "      contents: read\n"
                "      checks: write\n"
                "      pull-requests: read\n"
                f"    uses: haigeerlab/autopilot-hub/.github/workflows/rules.yml@{SHA_A}\n"
                "    with:\n"
                f"      hub_ref: {SHA_A}\n"
            )
            (repo / ".github" / "workflows" / "ci.yml").write_text(bad_coexist_ci, encoding="utf-8")
            self.assertFalse(lifecycle_doctor(repo, expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")["ok"])
            for dr in (True, False):
                with self.assertRaises(LifecycleError):
                    lifecycle_upgrade(repo, hub_sha=SHA_A, dry_run=dr)
            (repo / ".github" / "workflows" / "ci.yml").write_text(ci_snap, encoding="utf-8")

            # 15d) OSError raised during upgrade planning MUST convert to LifecycleError (both dry_run and execute)
            with mock.patch("adapters.forge.github.GitHubForgeAdapter.plan_pin_sync_with_originals", side_effect=OSError("simulated missing file")):
                for dr in (True, False):
                    with self.assertRaises(LifecycleError):
                        lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=dr)

            # 15e) Coexisting valid rules job + rules job with `needs:` MUST fail doctor & upgrade
            bad_needs_ci = ci_snap + (
                "  rules_shadow_needs:\n"
                "    needs: [missing_job]\n"
                "    permissions:\n"
                "      contents: read\n"
                "      checks: write\n"
                "      pull-requests: read\n"
                f"    uses: haigeerlab/autopilot-hub/.github/workflows/rules.yml@{SHA_A}\n"
                "    with:\n"
                f"      hub_ref: {SHA_A}\n"
            )
            (repo / ".github" / "workflows" / "ci.yml").write_text(bad_needs_ci, encoding="utf-8")
            self.assertFalse(lifecycle_doctor(repo, expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")["ok"])
            for dr in (True, False):
                with self.assertRaises(LifecycleError):
                    lifecycle_upgrade(repo, hub_sha=SHA_A, dry_run=dr)

            # 15f) Invalid UTF-8 bytes in embedded ci.yml MUST produce fail item in doctor & LifecycleError in upgrade
            (repo / ".github" / "workflows" / "ci.yml").write_bytes(b"\xff\xfeinvalid-utf8")
            doc_utf8 = lifecycle_doctor(repo, expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")
            self.assertFalse(doc_utf8["ok"])
            self.assertEqual(next(c for c in doc_utf8["checks"] if c["id"] == "forge:autopilot-rules")["status"], "fail")
            for dr in (True, False):
                with self.assertRaises(LifecycleError):
                    lifecycle_upgrade(repo, hub_sha=SHA_A, dry_run=dr)
            (repo / ".github" / "workflows" / "ci.yml").write_text(ci_snap, encoding="utf-8")

            # 15g) External edit between plan/staging and atomic commit MUST abort without overwriting user edit
            from adapters.forge.github import apply_atomic_writes
            concurrent_marker = ci_snap + "# concurrent user edit\n"

            def _tamper_before_write(batch, **kwargs):
                (repo / ".github" / "workflows" / "ci.yml").write_text(concurrent_marker, encoding="utf-8")
                return apply_atomic_writes(batch, **kwargs)

            with mock.patch("core.lifecycle.apply_atomic_writes", side_effect=_tamper_before_write):
                with self.assertRaises(LifecycleError):
                    lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=False)
            self.assertEqual((repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), concurrent_marker)
            self.assertEqual((repo / ".github" / "workflows" / "t4-guard.yml").read_text(encoding="utf-8"), t4_snap)
            (repo / ".github" / "workflows" / "ci.yml").write_text(ci_snap, encoding="utf-8")

            # Also verify post-staging / pre-2nd-replace CAS tamper rolls back 1st file and preserves 2nd user edit
            rel_marker = rel_snap + "# late external edit\n"
            late_state = {"calls": 0}

            def _tamper_between_first_and_second_replace(src, dst):
                late_state["calls"] += 1
                res = real_replace(src, dst)
                if late_state["calls"] == 1:
                    (repo / ".github" / "workflows" / "release-tag.yml").write_text(rel_marker, encoding="utf-8")
                return res

            with mock.patch("adapters.forge.github.os.replace", side_effect=_tamper_between_first_and_second_replace):
                with self.assertRaises(LifecycleError):
                    lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=False)
            self.assertEqual((repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), ci_snap)
            self.assertEqual((repo / ".github" / "workflows" / "release-tag.yml").read_text(encoding="utf-8"), rel_marker)
            (repo / ".github" / "workflows" / "release-tag.yml").write_text(rel_snap, encoding="utf-8")

            # 16) Uncommitted temp cleanup failure must NOT block rollback, and rollback failure MUST be reported honestly
            calls_rb = {"n": 0}

            def _fail_second_and_rollback(src, dst):
                calls_rb["n"] += 1
                if calls_rb["n"] in (2, 3):  # 2nd target replace + rollback replace both fail
                    raise OSError("simulated double failure")
                return real_replace(src, dst)

            with mock.patch("adapters.forge.github.os.replace", side_effect=_fail_second_and_rollback):
                with self.assertRaises(LifecycleError) as cm_rb_fail:
                    lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=False)
            self.assertIn("回滚失败", str(cm_rb_fail.exception))
            self.assertNotIn("已回滚全部已写入文件", str(cm_rb_fail.exception))
            (repo / ".github" / "workflows" / "ci.yml").write_text(ci_snap, encoding="utf-8")
            (repo / ".github" / "workflows" / "t4-guard.yml").write_text(t4_snap, encoding="utf-8")
            (repo / ".github" / "workflows" / "release-tag.yml").write_text(rel_snap, encoding="utf-8")

            def _fail_temp_unlink(self_path, *args, **kwargs):
                raise OSError("simulated unlink permission denied")

            def _fail_second_only(src, dst, _c={"n": 0}):
                _c["n"] += 1
                if _c["n"] == 2:
                    raise OSError("simulated write fail")
                return real_replace(src, dst)

            with mock.patch("adapters.forge.github.os.replace", side_effect=_fail_second_only):
                with mock.patch("adapters.forge.github.Path.unlink", new=_fail_temp_unlink):
                    with self.assertRaises(LifecycleError) as cm_unlink:
                        lifecycle_sync_pin(repo, hub_sha=SHA_B)
            self.assertIn("已回滚全部已写入文件", str(cm_unlink.exception))
            self.assertEqual((repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), ci_snap)
            for stray in (repo / ".github" / "workflows").glob("*.tmp"):
                stray.unlink()

            # 17) Symlinked workflow (live or broken) MUST be rejected before any write
            ext_target = Path(tmp) / "outside_target.yml"
            ext_target.write_text(t4_snap, encoding="utf-8")
            t4_path = repo / ".github" / "workflows" / "t4-guard.yml"
            t4_path.unlink()
            t4_path.symlink_to(ext_target)
            with self.assertRaises(LifecycleError):
                lifecycle_sync_pin(repo, hub_sha=SHA_B)
            for dr in (True, False):
                with self.assertRaises(LifecycleError):
                    lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=dr)
            self.assertTrue(t4_path.is_symlink())
            self.assertEqual(ext_target.read_text(encoding="utf-8"), t4_snap)
            self.assertEqual((repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), ci_snap)

            # 18) Symlinked `.github/workflows` parent dir MUST also be rejected before any write
            t4_path.unlink()
            t4_path.write_text(t4_snap, encoding="utf-8")
            ext_wf_dir = Path(tmp) / "outside_workflows_dir"
            ext_wf_dir.mkdir()
            (ext_wf_dir / "t4-guard.yml").write_text(t4_snap, encoding="utf-8")
            shutil.rmtree(repo / ".github" / "workflows")
            (repo / ".github" / "workflows").symlink_to(ext_wf_dir)
            with self.assertRaises(LifecycleError):
                lifecycle_sync_pin(repo, hub_sha=SHA_B)
            for dr in (True, False):
                with self.assertRaises(LifecycleError):
                    lifecycle_upgrade(repo, hub_sha=SHA_B, dry_run=dr)
            self.assertEqual((ext_wf_dir / "t4-guard.yml").read_text(encoding="utf-8"), t4_snap)

    def test_cli_mutating_commands_require_confirm_or_execute_and_help_text(self):
        cli_path = ROOT / "plugins" / "autopilot" / "scripts" / "cli.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            state_dir = Path(tmp) / "state"
            metrics_path = state_dir / "metrics.jsonl"
            env = dict(os.environ, AUTOPILOT_STATE_DIR=str(state_dir))

            # 1) init without --confirm -> exit 2, no repo files written, no metrics
            p_init = subprocess.run(
                [sys.executable, "-B", str(cli_path), "init", "--repo", str(root), "--template", "service", "--hub-sha", SHA_A, "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_init.returncode, 2)
            self.assertIn("--confirm", p_init.stderr)
            self.assertFalse((root / ".github" / "autopilot.yml").exists())
            self.assertFalse(metrics_path.exists())

            # Seed repo via confirmed init, then verify sync-pin & teardown reject without flag
            p_init_ok = subprocess.run(
                [sys.executable, "-B", str(cli_path), "init", "--repo", str(root), "--template", "service", "--hub-sha", SHA_A, "--confirm", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_init_ok.returncode, 0, p_init_ok.stderr)
            metrics_before = metrics_path.read_text(encoding="utf-8")
            t4_wf = root / ".github" / "workflows" / "t4-guard.yml"
            t4_before = t4_wf.read_text(encoding="utf-8")

            # 2) sync-pin without --execute -> exit 2, workflow untouched, no extra metric
            p_pin = subprocess.run(
                [sys.executable, "-B", str(cli_path), "sync-pin", "--repo", str(root), "--hub-sha", SHA_B, "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_pin.returncode, 2)
            self.assertIn("--execute", p_pin.stderr)
            self.assertEqual(t4_wf.read_text(encoding="utf-8"), t4_before)
            self.assertEqual(metrics_path.read_text(encoding="utf-8"), metrics_before)

            # 3) teardown without --confirm -> exit 2, governance/workflow preserved, no extra metric
            p_td = subprocess.run(
                [sys.executable, "-B", str(cli_path), "teardown", "--repo", str(root), "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_td.returncode, 2)
            self.assertIn("--confirm", p_td.stderr)
            self.assertTrue((root / ".github" / "autopilot.yml").is_file())
            self.assertTrue(t4_wf.is_file())
            self.assertEqual(metrics_path.read_text(encoding="utf-8"), metrics_before)

            # 4) solo-release --help clarifies --codex-marketplace is a marketplace name, not a directory path
            p_help = subprocess.run(
                [sys.executable, "-B", str(cli_path), "solo-release", "--help"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_help.returncode, 0, p_help.stderr)
            self.assertIn("Codex marketplace 名称（不含路径分隔符）", p_help.stdout)

    def test_forge_local_adapter_init_doctor_sync_pin_and_cli(self):
        lc = get_forge_adapter("local")
        self.assertEqual(lc.governance_relpath, ".github/autopilot.yml")
        self.assertEqual(lc.allowed_merge_modes, ("human",))
        self.assertTrue(lc.manual_only)
        self.assertEqual(lc.render_caller_workflows(SHA_A), {})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_res = lifecycle_init(root, forge="local", template="frontend", hub_sha=SHA_A)
            self.assertTrue(init_res["ok"])
            gov_file = root / ".github" / "autopilot.yml"
            self.assertTrue(gov_file.is_file())
            gov_text = gov_file.read_text(encoding="utf-8")
            self.assertIn("forge: local", gov_text)
            self.assertIn("merge: human", gov_text)
            self.assertIn("release: human", gov_text)
            self.assertFalse((root / ".github" / "workflows").exists())

            doc = lifecycle_doctor(root, expected_hub_sha=SHA_A, codex_config_path=Path(tmp) / "none")
            self.assertTrue(doc["ok"])
            self.assertTrue(doc["repo_ok"])
            self.assertEqual(doc["forge"], "local")
            checks_by_id = {c["id"]: c for c in doc["checks"]}
            self.assertEqual(checks_by_id["forge:local-manual-only"]["status"], "ok")
            self.assertEqual(checks_by_id["forge:t4-guard"]["status"], "N/A")
            self.assertEqual(checks_by_id["forge:autopilot-rules"]["status"], "N/A")

            pin_res = lifecycle_sync_pin(root, hub_sha=SHA_B)
            self.assertEqual(pin_res["updated"], [])

        # CLI init --forge local --confirm works through bundled runtime
        cli_path = ROOT / "plugins" / "autopilot" / "scripts" / "cli.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "local_repo"
            root.mkdir()
            env = dict(os.environ, AUTOPILOT_STATE_DIR=str(Path(tmp) / "state"))
            proc = subprocess.run(
                [sys.executable, "-B", str(cli_path), "init", "--repo", str(root), "--forge", "local", "--template", "frontend", "--confirm", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["forge"], "local")
            self.assertTrue((root / ".github" / "autopilot.yml").is_file())
            self.assertFalse((root / ".github" / "workflows").exists())


if __name__ == "__main__":
    unittest.main()
