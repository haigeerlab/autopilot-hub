"""TDD tests for Shift-Left Design Gate (`CONSTRAINTS.md`, SessionStart, init seeds, and 3 new lint rules)."""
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
PLUGIN_CLI = ROOT / "plugins" / "autopilot" / "scripts" / "cli.py"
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

VALID_CONSTRAINTS = """# 项目自治约束（CONSTRAINTS）

## 硬红线（MUST NOT）

- 公开仓严禁提交本机路径、用户名或明文密钥。
- 严禁绕过双门禁直接强推 main。

## 预算与权衡线（PREFER）

- 单仓约束清单严格控制 <= 15 条且 <= 40 行。
"""


def _write(root: Path, rel: str, content: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("session_protocol_sldg_test", str(HOOK_SCRIPT))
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


def _write_three_manifests(root: Path, plugin: str, *, name: str | None = None, version: str = "0.1.0") -> None:
    pname = name or plugin
    for host in (".claude-plugin", ".codex-plugin", ".antigravity-plugin"):
        _write(root, f"plugins/{plugin}/{host}/plugin.json", json.dumps({"name": pname, "version": version}))


class ShiftLeftDesignGateTest(unittest.TestCase):
    def _clean_env(self, state_dir: Path) -> dict[str, str]:
        env = dict(os.environ)
        env["AUTOPILOT_STATE_DIR"] = str(state_dir)
        env["AGENT_MEMOS_DIR"] = str(state_dir / "memos")
        return env

    def test_01_resolve_status_constraints_file_across_states_and_symlink_guard(self):
        from core.config import resolve_status

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            state_dir = t / "state"
            state_dir.mkdir()

            # 1) unconfigured: absent vs present
            r_unconf = t / "unconf"
            r_unconf.mkdir()
            self.assertIsNone(resolve_status(r_unconf, state_dir=state_dir)["constraintsFile"])
            _write(r_unconf, "CONSTRAINTS.md", VALID_CONSTRAINTS)
            self.assertEqual(resolve_status(r_unconf, state_dir=state_dir)["constraintsFile"], "CONSTRAINTS.md")

            # 2) active, disabled, governance-invalid, legacyCompat
            r_active = t / "active"
            _write(r_active, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            self.assertIsNone(resolve_status(r_active, state_dir=state_dir)["constraintsFile"])
            _write(r_active, "CONSTRAINTS.md", VALID_CONSTRAINTS)
            self.assertEqual(resolve_status(r_active, state_dir=state_dir)["constraintsFile"], "CONSTRAINTS.md")

            r_dis = t / "disabled"
            _write(r_dis, ".github/autopilot.yml", BASE_GOV_YML.format(template="service").replace("enabled: true", "enabled: false"))
            _write(r_dis, "CONSTRAINTS.md", VALID_CONSTRAINTS)
            self.assertEqual(resolve_status(r_dis, state_dir=state_dir)["constraintsFile"], "CONSTRAINTS.md")

            r_bad = t / "invalid"
            _write(r_bad, ".github/autopilot.yml", "version: 1\nunknown_field: 1\n")
            _write(r_bad, "CONSTRAINTS.md", VALID_CONSTRAINTS)
            self.assertEqual(resolve_status(r_bad, state_dir=state_dir)["constraintsFile"], "CONSTRAINTS.md")

            r_leg = t / "legacy"
            _write(r_leg, ".github/autopr/risk-tiers.yml", "extends: plugin\n")
            _write(r_leg, "CONSTRAINTS.md", VALID_CONSTRAINTS)
            self.assertEqual(resolve_status(r_leg, state_dir=state_dir)["constraintsFile"], "CONSTRAINTS.md")

            # 3) Security guard: directory or symlink (valid or broken) -> must return None
            r_dir = t / "dir_case"
            (r_dir / "CONSTRAINTS.md").mkdir(parents=True)
            self.assertIsNone(resolve_status(r_dir, state_dir=state_dir)["constraintsFile"])

            outside = t / "outside.md"
            outside.write_text(VALID_CONSTRAINTS, encoding="utf-8")
            r_sym = t / "sym_case"
            r_sym.mkdir()
            (r_sym / "CONSTRAINTS.md").symlink_to(outside)
            self.assertIsNone(resolve_status(r_sym, state_dir=state_dir)["constraintsFile"])

            r_broken = t / "broken_sym"
            r_broken.mkdir()
            (r_broken / "CONSTRAINTS.md").symlink_to(t / "does_not_exist.md")
            self.assertIsNone(resolve_status(r_broken, state_dir=state_dir)["constraintsFile"])

    def test_02_session_start_constraints_pointer_and_320b_ascii_bounds(self):
        mod = _load_hook_module()

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            # Without CONSTRAINTS.md -> no gates pointer
            r_no = t / "no_c"
            _write(r_no, ".github/autopilot.yml", BASE_GOV_YML.format(template="service"))
            ctx_no = mod.build_session_context(r_no)
            self.assertIsNotNone(ctx_no)
            self.assertNotIn("gates: CONSTRAINTS.md", ctx_no)

            # With CONSTRAINTS.md -> appends gates pointer without inflating prefix > 220B
            _write(r_no, "CONSTRAINTS.md", VALID_CONSTRAINTS)
            ctx_yes = mod.build_session_context(r_no)
            self.assertIsNotNone(ctx_yes)
            ctx_yes.encode("ascii")
            self.assertIn(" | gates: CONSTRAINTS.md", ctx_yes)
            self.assertLessEqual(len(ctx_yes.encode("ascii")), 320)
            self.assertLessEqual(len(ctx_yes.split(" | gates:")[0].encode("ascii")), 220)

            # Longest metadata + legacy skills + CONSTRAINTS.md -> ignores skills, stays <= 320B with gates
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
            _write(work, "CONSTRAINTS.md", VALID_CONSTRAINTS)
            _git(work, "add", "-A")
            _git(work, "commit", "-q", "-m", "chore: max config")
            _git(work, "push", "-q", "-u", "origin", "main")
            _git(work, "remote", "set-head", "origin", "main")

            proc = subprocess.run(
                [sys.executable, "-B", str(HOOK_SCRIPT), "--project-dir", str(work)],
                capture_output=True,
                text=True,
                env=self._clean_env(state_dir),
                stdin=subprocess.DEVNULL,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ctx_max = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            ctx_max.encode("ascii")
            self.assertLessEqual(len(ctx_max.encode("ascii")), 320)
            self.assertLessEqual(len(ctx_max.split(" | gates:")[0].encode("ascii")), 220)
            self.assertNotIn("skills:", ctx_max)
            self.assertIn(" | gates: CONSTRAINTS.md", ctx_max)

            # Deterministic degradation drops gates when prefix + gates exceeds cap
            prefix_len = len(ctx_max.split(" | gates:")[0].encode("ascii"))
            with mock.patch.dict(os.environ, {"AUTOPILOT_STATE_DIR": str(state_dir)}):
                with mock.patch.object(mod, "TOTAL_CONTEXT_MAX_BYTES", prefix_len + 5):
                    ctx_fb2 = mod.build_session_context(work)
            self.assertIsNotNone(ctx_fb2)
            ctx_fb2.encode("ascii")
            self.assertLessEqual(len(ctx_fb2.encode("ascii")), prefix_len + 5)
            self.assertIn("rules: read ${PLUGIN_ROOT}/rules/AGENTS.md", ctx_fb2)
            self.assertNotIn(" | gates: CONSTRAINTS.md", ctx_fb2)

    def test_03_init_seeds_constraints_and_never_overwrites_existing(self):
        from core.lifecycle import lifecycle_init
        from rules import constraints_budget as cb

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()

            # Default with_constraints=False does not create CONSTRAINTS.md
            r_def = t / "default"
            r_def.mkdir()
            res_def = lifecycle_init(r_def, forge="github", template="service", hub_sha=SHA_A)
            self.assertNotIn("CONSTRAINTS.md", res_def["written"])
            self.assertFalse((r_def / "CONSTRAINTS.md").exists())

            # with_constraints=True writes valid template seed for each template
            for tpl in ("plugin", "frontend", "service"):
                r_tpl = t / f"tpl_{tpl}"
                r_tpl.mkdir()
                if tpl == "plugin":
                    _write_three_manifests(r_tpl, "sample")
                res_tpl = lifecycle_init(r_tpl, forge="github", template=tpl, hub_sha=SHA_A, with_constraints=True)
                self.assertIn("CONSTRAINTS.md", res_tpl["written"])
                self.assertTrue((r_tpl / "CONSTRAINTS.md").is_file())
                self.assertEqual(cb.check(str(r_tpl)), [], f"seed for {tpl} failed constraints_budget")

            # Existing CONSTRAINTS.md must NEVER be overwritten even with force=True
            r_keep = t / "keep"
            r_keep.mkdir()
            custom_text = "# Custom\n\n## 硬红线（MUST NOT）\n- keep me\n\n## 权衡线（PREFER）\n- keep pref\n"
            _write(r_keep, "CONSTRAINTS.md", custom_text)
            res_keep = lifecycle_init(
                r_keep, forge="github", template="service", hub_sha=SHA_A, force=True, with_constraints=True
            )
            self.assertNotIn("CONSTRAINTS.md", res_keep["written"])
            self.assertEqual((r_keep / "CONSTRAINTS.md").read_text(encoding="utf-8"), custom_text)

            # Existing symlink CONSTRAINTS.md must also not be overwritten
            r_sym = t / "keep_sym"
            r_sym.mkdir()
            (r_sym / "CONSTRAINTS.md").symlink_to(t / "missing_target.md")
            res_sym = lifecycle_init(
                r_sym, forge="github", template="service", hub_sha=SHA_A, force=True, with_constraints=True
            )
            self.assertNotIn("CONSTRAINTS.md", res_sym["written"])
            self.assertTrue((r_sym / "CONSTRAINTS.md").is_symlink())

            # CLI --with-constraints works end to end
            r_cli = t / "cli_case"
            r_cli.mkdir()
            p = subprocess.run(
                [
                    sys.executable, "-B", str(PLUGIN_CLI), "init",
                    "--repo", str(r_cli), "--template", "frontend", "--hub-sha", SHA_A,
                    "--with-constraints", "--confirm", "--json",
                ],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("CONSTRAINTS.md", json.loads(p.stdout)["written"])
            self.assertEqual(cb.check(str(r_cli)), [])

    def test_04_rule_constraints_budget_pass_fail_and_real_repo(self):
        from rules import constraints_budget as cb

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            # Absent -> pass
            r0 = t / "empty"
            r0.mkdir()
            self.assertEqual(cb.check(str(r0)), [])

            # Valid -> pass
            r1 = t / "valid"
            _write(r1, "CONSTRAINTS.md", VALID_CONSTRAINTS)
            self.assertEqual(cb.check(str(r1)), [])

            # > 40 lines -> fail
            r2 = t / "too_long"
            _write(r2, "CONSTRAINTS.md", VALID_CONSTRAINTS + ("\n" * 35))
            self.assertTrue(any("40" in e for e in cb.check(str(r2))))

            # > 15 list items -> fail
            r3 = t / "too_many"
            items = "\n".join(f"- item {i}" for i in range(16))
            _write(r3, "CONSTRAINTS.md", f"## 硬红线（MUST NOT）\n{items}\n\n## 权衡线（PREFER）\n")
            self.assertTrue(any("15" in e for e in cb.check(str(r3))))

            # Missing MUST NOT or PREFER markers -> fail
            r4 = t / "no_tiers"
            _write(r4, "CONSTRAINTS.md", "# Notes\n- just a note\n")
            errs4 = cb.check(str(r4))
            self.assertGreaterEqual(len(errs4), 2)

            # Symlink -> fail
            r5 = t / "sym"
            r5.mkdir()
            (r5 / "CONSTRAINTS.md").symlink_to(r1 / "CONSTRAINTS.md")
            self.assertTrue(cb.check(str(r5)))

        # Real hub repo benchmark CONSTRAINTS.md passes
        self.assertTrue((ROOT / "CONSTRAINTS.md").is_file())
        self.assertEqual(cb.check(str(ROOT)), [])
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "rules" / "constraints_budget.py"), "--repo", str(ROOT)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_05_rule_skill_budget_pass_fail_and_real_repo(self):
        from rules import skill_budget as sb

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            r = t / "repo"
            for idx in range(1, 5):
                _write(r, f"plugins/demo/skills/s{idx}/SKILL.md", f"---\nname: s{idx}\ndescription: ok\n---\n")
            # Non-skill files inside skills/ must not be counted
            _write(r, "plugins/demo/skills/README.md", "notes\n")
            self.assertEqual(sb.check(str(r), max_skills=4), [])

            _write(r, "plugins/demo/skills/s5/SKILL.md", "---\nname: s5\ndescription: extra\n---\n")
            errs = sb.check(str(r), max_skills=4)
            self.assertEqual(len(errs), 1)
            self.assertIn("demo", errs[0])
            self.assertEqual(sb.check(str(r), max_skills=5), [])

            proc_fail = subprocess.run(
                [sys.executable, "-B", str(ROOT / "rules" / "skill_budget.py"), "--repo", str(r)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_fail.returncode, 1)

            proc_bad = subprocess.run(
                [sys.executable, "-B", str(ROOT / "rules" / "skill_budget.py"), "--repo", str(r), "--max-skills", "0"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, 2)

        self.assertEqual(sb.check(str(ROOT)), [])

    def test_06_rule_host_symmetry_manifests_and_tool_tokens(self):
        from rules import host_symmetry as hs

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()

            # 1) Complete 3 manifests -> pass
            r_ok = t / "ok"
            _write_three_manifests(r_ok, "demo")
            self.assertEqual(hs.check(str(r_ok)), [])

            # 2) Missing codex manifest -> fail
            r_miss = t / "miss"
            _write(r_miss, "plugins/demo/.claude-plugin/plugin.json", '{"name": "demo", "version": "0.1.0"}')
            _write(r_miss, "plugins/demo/.antigravity-plugin/plugin.json", '{"name": "demo", "version": "0.1.0"}')
            self.assertTrue(any(".codex-plugin/plugin.json" in e for e in hs.check(str(r_miss))))

            # 3) Version mismatch -> fail
            r_ver = t / "ver"
            _write_three_manifests(r_ver, "demo", version="0.1.0")
            _write(r_ver, "plugins/demo/.codex-plugin/plugin.json", '{"name": "demo", "version": "0.2.0"}')
            self.assertTrue(any("版本" in e for e in hs.check(str(r_ver))))

            # 4) --changed-files skips untouched plugin manifests
            self.assertEqual(hs.check(str(r_miss), changed=["README.md"]), [])
            self.assertTrue(hs.check(str(r_miss), changed=["plugins/demo/scripts/cli.py"]))

            # 4b) --changed-files scopes version/problem checks to touched plugins unless marketplace/full
            r_multi = t / "multi"
            _write_three_manifests(r_multi, "alpha", version="0.1.0")
            _write_three_manifests(r_multi, "beta", version="0.1.0")
            _write(r_multi, "plugins/beta/.codex-plugin/plugin.json", '{"name": "beta", "version": "0.2.0"}')
            _write(r_multi, "plugins/gamma/.codex-plugin/plugin.json", "{bad")
            self.assertEqual(hs.check(str(r_multi), changed=["plugins/alpha/scripts/cli.py"]), [])
            errs_beta = hs.check(str(r_multi), changed=["plugins/beta/scripts/cli.py"])
            self.assertTrue(any("beta" in e and "版本" in e for e in errs_beta), errs_beta)
            self.assertFalse(any("gamma" in e for e in errs_beta), errs_beta)
            errs_mkt = hs.check(str(r_multi), changed=[".claude-plugin/marketplace.json"])
            self.assertTrue(any("beta" in e for e in errs_mkt), errs_mkt)
            self.assertTrue(any("gamma" in e for e in errs_mkt), errs_mkt)
            errs_full = hs.check(str(r_multi))
            self.assertTrue(any("beta" in e for e in errs_full), errs_full)
            self.assertTrue(any("gamma" in e for e in errs_full), errs_full)

            # 5) Host-specific backticked tool token without multi-host routing + degradation -> fail
            r_tok_bad = t / "tok_bad"
            _write_three_manifests(r_tok_bad, "demo")
            _write(r_tok_bad, "plugins/demo/rules/AGENTS.md", "Use `schedule` after opening a PR.\n")
            self.assertTrue(any("schedule" in e for e in hs.check(str(r_tok_bad))))

            # 6) Multi-host routing + degradation present -> pass
            _write(
                r_tok_bad,
                "plugins/demo/rules/AGENTS.md",
                "AGY 用 `schedule` / Claude 用 `CronCreate`，Codex 无会话内定时器须明示降级。\n",
            )
            self.assertEqual(hs.check(str(r_tok_bad)), [])

            # 7) docs/, CONSTRAINTS.md, and plain prose word `schedule` without backticks -> no false positive
            _write(r_tok_bad, "docs/guide.md", "Run `schedule` tool.\n")
            _write(r_tok_bad, "CONSTRAINTS.md", "Never invent `schedule` wrapper.\n")
            _write(r_tok_bad, "plugins/demo/skills/ops/SKILL.md", "---\nname: ops\ndescription: ok\n---\nOn schedule.\n")
            self.assertEqual(hs.check(str(r_tok_bad)), [])

        self.assertEqual(hs.check(str(ROOT)), [])

    def test_07_docs_and_runtime_parity(self):
        rules_text = RULES_MD.read_text(encoding="utf-8")
        self.assertLessEqual(len(rules_text.splitlines()), 25)
        for token in (
            "CONSTRAINTS.md",
            "反方审视",
            "interview-me",
            "references/maintainer-ops.md",
            "知识与规则回流",
            "kb:ask",
            "kb:save",
            "auto_save",
            "kb.py save auto",
            "静默",
            "禁止自动",
            "仅限本地对话",
            "调试熔断",
            "连修 2 次失败",
            "底层前提",
            "提交前去油",
            "复核本次 Diff",
            "严禁借去油删减",
        ):
            self.assertIn(token, rules_text)

        ops_text = OPS_MD.read_text(encoding="utf-8")
        for token in (
            "设计期提前止损",
            "CONSTRAINTS.md",
            "MUST NOT",
            "PREFER",
            "反方审视",
            "30 秒",
            "一进一出",
            "4.4",
            "知识与规则回流",
            "默认",
            "双向",
            "仅限本地对话",
            "严禁写入",
            "未自动",
            "kb:ask",
            "kb:save",
            "auto_save",
            "kb.py save auto",
            "静默",
            "禁止 AI 自动修改 `CONSTRAINTS.md`",
            "出栈",
            "有干货态",
            "干净默认态",
            "KB 联动",
            "调试二连败熔断",
            "提交前去油",
            "Deslop",
            "最小只读验证",
            "孤儿包装抽象",
            "正常业务防御",
            "重跑对应校验",
        ):
            self.assertIn(token, ops_text)

        rt = ROOT / "plugins" / "autopilot" / "runtime"
        for rel in (
            "core/config.py",
            "core/lifecycle.py",
            "adapters/project/plugin.py",
            "adapters/project/frontend.py",
            "adapters/project/service.py",
        ):
            self.assertEqual((rt / rel).read_bytes(), (ROOT / rel).read_bytes(), f"runtime drift: {rel}")

    def test_08_maintainer_ops_t4_approve_format(self):
        ops_text = OPS_MD.read_text(encoding="utf-8")
        for token in (
            "ACTION_REQUIRED",
            "baseRefName,headRefOid",
            "/t4-approve <baseRefName>:<headRefOid[:12]>",
            "headRefName",
            "7 位短 SHA",
        ):
            self.assertIn(token, ops_text)

    def test_t4_stop_must_reach_the_independent_executor(self):
        ops = OPS_MD.read_text(encoding="utf-8")
        self.assertRegex(ops, r"停点.*ignore_labels.*hold.*回读.*无法确认.*停止")

    def test_t4_authority_is_scoped_to_the_executor_and_action(self):
        rules = RULES_MD.read_text(encoding="utf-8")
        ops = OPS_MD.read_text(encoding="utf-8")
        self.assertNotIn("T4 停在人工确认", rules)
        self.assertRegex(rules, r"T4.*默认人工逐单.*停点优先.*严禁挂载 `auto-merge`")
        self.assertIn("低风险且 `merge: auto`", rules)
        self.assertRegex(ops, r"strict-separation.*白名单非作者.*APPROVED.*不得代评")
        self.assertRegex(ops, r"t4_guard_pending.*auto_on_arch_pass.*异厂商终检")
        self.assertRegex(ops, r"manual_merge_ready.*独立授权.*--match-head-commit.*发版.*人工")

    def test_final_review_requires_verified_author_and_full_report(self):
        rules = RULES_MD.read_text(encoding="utf-8")
        ops = OPS_MD.read_text(encoding="utf-8")
        self.assertNotIn("--author-host <当前宿主>", rules)
        self.assertIn("delegate:review --author-host <主开发宿主>", rules)
        self.assertRegex(rules, r"里程碑.*MS-Final.*治理.*T4 自动代评.*强制异厂商")
        self.assertRegex(ops, r"report_path.*reviewer\.same_vendor.*false")
        self.assertRegex(ops, r"未验证.*不得自动代评")


if __name__ == "__main__":
    unittest.main()
