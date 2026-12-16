"""Budget gate for repository-root CONSTRAINTS.md (<= 40 lines, <= 15 list items, MUST NOT + PREFER).

Stdlib only; Python 3.9+ compatible. Exit codes: 0 pass, 1 violation, 2 bad input.

    python3 -B rules/constraints_budget.py --repo <checkout> [--out-md out.md]
"""
from __future__ import annotations

import argparse
import os
import re
import sys

RULE = "constraints-budget"
CONSTRAINTS_FILE = "CONSTRAINTS.md"
MAX_LINES = 40
MAX_ITEMS = 15

LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+\S")
HARD_LINE_RE = re.compile(r"MUST\s+NOT|硬红线", re.I)
PREFER_LINE_RE = re.compile(r"\bPREFER\b|权衡线|预算", re.I)


def check(root: str) -> list[str]:
    """Validate root CONSTRAINTS.md line count, item count, and tier headings."""
    path = os.path.join(root, CONSTRAINTS_FILE)
    if not os.path.lexists(path):
        return []
    if os.path.islink(path) or not os.path.isfile(path):
        return [f"{CONSTRAINTS_FILE} 必须为普通文件（禁止软链接或目录）"]

    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{CONSTRAINTS_FILE} 读取失败：{exc}"]

    lines = text.splitlines()
    errors: list[str] = []
    if len(lines) > MAX_LINES:
        errors.append(f"{CONSTRAINTS_FILE} 行数 {len(lines)} 超过上限 {MAX_LINES}")

    item_count = sum(1 for line in lines if LIST_ITEM_RE.match(line))
    if item_count > MAX_ITEMS:
        errors.append(f"{CONSTRAINTS_FILE} 约束条目数 {item_count} 超过上限 {MAX_ITEMS}")

    if not HARD_LINE_RE.search(text):
        errors.append(f"{CONSTRAINTS_FILE} 缺少硬红线分段或标记（MUST NOT / 硬红线）")
    if not PREFER_LINE_RE.search(text):
        errors.append(f"{CONSTRAINTS_FILE} 缺少预算/权衡线分段或标记（PREFER / 权衡线）")
    return errors


def render(errors: list[str]) -> str:
    if not errors:
        return f"{RULE}: 通过"
    return "\n".join(
        [f"{RULE}: {len(errors)} 个问题"]
        + [f"- {err}" for err in errors]
        + [
            "为什么：CONSTRAINTS.md 膨胀会稀释核心红线并挤占上下文，缺少分层则无法区分硬拦截与权衡项。",
            "改成：将可机械化条目升级进仓内 Lint 后从本文件出栈，控制在 <= 15 条且 <= 40 行，并保留硬红线与权衡线两档。",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="检查仓库根目录 CONSTRAINTS.md 预算与分层结构")
    p.add_argument("--repo", required=True)
    p.add_argument("--out-md")
    a = p.parse_args(argv)

    if not os.path.isdir(a.repo):
        print(f"{RULE}: {a.repo} 不是目录", file=sys.stderr)
        return 2

    errors = check(a.repo)
    text = render(errors)
    print(text)
    if a.out_md:
        with open(a.out_md, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
