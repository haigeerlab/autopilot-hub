"""Tests for module `autopilot-config-v2` (`core/config.py` and `risk/tiers.py` integration)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ConfigError = None
effective_takeover = None
load_governance = None
resolve_spec_guard_takeover = None
resolve_status = None
risk_config_from_governance = None
r = None


def setUpModule():
    global ConfigError, effective_takeover, load_governance, resolve_spec_guard_takeover, resolve_status, risk_config_from_governance, r
    from core.config import (
        ConfigError as _CE,
        effective_takeover as _et,
        load_governance as _lg,
        resolve_spec_guard_takeover as _rst,
        resolve_status as _rs,
        risk_config_from_governance as _rcg,
    )
    from risk import tiers as _r
    ConfigError = _CE
    effective_takeover = _et
    load_governance = _lg
    resolve_spec_guard_takeover = _rst
    resolve_status = _rs
    risk_config_from_governance = _rcg
    r = _r


VALID_GITHUB_YML = """version: 1
enabled: true
migration_mode: false
profile: lite
forge: github
template: plugin
takeover:
  design: reviewer
  merge: auto
  release: auto-confirm
t4_policy:
  mode: anti-mistake
  allowed_approvers: []
checks:
  full: "bash scripts/validate.sh"
  quick: "bash scripts/validate.sh --quick"
risk:
  T4:
    - "scripts/validate.sh"
  T3:
    - "plugins/*/hooks/**"
release:
  mode: solo
  driver: plugin
  pluginDir: "plugins/demo"
  marketplace: ".claude-plugin/marketplace.json"
  manifests:
    - "plugins/demo/.claude-plugin/plugin.json"
  interfaceJson: "plugins/demo/interface.json"
