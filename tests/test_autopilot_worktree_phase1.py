"""Tests for Worktree isolation Phase 1 (`core/config.py`, `rules/AGENTS.md`, linked worktrees)."""
from __future__ import annotations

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

GOV_YML = """version: 1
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
  full: "python3 -c 'print(1)'"
  quick: "python3 -c 'print(0)'"
"""


def _write(root: Path, rel: str, content: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=check,
    )


class AutopilotWorktreePhase1Test(unittest.TestCase):
    def _clean_env(self, state_dir: Path, extra_home: Path | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env["AUTOPILOT_STATE_DIR"] = str(state_dir)
        if extra_home is not None:
            env["HOME"] = str(extra_home)
        return env

    def test_01_default_and_null_worktree_config(self):
        from core.config import resolve_status

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            repo = t / "my-repo"
            state_dir = t / "state"
            state_dir.mkdir()
            _write(repo, ".github/autopilot.yml", GOV_YML)
            expected_root = str((t / ".worktrees").resolve())

            # Absent config.json -> default on-conflict + <repo_parent>/.worktrees
            st1 = resolve_status(repo, state_dir=state_dir)
            self.assertEqual(st1["worktreeMode"], "on-conflict")
            self.assertEqual(st1["worktreeRoot"], expected_root)
            self.assertNotIn("worktreeError", st1)

            # Explicit null worktree -> same default
            _write(state_dir, "config.json", json.dumps({"worktree": None}))
            st2 = resolve_status(repo, state_dir=state_dir)
            self.assertEqual(st2["worktreeMode"], "on-conflict")
            self.assertEqual(st2["worktreeRoot"], expected_root)

    def test_02_explicit_modes_tilde_root_and_cli_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            repo = t / "repo"
            fake_home = t / "fakehome"
            fake_home.mkdir()
            state_dir = t / "state"
            state_dir.mkdir()
            _write(repo, ".github/autopilot.yml", GOV_YML)

            for mode in ("on-conflict", "always", "off"):
                _write(
                    state_dir,
                    "config.json",
                    json.dumps({"worktree": {"mode": mode, "root": "~/ext-wt"}}),
                )
                p = subprocess.run(
                    [sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(repo), "--json"],
                    capture_output=True,
                    text=True,
                    env=self._clean_env(state_dir, extra_home=fake_home),
                    stdin=subprocess.DEVNULL,
                    check=True,
                )
                data = json.loads(p.stdout)
                self.assertTrue(data["ok"])
                self.assertEqual(data["worktreeMode"], mode)
                self.assertEqual(data["worktreeRoot"], str((fake_home / "ext-wt").resolve()))
                self.assertNotIn("worktreeError", data)
                self.assertFalse((state_dir / "metrics.jsonl").exists())

    def test_03_invalid_or_in_repo_worktree_fails_closed(self):
        from core.config import resolve_status

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            repo = t / "RepoMix"
            state_dir = t / "state"
            state_dir.mkdir()
            _write(repo, ".github/autopilot.yml", GOV_YML)

            symlink_inside = t / "sym_wt"
            symlink_inside.symlink_to(repo / ".worktrees")

            bad_configs = [
                "{corrupt json",
                json.dumps({"worktree": "always"}),
                json.dumps({"worktree": {"mode": "invalid-mode"}}),
                json.dumps({"worktree": {"mode": None}}),
                json.dumps({"worktree": {"mode": "always", "unknown": 1}}),
                json.dumps({"worktree": {"mode": "always", "root": ".worktrees"}}),
                json.dumps({"worktree": {"mode": "always", "root": "../.worktrees"}}),
                json.dumps({"worktree": {"mode": "always", "root": ""}}),
                json.dumps({"worktree": {"mode": "always", "root": "/tmp/wt\x00bad"}}),
                json.dumps({"worktree": {"mode": "always", "root": str(repo)}}),
                json.dumps({"worktree": {"mode": "always", "root": str(repo / ".worktrees")}}),
                json.dumps({"worktree": {"mode": "always", "root": str(symlink_inside)}}),
            ]
            # On case-insensitive volumes (e.g. macOS APFS), case alias of repo must also be rejected
            if (t / "repomix").exists() and os.path.samefile(t / "repomix", repo):
                bad_configs.append(json.dumps({"worktree": {"mode": "always", "root": str(t / "repomix" / ".worktrees")}}))

            for idx, cfg_text in enumerate(bad_configs):
                _write(state_dir, "config.json", cfg_text)
                st = resolve_status(repo, state_dir=state_dir)
                self.assertTrue(st["ok"], f"case {idx} should keep status ok=True")
                self.assertEqual(st["worktreeMode"], "off", f"case {idx}")
                self.assertIsNone(st["worktreeRoot"], f"case {idx}")
                self.assertTrue(st.get("worktreeError"), f"case {idx}")

            # Linked worktree (.git file) fails closed when git-common-dir cannot be resolved
            linked = t / "linked_wt"
            _write(linked, ".git", "gitdir: /nonexistent/.git/worktrees/linked_wt\n")
            _write(linked, ".github/autopilot.yml", GOV_YML)
            _write(state_dir, "config.json", json.dumps({"worktree": {"mode": "always", "root": str(t / "ext")}}))
            with mock.patch("core.config._git_cmd", return_value=None):
                st_linked = resolve_status(linked, state_dir=state_dir)
                self.assertEqual(st_linked["worktreeMode"], "off")
                self.assertIsNone(st_linked["worktreeRoot"])
                self.assertTrue(st_linked.get("worktreeError"))

    def test_04_linked_worktree_end_to_end_status_hook_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            bare = t / "origin.git"
            subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True, stdin=subprocess.DEVNULL)

            repos_dir = t / "repos"
            repos_dir.mkdir()
            main_repo = repos_dir / "sample-proj"
            main_repo.mkdir()
            _git(main_repo, "init", "-q", "-b", "main")
            _git(main_repo, "config", "user.email", "ci@example.com")
            _git(main_repo, "config", "user.name", "CI Bot")
            _git(main_repo, "remote", "add", "origin", str(bare))
            _write(main_repo, ".github/autopilot.yml", GOV_YML + 'skills:\n  intake: ["kb:ask"]\n')
            _git(main_repo, "add", "-A")
            _git(main_repo, "commit", "-q", "-m", "chore: base")
            _git(main_repo, "push", "-q", "-u", "origin", "main")
            _git(main_repo, "remote", "set-head", "origin", "main")

            ext_root = repos_dir / ".worktrees"
            wt_clean = ext_root / "sample-proj" / "main-check"
            _git(main_repo, "worktree", "add", "--detach", str(wt_clean), "origin/main")
            self.assertTrue((wt_clean / ".git").is_file())

            state_dir = t / "state"
            state_dir.mkdir()
            _write(state_dir, "config.json", json.dumps({"trustedRepos": [str(bare)]}))
            env = self._clean_env(state_dir)

            # In clean linked worktree at origin/main: skillsTrusted=True, worktreeRoot resolves from main repo parent
            p_st = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(wt_clean), "--json"],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=True,
            )
            st = json.loads(p_st.stdout)
            self.assertTrue(st["ok"])
            self.assertTrue(st["skillsTrusted"])
            self.assertEqual(st["skills"]["intake"], ["kb:ask"])
            self.assertEqual(st["worktreeMode"], "on-conflict")
            self.assertEqual(st["worktreeRoot"], str(ext_root.resolve()))

            # Hook emits pure ASCII <=320 bytes in linked worktree
            p_hk = subprocess.run(
                [sys.executable, "-B", str(HOOK_SCRIPT), "--project-dir", str(wt_clean)],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=True,
            )
            ctx = json.loads(p_hk.stdout)["hookSpecificOutput"]["additionalContext"]
            ctx.encode("ascii")
            self.assertLessEqual(len(ctx.encode("ascii")), 320)

            # Feature branch worktree modifying governance falls back to origin/HEAD skills (skillsTrusted=False)
            wt_feat = ext_root / "sample-proj" / "feat-wt-test"
            _git(main_repo, "worktree", "add", "-b", "feat/wt-test", str(wt_feat), "origin/main")
            _write(wt_feat, ".github/autopilot.yml", GOV_YML + 'skills:\n  intake: ["evil-skill"]\n')
            _git(wt_feat, "commit", "-q", "-am", "feat: unmerged skills")
            p_feat = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_CLI), "status", "--repo", str(wt_feat), "--json"],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=True,
            )
            st_feat = json.loads(p_feat.stdout)
            self.assertFalse(st_feat["skillsTrusted"])
            self.assertEqual(st_feat["skills"]["intake"], ["kb:ask"])
            self.assertEqual(st_feat["worktreeRoot"], str(ext_root.resolve()))

            # Verify --dry-run and --execute inside linked worktree
            p_dry = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_CLI), "verify", "--repo", str(wt_feat), "--json"],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=True,
            )
            self.assertTrue(json.loads(p_dry.stdout)["dryRun"])
            self.assertFalse((state_dir / "metrics.jsonl").exists())

            p_exec = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_CLI), "verify", "--repo", str(wt_feat), "--execute", "--json"],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=True,
            )
            self.assertTrue(json.loads(p_exec.stdout)["ok"])
            self.assertTrue((state_dir / "metrics.jsonl").is_file())

    def test_05_rules_agents_md_includes_worktree_discipline_within_limit(self):
        text = RULES_MD.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 25)
        for token in ("原生 worktree", "linked worktree", ".worktrees", "git worktree remove", "solo-release"):
            self.assertIn(token, text)
        for removed in ("worktreeMode", "worktreeRoot"):
            self.assertNotIn(removed, text)


if __name__ == "__main__":
    unittest.main()
