"""Tests for module `autopilot-extensible-v21` covering the 19-case acceptance matrix."""
from __future__ import annotations

import contextlib
import io
import json
import os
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

    # 1. Legacy `skills` key stays tolerated & ignored silently; retired D10/D12 fields absent from status
    def test_01_legacy_skills_key_ignored_compat(self):
        from core.config import ConfigError, load_governance, resolve_status

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root,
                ".github/autopilot.yml",
                BASE_GOV_YML.format(template="plugin") + 'skills:\n  intake: ["kb:ask"]\n',
            )
            gov = load_governance(root)
            self.assertNotIn("skills", gov)
            st = resolve_status(root)
            self.assertTrue(st["ok"])
            for retired in ("skills", "skillsTrusted", "worktreeMode", "worktreeRoot"):
                self.assertNotIn(retired, st)
            _write(root, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin") + "preset: plugin\n")
            with self.assertRaises(ConfigError):
                load_governance(root)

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
            self.assertNotIn("skills", gov)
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

    # 7. verify defaults to --dry-run (exit 0, zero subprocess, no metrics.jsonl)
    def test_07_verify_default_dry_run_zero_subprocess(self):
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

        # Legacy skills key with longest metadata -> ignored, stays pure ASCII <= 220B
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            work, _bare = _init_git_repo_with_bare_origin(t)
            state_dir = t / "state"
            state_dir.mkdir()
            yml = (
                "version: 1\nenabled: true\nprofile: managed\nforge: github\ntemplate: frontend\n"
                "takeover:\n  design: reviewer\n  merge: auto\n  release: auto-confirm\n"
                "t4_policy:\n  mode: strict-separation\n  allowed_approvers: [alice]\n"
                "release:\n  mode: solo\n  driver: custom\n"
                "skills:\n"
                "  intake: [\"kb:ask\"]\n"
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
            self.assertNotIn("skills:", ctx)
            self.assertLessEqual(len(ctx.encode("ascii")), 220)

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
            self.assertEqual(j1["takeover"]["source"], "governance-invalid")
            self.assertNotIn("skills", j1)
            self.assertNotIn("skillsTrusted", j1)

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
            self.assertNotIn("skills", j2)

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

            # 6) corrupt legacy .github/autopr/* alongside new governance triggers governance-invalid (exit 1/2)
            r6 = Path(tmp) / "r6"
            _write(r6, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin"))
            _write(r6, ".github/autopr/risk-tiers.json", "{")
            p6_st = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(r6), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p6_st.returncode, 1)
            self.assertEqual(json.loads(p6_st.stdout)["takeover"]["source"], "governance-invalid")
            p6_ver = subprocess.run([sys.executable, "-B", str(PLUGIN_CLI), "verify", "--repo", str(r6), "--json"], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p6_ver.returncode, 2)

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

    # 15. yamlsub duplicate key & tab indentation fail-loud -> status degrades to human
    def test_15_yamlsub_fail_loud_and_status_human_fallback(self):
        from core.config import resolve_status

        with tempfile.TemporaryDirectory() as tmp:
            r_dup = Path(tmp) / "dup"
            _write(r_dup, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin") + "checks:\n  full: \"a\"\n  full: \"b\"\n")
            s_dup = resolve_status(r_dup)
            self.assertFalse(s_dup["ok"])
            self.assertEqual(s_dup["takeover"]["source"], "governance-invalid")
            self.assertEqual(s_dup["takeover"]["merge"], "human")

            r_tab = Path(tmp) / "tab"
            _write(r_tab, ".github/autopilot.yml", BASE_GOV_YML.format(template="plugin") + "t4_policy:\n\tmode: anti-mistake\n")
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
        self.assertIn("delegate:review --author-host", text)
        self.assertIn("review_backend_by_host", text)
        self.assertIn("目标后端不可用则报告未审", text)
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
        for rel in ("core/config.py", "core/harness.py", "core/verify.py", "core/lifecycle.py"):
            self.assertEqual((rt / rel).read_bytes(), (ROOT / rel).read_bytes(), f"runtime drift: {rel}")


if __name__ == "__main__":
    unittest.main()