"""


class AutopilotConfigV2Test(unittest.TestCase):
    def _write(self, root, rel, content):
        path = Path(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_valid_github_governance_and_risk_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML)
            gov = load_governance(tmp)
            self.assertIsNotNone(gov)
            self.assertEqual(gov["forge"], "github")
            self.assertTrue(gov["enabled"])
            risk_cfg = risk_config_from_governance(gov)
            self.assertEqual(risk_cfg["extends"], "plugin")
            self.assertIn("scripts/validate.sh", risk_cfg["T4"])

            # risk/tiers.py reads .github/autopilot.yml seamlessly
            loaded = r.read_repo_config_at(tmp)
            self.assertEqual(loaded, risk_cfg)
            T = r.load_templates()
            res = r.classify([{"filename": ".github/autopilot.yml", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@\n+x\n"}], T, loaded)
            self.assertEqual(res["tier"], "T4")

    def test_rejects_duplicate_keys_unknown_keys_and_invalid_enums(self):
        cases = [
            VALID_GITHUB_YML + "\nunknown_top_key: 1\n",
            VALID_GITHUB_YML.replace("profile: lite", "profile: invalid_p"),
            VALID_GITHUB_YML.replace("release: auto-confirm", "release: auto"),
            VALID_GITHUB_YML + "\nprofile: lite\n",  # duplicate key
            VALID_GITHUB_YML.replace(
                '  interfaceJson: "plugins/demo/interface.json"',
                '  interfaceJson: "plugins/demo/interface.json"\n  hooks:\n    tag: "echo bad"',
            ),
        ]
        for idx, content in enumerate(cases):
            with tempfile.TemporaryDirectory() as tmp:
                self._write(tmp, ".github/autopilot.yml", content)
                with self.assertRaises(ConfigError, msg=f"case {idx} should fail"):
                    load_governance(tmp)

    def test_rejects_both_github_and_gitlab_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML)
            self._write(tmp, ".gitlab/autopilot.yml", VALID_GITHUB_YML.replace("forge: github", "forge: gitlab").replace("merge: auto", "merge: human"))
            with self.assertRaises(ConfigError):
                load_governance(tmp)

    def test_gitlab_forces_manual_merge_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_gl = VALID_GITHUB_YML.replace("forge: github", "forge: gitlab")
            self._write(tmp, ".gitlab/autopilot.yml", bad_gl)
            with self.assertRaises(ConfigError):
                load_governance(tmp)

            good_gl = bad_gl.replace("merge: auto", "merge: human")
            self._write(tmp, ".gitlab/autopilot.yml", good_gl)
            gov = load_governance(tmp)
            self.assertEqual(gov["forge"], "gitlab")
            self.assertEqual(gov["takeover"]["merge"], "human")

    def test_enabled_false_short_circuits_takeover(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".agent/config.json", json.dumps({
                "version": 1, "workflow": "lite", "takeover": "autopilot"
            }))
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML.replace("enabled: true", "enabled: false"))
            eff = effective_takeover(tmp)
            self.assertFalse(eff["enabled"])
            self.assertEqual(eff["design"], "human")
            self.assertEqual(eff["merge"], "human")
            self.assertEqual(eff["release"], "human")

    def test_strict_min_merge_with_scalar_object_and_module_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".agent/config.json", json.dumps({
                "version": 1,
                "workflow": "lite",
                "takeover": "autopilot",
                "moduleTakeover": {
                    "m1": {"design": "human", "merge": "auto", "release": "auto"},
                    "m2": "design",
                },
            }))
            # Governance caps merge=human, release=prepare
            gov_yml = VALID_GITHUB_YML.replace("merge: auto", "merge: human").replace("release: auto-confirm", "release: prepare")
            self._write(tmp, ".github/autopilot.yml", gov_yml)

            proj = effective_takeover(tmp)
            self.assertTrue(proj["enabled"])
            self.assertEqual((proj["design"], proj["merge"], proj["release"]), ("reviewer", "human", "prepare"))

            m1 = effective_takeover(tmp, module="m1")
            # m1 local design=human < gov reviewer -> human; local release=auto > gov prepare -> prepare
            self.assertEqual((m1["design"], m1["merge"], m1["release"]), ("human", "human", "prepare"))

            m2 = effective_takeover(tmp, module="m2")
            self.assertEqual((m2["design"], m2["merge"], m2["release"]), ("reviewer", "human", "human"))

            # Unknown/invalid local config degrades safely to human
            self._write(tmp, ".agent/config.json", "{bad json")
            sg_bad, src = resolve_spec_guard_takeover(tmp)
            self.assertEqual(sg_bad, {"design": "human", "merge": "human", "release": "human"})
            self.assertIn("invalid", src)

    def test_migration_mode_coexistence_and_equivalence(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".github/autopr/risk-tiers.yml", "extends: plugin\nT4:\n  - 'scripts/validate.sh'\nT3:\n  - 'plugins/*/hooks/**'\n")
            self._write(tmp, ".github/autopr/interface.yml", "version: 1\nentries:\n  check:\n    run: 'bash scripts/validate.sh'\n  release_prepare:\n    run: 'x'\n  release_publish:\n    run: 'x'\n  install_local:\n    run: 'x'\n  verify_install:\n    run: 'x'\n  release_record:\n    run: 'x'\n")
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML)
            # migration_mode: false -> reject coexistence
            with self.assertRaises(ConfigError):
                load_governance(tmp)

            # migration_mode: true + equivalent -> pass
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML.replace("migration_mode: false", "migration_mode: true"))
            gov = load_governance(tmp)
            self.assertTrue(gov["migration_mode"])

            # migration_mode: true + mismatched risk -> fail loudly
            self._write(tmp, ".github/autopr/risk-tiers.yml", "extends: plugin\nT4:\n  - 'other.py'\n")
            with self.assertRaises(ConfigError):
                load_governance(tmp)

            # migration_mode: true + missing checks.full when legacy check.run exists -> fail loudly
            self._write(tmp, ".github/autopr/risk-tiers.yml", "extends: plugin\nT4:\n  - 'scripts/validate.sh'\nT3:\n  - 'plugins/*/hooks/**'\n")
            no_full_yml = VALID_GITHUB_YML.replace("migration_mode: false", "migration_mode: true").replace('  full: "bash scripts/validate.sh"\n', "")
            self._write(tmp, ".github/autopilot.yml", no_full_yml)
            with self.assertRaises(ConfigError):
                load_governance(tmp)

    def test_preset_order_independent_strict_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML)
            # Case 1: design before preset
            self._write(tmp, ".agent/config.json", '{"takeover": {"design": "human", "preset": "autopilot"}}')
            t1 = effective_takeover(tmp)
            self.assertEqual((t1["design"], t1["merge"], t1["release"]), ("human", "auto", "auto-confirm"))
            # Case 2: preset before design -> identical result
            self._write(tmp, ".agent/config.json", '{"takeover": {"preset": "autopilot", "design": "human"}}')
            t2 = effective_takeover(tmp)
            self.assertEqual(t1, t2)

    def test_legacy_repo_samples_equivalence_across_four_active_repos(self):
        tpl = r.load_templates()
        # 1. Legacy omitting `extends` cannot migrate silently to `plugin`, BUT migrates 100% faithfully via `template: generic`
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".github/autopr/risk-tiers.json", '{"version": 1, "T4": ["orchestrator/token.py", "risk/templates.json"]}')
            self._write(
                tmp,
                ".github/autopilot.yml",
                "version: 1\nenabled: true\nmigration_mode: true\nprofile: lite\nforge: github\ntemplate: plugin\n"
                "takeover:\n  design: reviewer\n  merge: auto\n  release: human\n"
                "risk:\n  T4:\n    - 'orchestrator/token.py'\n    - 'risk/templates.json'\n",
            )
            with self.assertRaises(ConfigError):
                load_governance(tmp)

            self._write(
                tmp,
                ".github/autopilot.yml",
                "version: 1\nenabled: true\nmigration_mode: true\nprofile: lite\nforge: github\ntemplate: generic\n"
                "takeover:\n  design: reviewer\n  merge: auto\n  release: human\n"
                "risk:\n  T4:\n    - 'orchestrator/token.py'\n    - 'risk/templates.json'\n",
            )
            gov_gen = load_governance(tmp)
            self.assertEqual(gov_gen["template"], "generic")
            old_raw = r.read_repo_config(os.path.join(tmp, ".github/autopr/risk-tiers.json"))
            new_raw = risk_config_from_governance(gov_gen)
            self.assertEqual(r.risk_paths(tpl, old_raw), r.risk_paths(tpl, new_raw))

        # 2. Structural fidelity samples matching all active haigeerlab repos
        samples = {
            "kb-plugin": {
                "extends": "plugin",
                "T4": ["scripts/check-manifests.py", "scripts/check_local_paths.py", "scripts/validate.sh", "plugins/kb/scripts/kblib/redaction.py"],
                "T3": ["plugins/kb/hooks/**", "plugins/kb/scripts/vendor/**"],
                "check": "bash scripts/validate.sh",
                "plugin": "kb",
            },
            "delegate-plugin": {
                "extends": "plugin",
                "T4": [],
                "T3": [],
                "check": "PYTHONDONTWRITEBYTECODE=1 /bin/bash scripts/validate.sh",
                "plugin": "delegate",
            },
            "spec-guard-plugin": {
                "extends": "plugin",
                "T4": ["scripts/validate.sh", "scripts/check-*.py", "scripts/release*.py", "scripts/autopilot_release.py"],
                "T3": ["plugins/spec-guard/hooks/**"],
                "check": "/bin/bash scripts/validate.sh",
                "plugin": "spec-guard",
            },
            "autopilot-hub": {
                "extends": "service",
                "T4": ["orchestrator/token.py", "risk/templates.json"],
                "T3": [],
                "check": "bash scripts/validate.sh",
                "plugin": None,
            },
        }
        for name, cfg_data in samples.items():
            with tempfile.TemporaryDirectory() as tmp:
                old_lines = [f"extends: {cfg_data['extends']}"]
                if cfg_data["T4"]:
                    old_lines.append("T4:")
                    old_lines.extend(f"  - '{p}'" for p in cfg_data["T4"])
                if cfg_data["T3"]:
                    old_lines.append("T3:")
                    old_lines.extend(f"  - '{p}'" for p in cfg_data["T3"])
                self._write(tmp, ".github/autopr/risk-tiers.yml", "\n".join(old_lines) + "\n")
                self._write(
                    tmp,
                    ".github/autopr/interface.yml",
                    f"version: 1\nentries:\n  impact:\n    run: 'echo impact'\n  check:\n    run: '{cfg_data['check']}'\n"
                    "  release_prepare:\n    run: 'python3 -B scripts/autopilot_release.py prepare'\n"
                    "  release_publish:\n    run: 'python3 -B scripts/autopilot_release.py tag'\n"
                    "  install_local:\n    run: 'python3 -B scripts/autopilot_release.py install'\n"
                    "  verify_install:\n    run: 'python3 -B scripts/autopilot_release.py verify'\n"
                    "  release_record:\n    run: 'python3 -B scripts/autopilot_release.py record'\n",
                )
                rel_blk = (
                    "release:\n  mode: solo\n  driver: plugin\n"
                    f"  pluginDir: plugins/{cfg_data['plugin']}\n"
                    f"  pluginName: {cfg_data['plugin']}\n"
                    f"  manifests:\n    - plugins/{cfg_data['plugin']}/.claude-plugin/plugin.json\n"
                    if cfg_data["plugin"]
                    else "release:\n  mode: none\n  driver: custom\n"
                )
                risk_blk = ""
                if cfg_data["T4"] or cfg_data["T3"]:
                    risk_blk = "risk:\n"
                    if cfg_data["T4"]:
                        risk_blk += "  T4:\n" + "".join(f"    - '{p}'\n" for p in cfg_data["T4"])
                    if cfg_data["T3"]:
                        risk_blk += "  T3:\n" + "".join(f"    - '{p}'\n" for p in cfg_data["T3"])
                self._write(
                    tmp,
                    ".github/autopilot.yml",
                    f"version: 1\nenabled: true\nmigration_mode: true\nprofile: lite\nforge: github\ntemplate: {cfg_data['extends']}\n"
                    "takeover:\n  design: reviewer\n  merge: auto\n  release: auto-confirm\n"
                    f"checks:\n  full: '{cfg_data['check']}'\n"
                    + risk_blk
                    + rel_blk,
                )
                gov = load_governance(tmp)
                self.assertTrue(gov["migration_mode"], name)
                old_cfg = r.read_repo_config_yml(os.path.join(tmp, ".github/autopr/risk-tiers.yml"))
                new_cfg = risk_config_from_governance(gov)
                self.assertEqual(r.risk_paths(tpl, old_cfg), r.risk_paths(tpl, new_cfg), name)

    def test_single_file_governance_without_agent_config_takes_full_effect(self):
        # 1. Pure GitHub single-file cold start (no .agent/config.json) -> full governance effect
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML)
            eff = effective_takeover(tmp)
            self.assertTrue(eff["enabled"])
            self.assertEqual(eff["source"], "governance")
            self.assertEqual(eff["forge"], "github")
            self.assertEqual((eff["design"], eff["merge"], eff["release"]), ("reviewer", "auto", "auto-confirm"))
            st = resolve_status(tmp)
            self.assertTrue(st["ok"])
            self.assertTrue(st["enabled"])
            self.assertEqual(st["takeover"], eff)

        # 2. Pure GitLab single-file cold start -> merge locked to human
        with tempfile.TemporaryDirectory() as tmp:
            gl_yml = VALID_GITHUB_YML.replace("forge: github", "forge: gitlab").replace("merge: auto", "merge: human")
            self._write(tmp, ".gitlab/autopilot.yml", gl_yml)
            eff_gl = effective_takeover(tmp)
            self.assertEqual(eff_gl["source"], "governance")
            self.assertEqual(eff_gl["forge"], "gitlab")
            self.assertEqual((eff_gl["design"], eff_gl["merge"], eff_gl["release"]), ("reviewer", "human", "auto-confirm"))

        # 3. Corrupt .agent/config.json -> fail-closed all human
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML)
            self._write(tmp, ".agent/config.json", "{bad json")
            eff_bad = effective_takeover(tmp)
            self.assertIn("invalid", eff_bad["source"])
            self.assertEqual((eff_bad["design"], eff_bad["merge"], eff_bad["release"]), ("human", "human", "human"))

        # 4. Empty {} .agent/config.json without takeover key -> preserve strict-min human defaults
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML)
            self._write(tmp, ".agent/config.json", "{}")
            eff_empty = effective_takeover(tmp)
            self.assertEqual(eff_empty["source"], "min(default, governance)")
            self.assertEqual((eff_empty["design"], eff_empty["merge"], eff_empty["release"]), ("human", "human", "human"))

    def test_status_explains_only_changed_takeover_dimensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            gov = VALID_GITHUB_YML.replace("release: auto-confirm", "release: human")
            self._write(tmp, ".github/autopilot.yml", gov)
            prefix = "autopilot status: active (github/lite/plugin), effective="
            unchanged = prefix + "reviewer/auto/human"
            self.assertEqual(resolve_status(tmp)["summary"], unchanged)
            self._write(tmp, ".agent/config.json", '{"takeover": "merge"}')
            self.assertEqual(resolve_status(tmp)["summary"], unchanged)

            self._write(tmp, ".agent/config.json", '{"workflow": "lite"}')
            status = resolve_status(tmp)
            self.assertEqual(status["takeover"], effective_takeover(tmp))
            self.assertEqual(status["takeover"]["source"], "min(default, governance)")
            first, _, detail = status["summary"].partition("\n")
            self.assertEqual(first, prefix + "human/human/human")
            self.assertIn("design reviewer→human", detail)
            self.assertIn("merge auto→human", detail)
            self.assertNotIn("release", detail)
            self.assertIn(".agent/config.json 未设置 takeover", detail)
            self.assertIn("默认 human", detail)

    def test_status_distinguishes_local_takeover_sources(self):
        cases = [
            ('{"takeover": "merge"}', None, "本地 takeover", "release auto-confirm→human"),
            ('{"moduleTakeover": {"m": "design"}}', None, "未指定 --module", "design reviewer→human"),
            ('{"moduleTakeover": {"m": "design"}}', "m", "本地 moduleTakeover", "merge auto→human"),
            ("{bad", None, ".agent/config.json 无效", "merge auto→human"),
            ('{"takeover": "bad"}', None, "takeover 无效", "merge auto→human"),
            ('{"takeover": "merge", "moduleTakeover": {"m": "bad"}}', "m",
             "moduleTakeover 无效", "release auto-confirm→human"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, ".github/autopilot.yml", VALID_GITHUB_YML)
            for config, module, reason, change in cases:
                with self.subTest(config=config, module=module):
                    self._write(tmp, ".agent/config.json", config)
                    detail = resolve_status(tmp, module)["summary"].partition("\n")[2]
                    self.assertIn(reason, detail)
                    self.assertIn(change, detail)
                    self.assertNotIn("未设置 takeover", detail)

    def test_forge_local_governance_and_fail_closed_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            local_yml = VALID_GITHUB_YML.replace("forge: github", "forge: local").replace("merge: auto", "merge: human")
            self._write(tmp, ".github/autopilot.yml", local_yml)
            gov = load_governance(tmp)
            self.assertEqual(gov["forge"], "local")
            eff = effective_takeover(tmp)
            self.assertEqual(eff["forge"], "local")
            self.assertEqual((eff["design"], eff["merge"], eff["release"]), ("reviewer", "human", "auto-confirm"))
            st = resolve_status(tmp)
            self.assertTrue(st["ok"])
            self.assertEqual(st["forge"], "local")

        # forge: local forbids merge: auto
        with tempfile.TemporaryDirectory() as tmp:
            bad_merge = VALID_GITHUB_YML.replace("forge: github", "forge: local")
            self._write(tmp, ".github/autopilot.yml", bad_merge)
            with self.assertRaises(ConfigError):
                load_governance(tmp)

        # .gitlab/autopilot.yml cannot declare forge: local
        with tempfile.TemporaryDirectory() as tmp:
            bad_path = VALID_GITHUB_YML.replace("forge: github", "forge: local").replace("merge: auto", "merge: human")
            self._write(tmp, ".gitlab/autopilot.yml", bad_path)
            with self.assertRaises(ConfigError):
                load_governance(tmp)


if __name__ == "__main__":
    unittest.main()
