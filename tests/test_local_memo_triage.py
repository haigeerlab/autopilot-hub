"""TDD tests for channel-agnostic local memo triage rules and SessionStart pending memo count."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HOOK_SCRIPT = ROOT / "plugins" / "autopilot" / "hooks" / "session-protocol.py"
RULES_MD = ROOT / "plugins" / "autopilot" / "rules" / "AGENTS.md"
OPS_MD = ROOT / "plugins" / "autopilot" / "references" / "maintainer-ops.md"
SHA_A = "a" * 40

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
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("session_protocol_memo_test", str(HOOK_SCRIPT))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=True,
    )


class LocalMemoTriageTest(unittest.TestCase):
    def test_01_zero_noise_and_pending_memo_count(self):
        mod = _load_hook_module()

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            memos_dir = t / "memos"
            memos_dir.mkdir()
            proj = t / "demo-app"
            _write(proj, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))

            with mock.patch.dict(os.environ, {"AGENT_MEMOS_DIR": str(memos_dir)}):
                baseline = mod.build_session_context(proj)
                self.assertIsNotNone(baseline)
                self.assertNotIn(" | memos:", baseline)

                # Done items and empty checkbox bullets do not trigger output
                _write(
                    memos_dir,
                    "demo-app.md",
                    "# Memos\n- [x] finished item\n- [ ] \n  - detail line\n",
                )
                ctx_zero = mod.build_session_context(proj)
                self.assertEqual(ctx_zero, baseline)

                # Mixed pending/done/body lines count only valid pending items
                _write(
                    memos_dir,
                    "demo-app.md",
                    (
                        "# Memos\n"
                        "- [ ] [高] [2026-12-17 | 来源: Codex/A] Fix token refresh race\n"
                        "  - 核实结论：confirmed in auth.ts\n"
                        "- [x] already resolved\n"
                        "  - [ ] nested subtask pending count\n"
                        "- [ ]   \n"
                        "plain text - [ ] not a bullet\n"
                    ),
                )
                ctx_two = mod.build_session_context(proj)
                self.assertIsNotNone(ctx_two)
                ctx_two.encode("ascii")
                self.assertEqual(ctx_two, f"{baseline} | memos: 2")
                self.assertLessEqual(len(ctx_two.encode("ascii")), 320)
                self.assertLessEqual(len(ctx_two.split(" | skills:")[0].encode("ascii")), 220)

    def test_02_relative_path_worktree_and_submodule_resolution(self):
        mod = _load_hook_module()

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            memos_dir = t / "memos"
            memos_dir.mkdir()
            _write(memos_dir, "main-repo.md", "- [ ] pending in main repo\n")
            _write(memos_dir, "wt-rel.md", "- [ ] should not match wt-rel\n- [ ] extra\n")
            _write(memos_dir, "wt-abs.md", "- [ ] should not match wt-abs\n- [ ] extra\n")
            _write(memos_dir, "sub-dir.md", "- [ ] pending in submodule dir\n")

            # Relative Path(".") resolution
            rel_proj = t / "rel-proj"
            _write(rel_proj, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            _write(memos_dir, "rel-proj.md", "- [ ] item 1\n- [ ] item 2\n- [ ] item 3\n")
            old_cwd = os.getcwd()
            try:
                os.chdir(rel_proj)
                with mock.patch.dict(os.environ, {"AGENT_MEMOS_DIR": str(memos_dir)}):
                    ctx_rel_cwd = mod.build_session_context(Path("."))
                    self.assertIsNotNone(ctx_rel_cwd)
                    self.assertTrue(ctx_rel_cwd.endswith(" | memos: 3"))
            finally:
                os.chdir(old_cwd)

            # Linked worktree with relative gitdir
            main_git = t / "main-repo" / ".git" / "worktrees" / "wt-rel"
            main_git.mkdir(parents=True)
            wt_rel = t / "worktrees" / "wt-rel"
            _write(wt_rel, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            _write(wt_rel, ".git", "gitdir: ../../main-repo/.git/worktrees/wt-rel\n")

            # Linked worktree with absolute gitdir
            wt_abs = t / "worktrees" / "wt-abs"
            (t / "main-repo" / ".git" / "worktrees" / "wt-abs").mkdir(parents=True)
            _write(wt_abs, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            _write(wt_abs, ".git", f"gitdir: {t / 'main-repo' / '.git' / 'worktrees' / 'wt-abs'}\n")

            # Submodule .git file must NOT misresolve parent repo name
            sub_dir = t / "outer" / "sub-dir"
            (t / "outer" / ".git" / "modules" / "sub-dir").mkdir(parents=True)
            _write(sub_dir, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            _write(sub_dir, ".git", "gitdir: ../.git/modules/sub-dir\n")

            with mock.patch.dict(os.environ, {"AGENT_MEMOS_DIR": str(memos_dir)}):
                self.assertTrue(mod.build_session_context(wt_rel).endswith(" | memos: 1"))
                self.assertTrue(mod.build_session_context(wt_abs).endswith(" | memos: 1"))
                self.assertTrue(mod.build_session_context(sub_dir).endswith(" | memos: 1"))

    def test_03_security_guards_and_fail_open(self):
        mod = _load_hook_module()

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            memos_dir = t / "memos"
            memos_dir.mkdir()
            outside = t / "outside.md"
            outside.write_text("- [ ] secret outside\n", encoding="utf-8")

            # 1) Valid symlink memo file -> ignored
            proj_sym = t / "proj-sym"
            _write(proj_sym, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            (memos_dir / "proj-sym.md").symlink_to(outside)

            # 2) Broken symlink memo file -> ignored
            proj_broken = t / "proj-broken"
            _write(proj_broken, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            (memos_dir / "proj-broken.md").symlink_to(t / "missing.md")

            # 3) Symlink .git -> do not follow as worktree, fall back to dir name
            wt_sym_git = t / "wt-sym-git"
            _write(wt_sym_git, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            fake_git_file = t / "fake-git"
            fake_git_file.write_text(f"gitdir: {t / 'main-repo' / '.git' / 'worktrees' / 'x'}\n", encoding="utf-8")
            (wt_sym_git / ".git").symlink_to(fake_git_file)
            _write(memos_dir, "main-repo.md", "- [ ] should not read via symlink .git\n")

            # 4) >64 KiB memo file -> only reads first 65536 bytes without crashing
            proj_big = t / "proj-big"
            _write(proj_big, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            big_content = "- [ ] head item\n" + ("x" * 70000) + "\n- [ ] tail item beyond 64k\n"
            _write(memos_dir, "proj-big.md", big_content)

            with mock.patch.dict(os.environ, {"AGENT_MEMOS_DIR": str(memos_dir)}):
                self.assertNotIn("memos:", mod.build_session_context(proj_sym))
                self.assertNotIn("memos:", mod.build_session_context(proj_broken))
                self.assertNotIn("memos:", mod.build_session_context(wt_sym_git))
                self.assertTrue(mod.build_session_context(proj_big).endswith(" | memos: 1"))

            # 5) Missing / unreadable AGENT_MEMOS_DIR -> fail-open
            with mock.patch.dict(os.environ, {"AGENT_MEMOS_DIR": str(t / "nonexistent-memos")}):
                self.assertNotIn("memos:", mod.build_session_context(proj_big))

            with mock.patch.object(Path, "home", side_effect=RuntimeError("no home")):
                with mock.patch.dict(
                    os.environ,
                    {"AUTOPILOT_STATE_DIR": str(t / "state"), "AGENT_MEMOS_DIR": ""},
                ):
                    self.assertNotIn("memos:", mod.build_session_context(proj_big))

            with mock.patch.dict(os.environ, {"AGENT_MEMOS_DIR": "~nonexistent_user_for_memo_test"}):
                self.assertEqual(mod._count_pending_memos(proj_big), 0)
                self.assertNotIn("memos:", mod.build_session_context(proj_big))

            with mock.patch.object(Path, "open", side_effect=PermissionError("denied")):
                with mock.patch.dict(os.environ, {"AGENT_MEMOS_DIR": str(memos_dir)}):
                    self.assertEqual(mod._count_pending_memos(proj_big), 0)

    def test_04_320b_degradation_drops_memos_before_flattening_skills(self):
        mod = _load_hook_module()

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            bare = t / "origin.git"
            subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True, stdin=subprocess.DEVNULL)
            work = t / "work"
            work.mkdir()
            _git(work, "init", "-q", "-b", "main")
            _git(work, "config", "user.email", "ci@example.com")
            _git(work, "config", "user.name", "CI Bot")
            _git(work, "remote", "add", "origin", str(bare))

            state_dir = t / "state"
            state_dir.mkdir()
            _write(state_dir, "config.json", json.dumps({"trustedRepos": [str(bare)]}))

            memos_dir = t / "memos"
            memos_dir.mkdir()
            _write(memos_dir, "work.md", "- [ ] pending 1\n- [ ] pending 2\n")

            # Construct skills so prefix + skills + gates is in 310..318B, and adding " | memos: 2" exceeds 320B
            probe_yml = (
                "version: 1\nenabled: true\nprofile: lite\nforge: github\ntemplate: service\n"
                "takeover:\n  design: reviewer\n  merge: auto\n  release: auto-confirm\n"
                "t4_policy:\n  mode: anti-mistake\n  allowed_approvers: []\n"
                "release:\n  mode: none\n  driver: custom\n"
                "skills:\n"
                "  intake: [\"skill-alpha\"]\n"
            )
            _write(work, ".github/autopilot.yml", probe_yml)
            _write(work, "CONSTRAINTS.md", "# c\n")
            _git(work, "add", "-A")
            _git(work, "commit", "-q", "-m", "chore: probe")
            _git(work, "push", "-q", "-u", "origin", "main")
            _git(work, "remote", "set-head", "origin", "main")

            with mock.patch.dict(
                os.environ,
                {"AUTOPILOT_STATE_DIR": str(state_dir), "AGENT_MEMOS_DIR": str(memos_dir)},
            ):
                base_no_memo = mod.build_session_context(work)
                # Adjust skill name length so prefix + skills + gates is 314B (fits 320B, but + " | memos: 2" = 325B > 320B)
                # Wait: compute exact delta without memos
                with mock.patch.dict(os.environ, {"AGENT_MEMOS_DIR": str(t / "empty-memos")}):
                    no_memo_ctx = mod.build_session_context(work)
                pad_len = 314 - len(no_memo_ctx.encode("ascii"))
                self.assertGreater(pad_len, 0)
                exact_skill = "skill-alpha-" + ("x" * (pad_len - 1))
                exact_yml = probe_yml.replace("skill-alpha", exact_skill)
                _write(work, ".github/autopilot.yml", exact_yml)
                _git(work, "commit", "-am", "chore: exact 314B")
                _git(work, "push", "-q")

                with mock.patch.dict(os.environ, {"AGENT_MEMOS_DIR": str(t / "empty-memos")}):
                    ctx_314 = mod.build_session_context(work)
                self.assertEqual(len(ctx_314.encode("ascii")), 314)

                # Must drop memos rather than flattening full skills to fallback
                ctx_drop_memo = mod.build_session_context(work)
                self.assertEqual(ctx_drop_memo, ctx_314)
                self.assertIn(exact_skill, ctx_drop_memo)
                self.assertIn(" | gates: CONSTRAINTS.md", ctx_drop_memo)
                self.assertNotIn("memos:", ctx_drop_memo)

                # Heavy skills overflow -> falls back to SKILLS_OVERFLOW_FALLBACK while keeping gates + memos
                heavy_skills = {
                    slot: [f"{slot[0]}{i}-" + ("a._:-" * 9) for i in range(3)]
                    for slot in ("intake", "plan_heavy", "verify_review", "deliver_report", "retrospect")
                }
                heavy_yml = (
                    "version: 1\nenabled: true\nprofile: managed\nforge: github\ntemplate: frontend\n"
                    "takeover:\n  design: reviewer\n  merge: auto\n  release: auto-confirm\n"
                    "t4_policy:\n  mode: strict-separation\n  allowed_approvers: [alice]\n"
                    "release:\n  mode: solo\n  driver: custom\n"
                    "skills:\n"
                    + "".join(f"  {k}: {json.dumps(v)}\n" for k, v in heavy_skills.items())
                )
                _write(work, ".github/autopilot.yml", heavy_yml)
                _git(work, "commit", "-am", "chore: heavy")
                _git(work, "push", "-q")

                ctx_heavy = mod.build_session_context(work)
                self.assertLessEqual(len(ctx_heavy.encode("ascii")), 320)
                self.assertIn(mod.SKILLS_OVERFLOW_FALLBACK, ctx_heavy)
                self.assertIn(" | gates: CONSTRAINTS.md", ctx_heavy)
                self.assertIn(" | memos: 2", ctx_heavy)

                # Tighter cap drops memos first (keeps fb + gates), then drops gates (keeps fb)
                fb_gates_len = len(ctx_heavy.replace(" | memos: 2", "").encode("ascii"))
                with mock.patch.object(mod, "TOTAL_CONTEXT_MAX_BYTES", fb_gates_len):
                    ctx_tight1 = mod.build_session_context(work)
                self.assertIn(" | gates: CONSTRAINTS.md", ctx_tight1)
                self.assertNotIn("memos:", ctx_tight1)

                with mock.patch.object(mod, "TOTAL_CONTEXT_MAX_BYTES", fb_gates_len - 5):
                    ctx_tight2 = mod.build_session_context(work)
                self.assertIn(mod.SKILLS_OVERFLOW_FALLBACK, ctx_tight2)
                self.assertNotIn("gates:", ctx_tight2)
                self.assertNotIn("memos:", ctx_tight2)

    def test_05_rules_ops_docs_and_host_symmetry_contracts(self):
        from rules import host_symmetry

        rules_text = RULES_MD.read_text(encoding="utf-8")
        self.assertLessEqual(len(rules_text.splitlines()), 25)
        for token in (
            "来活分诊",
            "~/.agent-memos/",
            "待拍板备忘",
            "仅限本地对话",
            "references/maintainer-ops.md",
        ):
            self.assertIn(token, rules_text)

        ops_text = OPS_MD.read_text(encoding="utf-8")
        for token in (
            "来活分诊与本机备忘录",
            "AGENT_MEMOS_DIR",
            "worktree",
            "核实结论",
            "待拍板备忘",
            "Claude",
            "Codex",
            "AGY",
            "沙箱",
            "降级",
        ):
            self.assertIn(token, ops_text)

        self.assertEqual(host_symmetry.check(str(ROOT)), [])


if __name__ == "__main__":
    unittest.main()
