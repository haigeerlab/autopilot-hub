"""Tests for module `autopilot-plugin-cli` (`adapters/`, `core/lifecycle.py`, `plugins/autopilot/`, `orchestrator/cli.py`)."""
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
sys.path.insert(0, str(ROOT))

from adapters.forge import get_forge_adapter  # noqa: E402
from adapters.project import get_project_adapter  # noqa: E402
from core.lifecycle import (  # noqa: E402
    LifecycleError,
    lifecycle_doctor,
    lifecycle_init,
    lifecycle_sync_pin,
    lifecycle_teardown,
    lifecycle_upgrade,
)
from orchestrator import cli as hub_cli  # noqa: E402
from rules import frontmatter, version_consistency  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40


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

            # Doctor catches pin drift
            bad_doc = lifecycle_doctor(root, expected_hub_sha=SHA_B)
            self.assertFalse(bad_doc["ok"])

            # sync-pin updates 40-char SHA deterministically
            lifecycle_sync_pin(root, hub_sha=SHA_B)
            self.assertIn(SHA_B, t4_wf.read_text(encoding="utf-8"))
            self.assertNotIn(SHA_A, t4_wf.read_text(encoding="utf-8"))
            self.assertTrue(lifecycle_doctor(root, expected_hub_sha=SHA_B)["ok"])

            # Invalid SHA rejected
            with self.assertRaises(LifecycleError):
                lifecycle_sync_pin(root, hub_sha="not-a-sha")

            # Upgrade dry-run vs apply
            up_dry = lifecycle_upgrade(root, hub_sha=SHA_A, dry_run=True)
            self.assertIn(SHA_B, t4_wf.read_text(encoding="utf-8"))
            self.assertTrue(up_dry["changed"])
            lifecycle_upgrade(root, hub_sha=SHA_A, dry_run=False)
            self.assertIn(SHA_A, t4_wf.read_text(encoding="utf-8"))

            # Teardown removes autopilot files while preserving .agent/config.json by default
            lifecycle_teardown(root)
            self.assertFalse((root / ".github" / "autopilot.yml").exists())
            self.assertFalse(t4_wf.exists())
            self.assertTrue(agent_cfg.is_file())
            self.assertEqual(agent_cfg.read_text(encoding="utf-8"), original_agent)

    def test_session_start_hook_activation_and_plugin_cli(self):
        hook_script = ROOT / "plugins" / "autopilot" / "hooks" / "session-protocol.py"
        plugin_cli = ROOT / "plugins" / "autopilot" / "scripts" / "cli.py"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. No governance YAML -> silent exit 0 even if .agent/config.json exists
            (root / ".agent").mkdir()
            (root / ".agent" / "config.json").write_text('{"takeover": {"preset": "autopilot"}}', encoding="utf-8")
            p_absent = subprocess.run(
                [sys.executable, "-B", str(hook_script), "--project-dir", str(root)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_absent.returncode, 0)
            self.assertEqual(p_absent.stdout.strip(), "")

            # 2. Init via plugin CLI script (without needing .agent/config.json)
            (root / ".agent" / "config.json").unlink()
            p_init = subprocess.run(
                [sys.executable, "-B", str(plugin_cli), "init", "--repo", str(root), "--template", "service", "--hub-sha", SHA_A, "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_init.returncode, 0, p_init.stderr)

            # Active governance YAML -> outputs SessionStart JSON context
            p_active = subprocess.run(
                [sys.executable, "-B", str(hook_script), "--project-dir", str(root)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_active.returncode, 0, p_active.stderr)
            payload = json.loads(p_active.stdout)
            ctx = payload["hookSpecificOutput"]["additionalContext"]
            self.assertIn("autopilot", ctx)
            self.assertIn("service", ctx)

            # 3. enabled: false -> silent exit 0
            yml_path = root / ".github" / "autopilot.yml"
            yml_path.write_text(yml_path.read_text(encoding="utf-8").replace("enabled: true", "enabled: false"), encoding="utf-8")
            p_off = subprocess.run(
                [sys.executable, "-B", str(hook_script), "--project-dir", str(root)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_off.returncode, 0)
            self.assertEqual(p_off.stdout.strip(), "")

    def test_orchestrator_cli_exposes_lifecycle_and_plugin_manifests_consistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = hub_cli.main(["init", "--checkout", tmp, "--template", "service", "--hub-sha", SHA_A, "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out.getvalue())["ok"])

        self.assertEqual(version_consistency.check(str(ROOT)), [])
        self.assertEqual(frontmatter.check(str(ROOT)), [])


if __name__ == "__main__":
    unittest.main()
