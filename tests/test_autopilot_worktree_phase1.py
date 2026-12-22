"""Tests for Worktree isolation Phase 1 (`rules/AGENTS.md` and linked worktrees)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest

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
            env = self._clean_env(state_dir)

            # In clean linked worktree: status succeeds without retired D10/D12 fields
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
            self.assertNotIn("skills", st)
            self.assertNotIn("skillsTrusted", st)
            self.assertNotIn("worktreeMode", st)
            self.assertNotIn("worktreeRoot", st)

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
            self.assertNotIn("skills:", ctx)

            # Verify --dry-run and --execute inside linked worktree (metrics.jsonl retired)
            wt_feat = ext_root / "sample-proj" / "feat-wt-test"
            _git(main_repo, "worktree", "add", "-b", "feat/wt-test", str(wt_feat), "origin/main")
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
            self.assertFalse((state_dir / "metrics.jsonl").exists())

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
