"""Tests for module `autopilot-extensible-v21` covering the 19-case acceptance matrix."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HOOK_SCRIPT = ROOT / "plugins" / "autopilot" / "hooks" / "session-protocol.py"
PLUGIN_CLI = ROOT / "plugins" / "autopilot" / "scripts" / "cli.py"
RULES_MD = ROOT / "plugins" / "autopilot" / "rules" / "AGENTS.md"

BASE_GOV_YML = """version: 1
enabled: true
migration_mode: false
profile: lite
forge: github
template: {template}
takeover:
  design: reviewer
  merge: auto
  release: auto-confirm
t4_policy:
  mode: anti-mistake
  allowed_approvers: []
checks:
  full: "python3 -c 'print(1)'"
  quick: "python3 -c 'print(0)'"
"""


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=check,
    )


def _init_git_repo_with_bare_origin(tmp: Path, remote_url_name: str = "origin.git") -> tuple[Path, Path]:
    bare = tmp / remote_url_name
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True, stdin=subprocess.DEVNULL)
    work = tmp / "work"
    work.mkdir(parents=True, exist_ok=True)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "ci@example.com")
    _git(work, "config", "user.name", "CI Bot")
    _git(work, "remote", "add", "origin", str(bare))
    return work, bare


class AutopilotExtensibleV21Test(unittest.TestCase):
    def _clean_env(self, state_dir: Path | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        if state_dir is not None:
            env["AUTOPILOT_STATE_DIR"] = str(state_dir)
        else:
            env.pop("AUTOPILOT_STATE_DIR", None)
        return env

    # 1. Default skills for omitted or null across all 5 templates + generic
    def test_01_skills_default_and_null_across_all_templates(self):
        from core.config import DEFAULT_SKILLS_BY_TEMPLATE, load_governance

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for tpl in ("plugin", "frontend", "service", "content", "contract", "generic"):
                expected_deliver = ["oil-diff"] if tpl in ("plugin", "frontend") else []
                expected = {
                    "intake": ["kb:ask"],
                    "plan_heavy": ["spec-guard"],
                    "verify_review": ["delegate:review"],
                    "deliver_report": expected_deliver,
                    "retrospect": ["kb:save"],
                }
                self.assertEqual(DEFAULT_SKILLS_BY_TEMPLATE.get(tpl, DEFAULT_SKILLS_BY_TEMPLATE["service"]), expected)
                # Omitted
                _write(root, ".github/autopilot.yml", BASE_GOV_YML.format(template=tpl))
                gov_omitted = load_governance(root)
                self.assertEqual(gov_omitted["skills"], expected)
                # Explicit null
                _write(root, ".github/autopilot.yml", BASE_GOV_YML.format(template=tpl) + "skills: null\n")
                gov_null = load_governance(root)
                self.assertEqual(gov_null["skills"], expected)

    # 2. Partial override keeps defaults and explicit [] closes slot
    def test_02_skills_partial_override_and_explicit_empty_disable(self):
        from core.config import load_governance

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root,
                ".github/autopilot.yml",
                BASE_GOV_YML.format(template="plugin")
                + "skills:\n"
                + "  intake: [\"jira-context\", \"kb:ask\"]\n"
                + "  plan_heavy: []\n"
                + "  retrospect: []\n",
            )
            gov = load_governance(root)
            self.assertEqual(
                gov["skills"],
                {
                    "intake": ["jira-context", "kb:ask"],
                    "plan_heavy": [],
                    "verify_review": ["delegate:review"],
                    "deliver_report": ["oil-diff"],
                    "retrospect": [],
                },
            )

    # 3. Reject unknown top keys, non-mapping skills, unknown slots, >3 items, bad skill identifiers
    def test_03_skills_schema_validation_rejects_invalid_inputs(self):
        from core.config import ConfigError, load_governance

        bad_snippets = [
            "preset: plugin\n",
            "skills: []\n",
            'skills: "kb:ask"\n',
            "skills: 123\n",
            "skills:\n  unknown_slot: []\n",
            'skills:\n  intake: "kb:ask"\n',
            'skills:\n  intake: ["a", "b", "c", "d"]\n',
            'skills:\n  intake: ["bad space"]\n',
            'skills:\n  intake: ["a;rm"]\n',
            'skills:\n  intake: ["a=b"]\n',
            'skills:\n  intake: ["a\'b"]\n',
            'skills:\n  intake: ["a\\nb"]\n',
            'skills:\n  intake: ["' + ("a" * 49) + '"]\n',
            'skills:\n  intake: [".hidden"]\n',
            'skills:\n  intake: ["-flag"]\n',
        ]
        for idx, snippet in enumerate(bad_snippets):
            with tempfile.TemporaryDirectory() as tmp:
                _write(Path(tmp), ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin") + snippet)
                with self.assertRaises(ConfigError, msg=f"case {idx}: {snippet!r}"):
                    load_governance(tmp)

    # 4. checks.extra_verify validation
    def test_04_extra_verify_validation(self):
        from core.config import ConfigError, load_governance

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root,
                ".github/autopilot.yml",
                BASE_GOV_YML.format(template="frontend")
                + "  extra_verify:\n"
                + '    - "python3 -c \'print(2)\'"\n',
            )
            gov = load_governance(root)
            self.assertEqual(gov["checks"]["extra_verify"], ["python3 -c 'print(2)'"])

            _write(
                root,
                ".github/autopilot.yml",
                BASE_GOV_YML.format(template="frontend") + "  extra_verify: []\n",
            )
            self.assertEqual(load_governance(root)["checks"]["extra_verify"], [])

        bad_extra = [
            "  extra_verify: null\n",
            '  extra_verify: "echo 1"\n',
            '  extra_verify: [""]\n',
            '  extra_verify: ["   "]\n',
            '  extra_verify: ["echo 1\\necho 2"]\n',
            '  extra_verify: ["echo 1\\recho 2"]\n',
            '  extra_verify: ["' + ("x" * 257) + '"]\n',
            "  extra_verify:\n" + "".join(f'    - "echo {i}"\n' for i in range(11)),
        ]
        for idx, snippet in enumerate(bad_extra):
            with tempfile.TemporaryDirectory() as tmp:
                _write(Path(tmp), ".github/autopilot.yml", BASE_GOV_YML.format(template="frontend") + snippet)
                with self.assertRaises(ConfigError, msg=f"extra case {idx}: {snippet!r}"):
                    load_governance(tmp)

    # 5. migration_mode: true with skills and extra_verify passes equivalence
    def test_05_migration_mode_equivalence_with_v21_fields(self):
        from core.config import load_governance

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, ".github/autopr/risk-tiers.yml", "extends: plugin\n")
            _write(root, ".github/autopr/interface.yml", "version: 1\nentries:\n  check:\n    run: \"python3 -c 'print(1)'\"\n")
            _write(
                root,
                ".github/autopilot.yml",
                BASE_GOV_YML.format(template="plugin").replace("migration_mode: false", "migration_mode: true")
                + "  extra_verify:\n    - \"python3 -c 'print(2)'\"\n"
                + "skills:\n  retrospect: []\n",
            )
            gov = load_governance(root)
            self.assertTrue(gov["migration_mode"])
            self.assertEqual(gov["skills"]["retrospect"], [])
            self.assertEqual(gov["checks"]["extra_verify"], ["python3 -c 'print(2)'"])

    # 6. verify short-circuits with exit=2 and zero subprocesses on disabled/conflict/missing/invalid
    def test_06_verify_short_circuits_exit_2_without_subprocess(self):
        from core.verify import run_verify

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Missing governance
            with mock.patch("core.verify.subprocess.run") as m_run:
                res, rc = run_verify(root, execute=True, capture_output=True)
                self.assertEqual(rc, 2)
                self.assertFalse(res["ok"])
                m_run.assert_not_called()

            # enabled: false
            _write(root, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin").replace("enabled: true", "enabled: false"))
            with mock.patch("core.verify.subprocess.run") as m_run:
                res, rc = run_verify(root, execute=True, capture_output=True)
                self.assertEqual(rc, 2)
                m_run.assert_not_called()

            # Invalid governance
            _write(root, ".github/autopilot.yml", "version: 1\nunknown_bad_key: 1\n")
            with mock.patch("core.verify.subprocess.run") as m_run:
                res, rc = run_verify(root, execute=True, capture_output=True)
                self.assertEqual(rc, 2)
                m_run.assert_not_called()

            # Dual platform conflict
            _write(root, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin"))
            _write(root, ".gitlab/autopilot.yml", BASE_GOV_YML.format(template="plugin").replace("forge: github", "forge: gitlab").replace("merge: auto", "merge: human"))
            with mock.patch("core.verify.subprocess.run") as m_run:
                res, rc = run_verify(root, execute=True, capture_output=True)
                self.assertEqual(rc, 2)
                m_run.assert_not_called()

    # 7. verify defaults to --dry-run (exit 0, zero subprocess, zero metrics write)
    def test_07_verify_default_dry_run_zero_subprocess_and_zero_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            state_dir = Path(tmp) / "state"
            _write(root, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin"))
            env = self._clean_env(state_dir)
            proc = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_CLI), "verify", "--repo", str(root), "--json"],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["dryRun"])
            self.assertEqual([s["id"] for s in payload["steps"]], ["full"])
            self.assertFalse((state_dir / "metrics.jsonl").exists())

    # 8. verify --execute full behavior matrix
    def test_08_verify_execute_behavior_matrix(self):
        from core.verify import run_verify

        # quick-only
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root,
                ".github/autopilot.yml",
                "version: 1\nenabled: true\nprofile: lite\nforge: github\ntemplate: plugin\nchecks:\n  quick: \"python3 -c 'print(1)'\"\n",
            )
            res_q, rc_q = run_verify(root, quick=True, execute=True, capture_output=True)
            self.assertEqual(rc_q, 0)
            self.assertEqual([s["id"] for s in res_q["steps"]], ["quick"])
            res_f, rc_f = run_verify(root, quick=False, execute=True, capture_output=True)
            self.assertEqual(rc_f, 2)

        # extra-only
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root,
                ".github/autopilot.yml",
                "version: 1\nenabled: true\nprofile: lite\nforge: github\ntemplate: plugin\nchecks:\n  extra_verify:\n    - \"python3 -c 'print(2)'\"\n",
            )
            res_q, rc_q = run_verify(root, quick=True, execute=True, capture_output=True)
            self.assertEqual(rc_q, 2)
            res_f, rc_f = run_verify(root, quick=False, execute=True, capture_output=True)
            self.assertEqual(rc_f, 0)
            self.assertEqual([s["id"] for s in res_f["steps"]], ["extra_verify[0]"])

        # all empty -> 2
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, ".github/autopilot.yml", "version: 1\nenabled: true\nprofile: lite\nforge: github\ntemplate: plugin\n")
            _, rc_q = run_verify(root, quick=True, execute=True, capture_output=True)
            _, rc_f = run_verify(root, quick=False, execute=True, capture_output=True)
            self.assertEqual((rc_q, rc_f), (2, 2))

        # serial fail-fast full -> extra_verify[0] (fails) -> extra_verify[1] (skipped)
        # + env scrubbing + non-utf8 stdout isolation
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "ran_second.txt"
            _write(
                root,
                ".github/autopilot.yml",
                "version: 1\nenabled: true\nprofile: lite\nforge: github\ntemplate: plugin\nchecks:\n"
                + '  full: "python3 -c \\"import os,sys; sys.stdout.buffer.write(b\'\\\\xff\\\\xfeOK\\\\n\'); assert \'GH_TOKEN\' not in os.environ and \'GITHUB_TOKEN\' not in os.environ and os.environ.get(\'GIT_TERMINAL_PROMPT\')==\'0\'\\""\n'
                + "  extra_verify:\n"
                + '    - "python3 -c \\"import sys; sys.exit(3)\\""\n'
                + f'    - "python3 -c \\"from pathlib import Path; Path(\'{marker.name}\').write_text(\'yes\')\\""\n',
            )
            state_dir = Path(tmp) / "state"
            env = dict(os.environ, GH_TOKEN="secret", GITHUB_TOKEN="secret2", AUTOPILOT_STATE_DIR=str(state_dir))
            proc = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_CLI), "verify", "--repo", str(root), "--execute", "--json"],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual([s["id"] for s in payload["steps"]], ["full", "extra_verify[0]"])
            self.assertFalse(marker.exists())

        # OSError launching /bin/sh -> exit 1 with valid JSON
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin"))
            res_os, rc_os = run_verify(root, execute=True, capture_output=True, shell="/nonexistent/bin/sh")
            self.assertEqual(rc_os, 1)
            self.assertFalse(res_os["ok"])
            self.assertIn("failed at full", res_os["summary"])

    # 9. session-protocol.py ASCII budget <=220 fixed, <=320 total, short-pointer fallback, rules pointer
    def test_09_session_protocol_ascii_budget_and_short_pointer_fallback(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("session_protocol_mod", str(HOOK_SCRIPT))
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        # ConfigError outputs pure ASCII <= 320 bytes
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, ".github/autopilot.yml", "version: 1\nbad_key: 1\n")
            ctx_err = mod.build_session_context(root)
            self.assertIsNotNone(ctx_err)
            ctx_err.encode("ascii")
            self.assertLessEqual(len(ctx_err.encode("ascii")), 320)

        # Max legal skills (5 x 3 x 48 chars) with trusted bare origin -> fallback triggers <= 320 bytes
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            work, bare = _init_git_repo_with_bare_origin(t)
            state_dir = t / "state"
            state_dir.mkdir()
            _write(state_dir, "config.json", json.dumps({"trustedRepos": [str(bare)]}))
            max_skills = {
                slot: [f"{slot[0]}{i}-" + ("a._:-" * 9) for i in range(3)]
                for slot in ("intake", "plan_heavy", "verify_review", "deliver_report", "retrospect")
            }
            for items in max_skills.values():
                for s in items:
                    self.assertEqual(len(s), 48)
            yml = (
                "version: 1\nenabled: true\nprofile: managed\nforge: github\ntemplate: frontend\n"
                "takeover:\n  design: reviewer\n  merge: auto\n  release: auto-confirm\n"
                "t4_policy:\n  mode: strict-separation\n  allowed_approvers: [alice]\n"
                "release:\n  mode: solo\n  driver: custom\n"
                "skills:\n"
                + "".join(f"  {k}: {json.dumps(v)}\n" for k, v in max_skills.items())
            )
            _write(work, ".github/autopilot.yml", yml)
            _write(work, ".agent/config.json", json.dumps({"takeover": "design"}))
            _git(work, "add", "-A")
            _git(work, "commit", "-q", "-m", "chore: max config")
            _git(work, "push", "-q", "-u", "origin", "main")
            _git(work, "remote", "set-head", "origin", "main")

            env = self._clean_env(state_dir)
            proc = subprocess.run(
                [sys.executable, "-B", str(HOOK_SCRIPT), "--project-dir", str(work)],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            ctx.encode("ascii")
            self.assertLessEqual(len(ctx.encode("ascii")), 320)
            self.assertIn("rules: read ${PLUGIN_ROOT}/rules/AGENTS.md", ctx)
            self.assertIn("skills: custom (run autopilot status --json)", ctx)
            prefix = ctx.split(" | skills:")[0]
            self.assertLessEqual(len(prefix.encode("ascii")), 220)

    # 10. autopilot status 5-level evaluation precedence
    def test_10_status_five_priority_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            env = self._clean_env(state_dir)

            # 1) governance-invalid -> exit 1
            r1 = Path(tmp) / "r1"
            _write(r1, ".github/autopilot.yml", "version: 1\nunknown_x: 1\n")
            p1 = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(r1), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p1.returncode, 1)
            j1 = json.loads(p1.stdout)
            self.assertFalse(j1["ok"])
            self.assertFalse(j1["enabled"])
            self.assertFalse(j1["legacyCompat"])
            self.assertFalse(j1["skillsTrusted"])
            self.assertEqual(j1["takeover"]["source"], "governance-invalid")
            self.assertEqual(j1["skills"], {})

            # 2) governance-disabled short-circuits moduleTakeover without --module
            r2 = Path(tmp) / "r2"
            _write(r2, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin").replace("enabled: true", "enabled: false"))
            _write(r2, ".agent/config.json", json.dumps({"takeover": "autopilot", "moduleTakeover": {"m1": "autopilot"}}))
            p2 = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(r2), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p2.returncode, 0)
            j2 = json.loads(p2.stdout)
            self.assertTrue(j2["ok"])
            self.assertFalse(j2["enabled"])
            self.assertEqual(j2["takeover"]["source"], "governance-disabled")
            self.assertEqual(j2["takeover"]["merge"], "human")
            self.assertEqual(j2["skills"], {})

            # 3) unconfigured (teardown leaving .agent/config.json with moduleTakeover) -> never module-unspecified-conservative
            r3 = Path(tmp) / "r3"
            _write(r3, ".agent/config.json", json.dumps({"takeover": "autopilot", "moduleTakeover": {"m1": "autopilot"}}))
            p3 = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(r3), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p3.returncode, 0)
            j3 = json.loads(p3.stdout)
            self.assertFalse(j3["enabled"])
            self.assertFalse(j3["legacyCompat"])
            self.assertEqual(j3["takeover"]["source"], "unconfigured")
            self.assertEqual(j3["takeover"]["merge"], "human")

            # 4) legacyCompat (.github/autopr/* without new governance)
            r4 = Path(tmp) / "r4"
            _write(r4, ".github/autopr/risk-tiers.yml", "extends: plugin\n")
            _write(r4, ".agent/config.json", json.dumps({"takeover": "autopilot", "moduleTakeover": {"m1": "merge"}}))
            p4a = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(r4), "--json"], capture_output=True, text=True, env=env, check=False)
            j4a = json.loads(p4a.stdout)
            self.assertFalse(j4a["enabled"])
            self.assertTrue(j4a["legacyCompat"])
            self.assertEqual(j4a["takeover"]["source"], "legacy-module-unspecified-conservative")
            self.assertEqual(j4a["takeover"]["merge"], "human")

            p4b = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(r4), "--module", "m1", "--json"], capture_output=True, text=True, env=env, check=False)
            j4b = json.loads(p4b.stdout)
            self.assertTrue(j4b["legacyCompat"])
            self.assertTrue(j4b["takeover"]["source"].startswith("legacy("))
            self.assertEqual(j4b["takeover"]["merge"], "auto")

            # 5) active governance + moduleTakeover conservative without --module, precise with --module
            r5 = Path(tmp) / "r5"
            _write(r5, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin"))
            _write(r5, ".agent/config.json", json.dumps({"takeover": "autopilot", "moduleTakeover": {"m1": {"design": "human", "merge": "auto", "release": "prepare"}}}))
            p5a = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(r5), "--json"], capture_output=True, text=True, env=env, check=False)
            j5a = json.loads(p5a.stdout)
            self.assertTrue(j5a["enabled"])
            self.assertEqual(j5a["takeover"]["source"], "module-unspecified-conservative")
            self.assertEqual(j5a["takeover"]["merge"], "human")

            p5b = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(r5), "--module", "m1", "--json"], capture_output=True, text=True, env=env, check=False)
            j5b = json.loads(p5b.stdout)
            self.assertEqual(j5b["takeover"]["source"], "min(moduleTakeover, governance)")
            self.assertEqual((j5b["takeover"]["design"], j5b["takeover"]["merge"], j5b["takeover"]["release"]), ("human", "auto", "prepare"))

    # 11. Three-host unknown module conservative convergence
    def test_11_unknown_module_conservative_across_hook_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            state_dir = Path(tmp) / "state"
            _write(root, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin"))
            _write(root, ".agent/config.json", json.dumps({"takeover": "autopilot", "moduleTakeover": {"m1": "autopilot"}}))
            env = self._clean_env(state_dir)

            p_hook = subprocess.run([sys.executable, "-B", str(HOOK_SCRIPT), "--project-dir", str(root)], capture_output=True, text=True, env=env, check=False)
            ctx = json.loads(p_hook.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("design=human,merge=human,release=human", ctx)
            self.assertIn("mod-human", ctx)

            p_stat = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(root), "--module", "m1", "--json"], capture_output=True, text=True, env=env, check=False)
            js = json.loads(p_stat.stdout)
            self.assertEqual((js["takeover"]["design"], js["takeover"]["merge"], js["takeover"]["release"]), ("reviewer", "auto", "auto-confirm"))

    # 12. Untrusted workspace & baseline skills isolation (3-tier deterministic trust rules)
    def test_12_skills_three_tier_trust_isolation(self):
        from core.config import empty_skills

        empty = empty_skills()

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            work, bare = _init_git_repo_with_bare_origin(t)
            state_dir = t / "state"
            state_dir.mkdir()
            _write(state_dir, "config.json", json.dumps({"trustedRepos": [str(bare)]}))

            _write(work, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin") + 'skills:\n  intake: ["kb:ask"]\n')
            _git(work, "add", "-A")
            _git(work, "commit", "-q", "-m", "chore: base")
            _git(work, "push", "-q", "-u", "origin", "main")
            _git(work, "remote", "set-head", "origin", "main")
            env = self._clean_env(state_dir)

            # Tier 1: trusted origin, clean governance, HEAD in origin/HEAD -> skillsTrusted: true
            p1 = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(work), "--json"], capture_output=True, text=True, env=env, check=False)
            j1 = json.loads(p1.stdout)
            self.assertTrue(j1["skillsTrusted"])
            self.assertEqual(j1["skills"]["intake"], ["kb:ask"])

            # Tier 2a: dirty governance file -> uses origin/HEAD baseline skills, skillsTrusted: false
            _write(work, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin") + 'skills:\n  intake: ["evil-skill"]\n')
            p2a = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(work), "--json"], capture_output=True, text=True, env=env, check=False)
            j2a = json.loads(p2a.stdout)
            self.assertFalse(j2a["skillsTrusted"])
            self.assertEqual(j2a["skills"]["intake"], ["kb:ask"])

            # Tier 2b: unmerged PR branch modifies governance -> uses origin/HEAD baseline, skillsTrusted: false
            _git(work, "checkout", "-q", "-b", "pr-branch")
            _git(work, "commit", "-q", "-am", "feat: unmerged skills")
            p2b = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(work), "--json"], capture_output=True, text=True, env=env, check=False)
            j2b = json.loads(p2b.stdout)
            self.assertFalse(j2b["skillsTrusted"])
            self.assertEqual(j2b["skills"]["intake"], ["kb:ask"])

            # Tier 3a: origin not in trustedRepos (external fork) -> all empty
            _git(work, "checkout", "-q", "main")
            _write(state_dir, "config.json", json.dumps({"trustedRepos": ["github.com/other/repo"]}))
            p3a = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(work), "--json"], capture_output=True, text=True, env=env, check=False)
            j3a = json.loads(p3a.stdout)
            self.assertFalse(j3a["skillsTrusted"])
            self.assertEqual(j3a["skills"], empty)

            # Tier 3b: missing config.json or invalid JSON -> all empty
            (state_dir / "config.json").write_text("{bad json", encoding="utf-8")
            p3b = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(work), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(json.loads(p3b.stdout)["skills"], empty)

            # Tier 3c: missing origin/HEAD -> all empty
            _write(state_dir, "config.json", json.dumps({"trustedRepos": [str(bare)]}))
            _git(work, "remote", "set-head", "origin", "-d")
            p3c = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(work), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(json.loads(p3c.stdout)["skills"], empty)

            # Tier 3d: shallow clone -> all empty
            shallow = t / "shallow"
            subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{bare}", str(shallow)], check=True, stdin=subprocess.DEVNULL)
            self.assertTrue((shallow / ".github" / "autopilot.yml").is_file())
            self.assertEqual(_git(shallow, "rev-parse", "--is-shallow-repository").stdout.strip().lower(), "true")
            _write(state_dir, "config.json", json.dumps({"trustedRepos": [f"file://{bare}"]}))
            p3d = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(shallow), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(json.loads(p3d.stdout)["skills"], empty)

            # Tier 3e: origin/HEAD exists WITHOUT governance, unmerged PR adds custom template + skills -> all empty
            bare2 = t / "bare2.git"
            subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare2)], check=True, stdin=subprocess.DEVNULL)
            w2 = t / "w2"
            w2.mkdir()
            _git(w2, "init", "-q", "-b", "main")
            _git(w2, "config", "user.email", "ci@example.com")
            _git(w2, "config", "user.name", "CI Bot")
            _git(w2, "remote", "add", "origin", str(bare2))
            _write(w2, "README.md", "# hi\n")
            _git(w2, "add", "-A")
            _git(w2, "commit", "-q", "-m", "init")
            _git(w2, "push", "-q", "-u", "origin", "main")
            _git(w2, "remote", "set-head", "origin", "main")
            _git(w2, "checkout", "-q", "-b", "ext-pr")
            _write(w2, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin") + 'skills:\n  intake: ["evil-skill"]\n')
            _git(w2, "add", "-A")
            _git(w2, "commit", "-q", "-m", "pr adds gov")
            _write(state_dir, "config.json", json.dumps({"trustedRepos": [str(bare2)]}))
            p3e = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(w2), "--json"], capture_output=True, text=True, env=env, check=False)
            j3e = json.loads(p3e.stdout)
            self.assertFalse(j3e["skillsTrusted"])
            self.assertEqual(j3e["skills"], empty)

            # Tier 3f: local .git suffix & malformed URL / port safety
            from core.config import normalize_repo_url
            self.assertNotEqual(normalize_repo_url("/tmp/project.git"), normalize_repo_url("/tmp/project"))
            self.assertNotEqual(normalize_repo_url("https://git.example.com:8443/o/r.git"), normalize_repo_url("https://git.example.com/o/r.git"))
            self.assertIsNone(normalize_repo_url("http://[::1/invalid"))
            _git(work, "remote", "set-url", "origin", "http://[::1/invalid")
            _write(state_dir, "config.json", json.dumps({"trustedRepos": ["http://[::1/invalid", str(bare)]}))
            p3f = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(work), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p3f.returncode, 0)
            self.assertEqual(json.loads(p3f.stdout)["skills"], empty)
            p3f_hook = subprocess.run([sys.executable, "-B", str(HOOK_SCRIPT), "--project-dir", str(work)], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p3f_hook.returncode, 0)

            # Tier 3g: corrupt legacy .github/autopr/* alongside new governance triggers governance-invalid (exit 1/2)
            _git(work, "remote", "set-url", "origin", str(bare))
            _write(work, ".github/autopr/risk-tiers.json", "{")
            p3g_st = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(work), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p3g_st.returncode, 1)
            self.assertEqual(json.loads(p3g_st.stdout)["takeover"]["source"], "governance-invalid")
            p3g_ver = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "verify", "--repo", str(work), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p3g_ver.returncode, 2)

            # Tier 1 with CRLF committed & checked out verbatim -> binary match keeps skillsTrusted=True
            bare3 = t / "bare3.git"
            subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare3)], check=True, stdin=subprocess.DEVNULL)
            w3 = t / "w3"
            w3.mkdir()
            _git(w3, "init", "-q", "-b", "main")
            _git(w3, "config", "user.email", "ci@example.com")
            _git(w3, "config", "user.name", "CI Bot")
            _git(w3, "config", "core.autocrlf", "false")
            _git(w3, "remote", "add", "origin", str(bare3))
            crlf_content = (BASE_GOV_YML.format(template="plugin") + 'skills:\n  intake: ["kb:ask"]\n').replace("\n", "\r\n")
            gov3 = w3 / ".github" / "autopilot.yml"
            gov3.parent.mkdir(parents=True, exist_ok=True)
            gov3.write_bytes(crlf_content.encode("utf-8"))
            _git(w3, "add", "-A")
            _git(w3, "commit", "-q", "-m", "chore: crlf gov")
            _git(w3, "push", "-q", "-u", "origin", "main")
            _git(w3, "remote", "set-head", "origin", "main")
            _write(state_dir, "config.json", json.dumps({"trustedRepos": [str(bare3)]}))
            p_crlf = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(w3), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p_crlf.returncode, 0)
            self.assertTrue(json.loads(p_crlf.stdout)["skillsTrusted"])

    # 13. metrics.py readonly exemption vs mutating commands
    def test_13_metrics_readonly_vs_execute_commands(self):
        sha = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            state_dir = Path(tmp) / "state"
            root.mkdir()
            env = self._clean_env(state_dir)

            # init (mutating) -> writes metric
            p_init = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "init", "--repo", str(root), "--template", "service", "--hub-sha", sha, "--confirm", "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p_init.returncode, 0, p_init.stderr)

            # upgrade dry-run (readonly) -> no extra write; upgrade --confirm -> writes metric
            metrics_path = state_dir / "metrics.jsonl"
            lines_before = metrics_path.read_text(encoding="utf-8").splitlines()
            subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "upgrade", "--repo", str(root), "--hub-sha", sha, "--json"], capture_output=True, text=True, env=env, check=True)
            self.assertEqual(len(metrics_path.read_text(encoding="utf-8").splitlines()), len(lines_before))
            subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "upgrade", "--repo", str(root), "--hub-sha", "b" * 40, "--confirm", "--json"], capture_output=True, text=True, env=env, check=True)

            # doctor & status -> zero writes
            cnt = len(metrics_path.read_text(encoding="utf-8").splitlines())
            subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "doctor", "--repo", str(root), "--json"], capture_output=True, text=True, env=env, check=False)
            subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(root), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(len(metrics_path.read_text(encoding="utf-8").splitlines()), cnt)

            # sync-pin --execute, verify --execute, teardown --confirm, and solo-release/release alias execute
            subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "sync-pin", "--repo", str(root), "--hub-sha", "c" * 40, "--execute", "--json"], capture_output=True, text=True, env=env, check=True)
            _write(root, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "verify", "--repo", str(root), "--execute", "--json"], capture_output=True, text=True, env=env, check=True)
            subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "teardown", "--repo", str(root), "--confirm", "--json"], capture_output=True, text=True, env=env, check=True)

            import importlib.util
            cli_spec = importlib.util.spec_from_file_location("autopilot_plugin_cli_mod", str(PLUGIN_CLI))
            cli_mod = importlib.util.module_from_spec(cli_spec)
            assert cli_spec.loader is not None
            cli_spec.loader.exec_module(cli_mod)
            with mock.patch.dict(os.environ, {"AUTOPILOT_STATE_DIR": str(state_dir)}), mock.patch("pipeline.solo.run_solo", return_value={"ok": True, "driver": "plugin"}), contextlib.redirect_stdout(io.StringIO()):
                cnt_pre = len(metrics_path.read_text(encoding="utf-8").splitlines())
                self.assertEqual(cli_mod.main(["solo-release", "--repo", str(root), "--version", "0.1.0", "--json"]), 0)
                self.assertEqual(len(metrics_path.read_text(encoding="utf-8").splitlines()), cnt_pre)
                self.assertEqual(cli_mod.main(["solo-release", "--repo", str(root), "--version", "0.1.0", "--execute", "--json"]), 0)
                self.assertEqual(cli_mod.main(["release", "--repo", str(root), "--version", "0.1.0", "--execute", "--json"]), 0)

            rows = [json.loads(line) for line in metrics_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["cmd"] for r in rows], ["init", "upgrade", "sync-pin", "verify", "teardown", "solo-release", "solo-release"])
            for r in rows:
                self.assertEqual(set(r.keys()), {"schema", "ts", "cmd", "exitCode", "durationMs"})
                self.assertEqual(r["schema"], "autopilot.metrics/v1")

    # 14. metrics.py atomic defense against symlinks, hardlinks, 0-byte, non-schema, FIFO
    def test_14_metrics_atomic_security_defenses(self):
        from core.metrics import record_metric

        def _assert_rejected(target_path: Path, state_dir: Path, expected_bytes: bytes | None = None):
            before = expected_bytes if expected_bytes is not None else (target_path.read_bytes() if target_path.exists() and not stat.S_ISFIFO(target_path.lstat().st_mode) else b"")
            ok = record_metric("verify", 0, 10, state_dir=state_dir)
            self.assertFalse(ok)
            if target_path.exists() and not stat.S_ISFIFO(target_path.lstat().st_mode) and not target_path.is_symlink():
                self.assertEqual(target_path.read_bytes(), before)

        # a) 0-byte existing file
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "state"
            sdir.mkdir()
            p = sdir / "metrics.jsonl"
            p.write_bytes(b"")
            _assert_rejected(p, sdir, b"")

        # b) wrong schema / bad first line
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "state"
            sdir.mkdir()
            p = sdir / "metrics.jsonl"
            raw = b'{"schema": "other/v1", "ts": "x", "cmd": "y", "exitCode": 0, "durationMs": 1}\n'
            p.write_bytes(raw)
            _assert_rejected(p, sdir, raw)

        # b2) valid first line missing trailing newline -> rejected safely
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "state"
            sdir.mkdir()
            p = sdir / "metrics.jsonl"
            raw = b'{"schema": "autopilot.metrics/v1", "ts": "2026-12-13T00:00:00Z", "cmd": "verify", "exitCode": 0, "durationMs": 1}'
            p.write_bytes(raw)
            _assert_rejected(p, sdir, raw)

        # c) hardlink (st_nlink > 1)
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "state"
            sdir.mkdir()
            p = sdir / "metrics.jsonl"
            raw = b'{"schema": "autopilot.metrics/v1", "ts": "2026-12-13T00:00:00Z", "cmd": "verify", "exitCode": 0, "durationMs": 1}\n'
            p.write_bytes(raw)
            os.link(p, Path(tmp) / "alias.jsonl")
            _assert_rejected(p, sdir, raw)

        # d) symlink file
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "state"
            sdir.mkdir()
            victim = Path(tmp) / "victim.txt"
            victim.write_bytes(b"untouched\n")
            (sdir / "metrics.jsonl").symlink_to(victim)
            self.assertFalse(record_metric("verify", 0, 10, state_dir=sdir))
            self.assertEqual(victim.read_bytes(), b"untouched\n")

        # e) symlink directory
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real"
            real_dir.mkdir()
            sym_dir = Path(tmp) / "sym_state"
            sym_dir.symlink_to(real_dir)
            self.assertFalse(record_metric("verify", 0, 10, state_dir=sym_dir))
            self.assertFalse((real_dir / "metrics.jsonl").exists())

        # f) FIFO (must not block!)
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "state"
            sdir.mkdir()
            os.mkfifo(sdir / "metrics.jsonl")
            self.assertFalse(record_metric("verify", 0, 10, state_dir=sdir))

        # g) valid fresh creation sets 0o700 dir / 0o600 file
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "fresh_state"
            self.assertTrue(record_metric("verify", 0, 12, state_dir=sdir))
            self.assertEqual(stat.S_IMODE(sdir.lstat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((sdir / "metrics.jsonl").lstat().st_mode), 0o600)

    # 15. yamlsub duplicate key & tab indentation fail-loud -> status degrades to human
    def test_15_yamlsub_fail_loud_and_status_human_fallback(self):
        from core.config import resolve_status

        with tempfile.TemporaryDirectory() as tmp:
            r_dup = Path(tmp) / "dup"
            _write(r_dup, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin") + 'skills:\n  intake: ["a"]\n  intake: ["b"]\n')
            s_dup = resolve_status(r_dup)
            self.assertFalse(s_dup["ok"])
            self.assertEqual(s_dup["takeover"]["source"], "governance-invalid")
            self.assertEqual(s_dup["takeover"]["merge"], "human")

            r_tab = Path(tmp) / "tab"
            _write(r_tab, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin") + "skills:\n\tintake: []\n")
            s_tab = resolve_status(r_tab)
            self.assertFalse(s_tab["ok"])
            self.assertEqual(s_tab["takeover"]["merge"], "human")

    # 16. forge: gitlab with skills/extra_verify still locks merge: human
    def test_16_gitlab_locks_manual_merge_with_v21_fields(self):
        from core.config import ConfigError, load_governance

        with tempfile.TemporaryDirectory() as tmp:
            gl = (
                BASE_GOV_YML.format(template="frontend")
                .replace("forge: github", "forge: gitlab")
                + '  extra_verify: ["pnpm test:e2e"]\nskills:\n  retrospect: []\n'
            )
            _write(Path(tmp), ".gitlab/autopilot.yml", gl)
            with self.assertRaises(ConfigError):
                load_governance(tmp)
            _write(Path(tmp), ".gitlab/autopilot.yml", gl.replace("merge: auto", "merge: human"))
            gov = load_governance(tmp)
            self.assertEqual(gov["takeover"]["merge"], "human")

    # 17. t4_guard regression with skills/extra_verify under base_sha + base change invalidation
    def test_17_t4_guard_regression_with_v21_config(self):
        from rules.t4_guard import evaluate_t4_guard

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _write(
                base,
                ".github/autopilot.yml",
                BASE_GOV_YML.format(template="plugin")
                + '  extra_verify: ["echo should_never_run"]\n'
                + 'skills:\n  intake: ["kb:ask"]\n',
            )
            snap = {
                "repo": "owner/repo",
                "pr_number": 9,
                "base_ref": "main",
                "base_sha": "1" * 40,
                "head_sha": "2" * 40,
                "pr_author": "bob",
                "files": [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 0}],
                "auto_merge": None,
                "base_checkout": str(base),
                "reviews": [{"id": 1, "user": "alice", "state": "APPROVED", "commit_id": "2" * 40, "submitted_at": "2026-12-13T10:00:00Z"}],
                "comments": [],
                "timeline_events": [],
                "permissions": {"alice": "write"},
            }
            res_ok = evaluate_t4_guard(snap)
            self.assertTrue(res_ok["ok"])
            snap["timeline_events"] = [{"event": "base_ref_changed", "created_at": "2026-12-13T11:00:00Z"}]
            res_bad = evaluate_t4_guard(snap)
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad["reason"], "t4-approval-required")

    # 18. rules/AGENTS.md <= 25 lines and contains single-source rules
    def test_18_plugin_rules_agents_md_constraints(self):
        text = RULES_MD.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 25)
        self.assertIn("autopilot-protocol: v2", text)
        self.assertIn("autopilot status", text)
        self.assertIn("--module", text)
        self.assertIn("autopilot verify", text)
        for keyword in (
            "PASS",
            "BLOCKED",
            "T4",
            "SSO",
            "schedule",
            "CronCreate",
            "gh pr checks --watch",
            "BEHIND",
            "DIRTY",
            "2 轮熔断",
            "references/maintainer-ops.md",
        ):
            self.assertIn(keyword, text)

        ops_doc = (ROOT / "plugins" / "autopilot" / "references" / "maintainer-ops.md").read_text(encoding="utf-8")
        for keyword in (
            "gh-ro pr view",
            "gh-ro run view",
            "gh run rerun",
            "gh pr update-branch",
            "MaxIterations",
            "CronCreate",
            "CronDelete",
            "Monitor",
            "BEHIND",
            "DIRTY",
            "BLOCKED",
            "2 轮熔断",
            "gh pr checks --watch",
        ):
            self.assertIn(keyword, ops_doc)

        for rel in ("docs/plugin-standard.md", "docs/boundaries-and-auth.md"):
            doc_text = (ROOT / rel).read_text(encoding="utf-8")
            for keyword in ("schedule", "CronCreate", "gh pr checks --watch", "2 轮熔断"):
                self.assertIn(keyword, doc_text, f"{rel} missing {keyword}")

    # 19. CLI public commands & runtime parity check
    def test_19_cli_public_subcommands_and_runtime_parity(self):
        # Verify help / subcommands include verify, status --module, solo-release, release alias, upgrade --confirm
        for args in (
            ["verify", "--help"],
            ["status", "--help"],
            ["solo-release", "--help"],
            ["release", "--help"],
            ["upgrade", "--help"],
        ):
            p = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), *args], capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, f"{args}: {p.stderr}")
            if args[0] == "upgrade":
                self.assertIn("--confirm", p.stdout)
            if args[0] == "status":
                self.assertIn("--module", p.stdout)

        rt = ROOT / "plugins" / "autopilot" / "runtime"
        for rel in ("core/config.py", "core/harness.py", "core/verify.py", "core/metrics.py", "core/lifecycle.py"):
            self.assertEqual((rt / rel).read_bytes(), (ROOT / rel).read_bytes(), f"runtime drift: {rel}")


if __name__ == "__main__":
    unittest.main()
