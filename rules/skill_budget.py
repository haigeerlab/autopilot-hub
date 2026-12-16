"""Exposed skill count budget gate for plugins/*/skills/*/SKILL.md.

Stdlib only; Python 3.9+ compatible. Exit codes: 0 pass, 1 violation, 2 bad input.

    python3 -B rules/skill_budget.py --repo <checkout> [--max-skills 4] [--out-md out.md]
"""
from __future__ import annotations

import argparse
import os
import sys

RULE = "skill-budget"
DEFAULT_MAX_SKILLS = 4
SKIP_DIRS = {".git", ".claude", ".hub", "node_modules", ".venv", "venv", "__pycache__"}


def check(root: str, *, max_skills: int = DEFAULT_MAX_SKILLS) -> list[str]:
    """Check each plugin's exposed `skills/*/SKILL.md` count against `max_skills`."""
    plugins_dir = os.path.join(root, "plugins")
    if not os.path.isdir(plugins_dir):
        return []

    errors: list[str] = []
    for plugin_name in sorted(os.listdir(plugins_dir)):
        if plugin_name in SKIP_DIRS:
            continue
        pdir = os.path.join(plugins_dir, plugin_name)
        if not os.path.isdir(pdir):
            continue
        skills_dir = os.path.join(pdir, "skills")
        if not os.path.isdir(skills_dir):
            continue
        exposed = [
            skill_name
            for skill_name in sorted(os.listdir(skills_dir))
            if skill_name not in SKIP_DIRS
            and os.path.isdir(os.path.join(skills_dir, skill_name))
            and os.path.isfile(os.path.join(skills_dir, skill_name, "SKILL.md"))
        ]
        if len(exposed) > max_skills:
            errors.append(
                f"插件 {plugin_name} 常驻暴露 Skill 数为 {len(exposed)}（上限 {max_skills}）：{', '.join(exposed)}"
            )
    return errors


def render(errors: list[str]) -> str:
    if not errors:
        return f"{RULE}: 通过"
    return "\n".join(
        [f"{RULE}: {len(errors)} 个问题"]
        + [f"- {err}" for err in errors]
        + [
            "为什么：常驻暴露过多 Skill 会持续膨胀三宿主启动上下文并升高误触发率。",
            "改成：将低频能力下沉至 references/ 或收口合并到单一运维 Skill。",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="检查 plugins/*/skills/*/SKILL.md 常驻暴露数量预算")
    p.add_argument("--repo", required=True)
    p.add_argument("--max-skills", type=int, default=DEFAULT_MAX_SKILLS)
    p.add_argument("--out-md")
    a = p.parse_args(argv)

    if not os.path.isdir(a.repo):
        print(f"{RULE}: {a.repo} 不是目录", file=sys.stderr)
        return 2
    if a.max_skills < 1:
        print(f"{RULE}: --max-skills 必须 >= 1", file=sys.stderr)
        return 2

    errors = check(a.repo, max_skills=a.max_skills)
    text = render(errors)
    print(text)
    if a.out_md:
        with open(a.out_md, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
