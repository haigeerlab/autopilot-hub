"""Cross-repo true-ratchet line budget and size-ratio check (`hygiene-budget`).

Stdlib only; Python 3.9+ compatible. Exit codes: 0 pass/warn-only, 1 violation, 2 bad input.

CI (read-only base + PR file stats):
    python3 -B rules/hygiene_budget.py --pr-files files.json --base-dir .base [--out-md out.md]

Local repo (--diff ratchet or --all baseline):
    python3 -B rules/hygiene_budget.py --repo <checkout> [--diff | --all] [--warn-only]
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rules.common import load_json

RULE = "hygiene-budget"
DEFAULT_SRC_MAX = 500
DEFAULT_TEST_MAX = 600
MANAGED_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue", ".sh")
SKIP_PARTS = frozenset({
    ".git", ".hub", ".claude", "node_modules", ".venv", "venv",
    "__pycache__", "vendor", "fixtures", "archive", "research", "dist", "build",
})
TEST_DIRS = frozenset({"tests", "test", "__tests__"})


def classify_path(rel_posix: str) -> str | None:
    """Return 'src', 'test', or None for a repo-relative POSIX path."""
    path = Path(rel_posix)
    parts = path.parts
    if not parts or any(part in SKIP_PARTS for part in parts):
        return None
    name = path.name
    if not name.endswith(MANAGED_EXTS):
        return None
    if any(part in TEST_DIRS for part in parts[:-1]):
        return "test"
    if name.startswith(("test_", "test-")) or ".test." in name or ".spec." in name:
        return "test"
    return "src"


def count_text_lines(text: str) -> int:
    return len(text.splitlines()) if text else 0


def count_file_lines(path: Path) -> int:
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        return sum(1 for _ in fh)


def scan_baseline(root: Path) -> tuple[int, int, int, int, list[tuple[str, str, int]]]:
    """Scan all managed files under `root`; returns (src_lines, src_files, test_lines, test_files, entries)."""
    src_lines = src_files = test_lines = test_files = 0
    entries: list[tuple[str, str, int]] = []
    for full in sorted(root.rglob("*")):
        if not full.is_file() or full.is_symlink():
            continue
        rel = full.relative_to(root).as_posix()
        kind = classify_path(rel)
        if not kind:
            continue
        try:
            n = count_file_lines(full)
        except OSError:
            continue
        entries.append((rel, kind, n))
        if kind == "src":
            src_lines += n
            src_files += 1
        else:
            test_lines += n
            test_files += 1
    return src_lines, src_files, test_lines, test_files, entries


def format_stats(src_lines: int, src_files: int, test_lines: int, test_files: int, *, label: str) -> str:
    ratio = f"{(test_lines / src_lines):.2f}x" if src_lines else "n/a"
    return (
        f"体量基线（{label}）：src={src_lines} lines ({src_files} files), "
        f"tests={test_lines} lines ({test_files} files), test/src ratio={ratio}"
    )


def evaluate_ratchet(
    rel: str,
    kind: str,
    before: int | None,
    after: int,
    max_src: int,
    max_test: int,
) -> str | None:
    """Apply true-ratchet check: block new over-limit files and net growth on legacy oversized files."""
    limit = max_src if kind == "src" else max_test
    if before is None:
        return f"{rel}（{kind}）：{after} 行超过上限 {limit} 行" if after > limit else None
    if before <= limit and after > limit:
        return f"{rel}（{kind}）：{after} 行超过上限 {limit} 行（原 {before} 行）"
    if before > limit and after > before:
        return f"{rel}（{kind}）：存量超限文件继续膨胀（{before} -> {after} 行，净增 +{after - before} 行，上限 {limit}）"
    return None


def check_pr_files(
    files: list[dict],
    base_dir: Path,
    max_src: int,
    max_test: int,
) -> tuple[list[str], str]:
    """Check PR changed files against `.base` line counts using true-ratchet rules."""
    src_l, src_f, test_l, test_f, _ = scan_baseline(base_dir)
    stats_line = format_stats(src_l, src_f, test_l, test_f, label="base")
    errors: list[str] = []

    for entry in files:
        if not isinstance(entry, dict):
            raise ValueError("--pr-files 每一项必须是对象")
        status = str(entry.get("status") or "modified")
        if status == "removed":
            continue
        rel = str(entry.get("filename") or "")
        kind = classify_path(rel)
        if not kind:
            continue

        additions = int(entry.get("additions") or 0)
        deletions = int(entry.get("deletions") or 0)
        if status == "added":
            before = 0
            after = additions
        else:
            prev_rel = str(entry.get("previous_filename") or rel)
            old_path = base_dir / prev_rel
            before = count_file_lines(old_path) if old_path.is_file() and not old_path.is_symlink() else 0
            after = max(0, before + additions - deletions)

        msg = evaluate_ratchet(rel, kind, before, after, max_src, max_test)
        if msg:
            errors.append(msg)
    return errors, stats_line


def _git_output(repo: Path, *args: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    return proc.stdout if proc.returncode == 0 else None


def _resolve_base_ref(repo: Path, explicit: str | None) -> str | None:
    for ref in ([explicit] if explicit else ["origin/main", "main"]):
        if _git_output(repo, "rev-parse", "--verify", "--quiet", ref) is not None:
            return ref
    return None


def _collect_repo_diff(repo: Path, explicit_base: str | None) -> tuple[dict[str, str], str | None]:
    """Return ({rel: prev_rel_for_baseline}, merge_base_sha_or_None)."""
    ref = _resolve_base_ref(repo, explicit_base)
    mb_sha: str | None = None
    if ref:
        out = _git_output(repo, "merge-base", "HEAD", ref)
        if out and out.strip():
            mb_sha = out.strip()

    mapping: dict[str, str] = {}
    diff_specs = (
        [("diff", "--name-status", "-M", mb_sha, "HEAD"), ("diff", "--name-status", "-M", "HEAD")]
        if mb_sha
        else [("diff", "--name-status", "-M"), ("diff", "--cached", "--name-status", "-M")]
    )
    for cmd in diff_specs:
        raw = _git_output(repo, *cmd) or ""
        for line in raw.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            code = parts[0]
            if code.startswith("D"):
                continue
            if code.startswith(("R", "C")) and len(parts) >= 3:
                mapping[parts[2]] = parts[1]
            else:
                mapping.setdefault(parts[1], parts[1])

    untracked = _git_output(repo, "ls-files", "--others", "--exclude-standard") or ""
    for rel in untracked.splitlines():
        if rel:
            mapping.setdefault(rel, rel)
    return mapping, mb_sha


def check_repo_diff(repo: Path, base: str | None, max_src: int, max_test: int) -> tuple[list[str], str, bool]:
    """Run true-ratchet check on changed/untracked files under `repo`."""
    mapping, mb_sha = _collect_repo_diff(repo, base)
    errors: list[str] = []
    checked = 0
    for rel in sorted(mapping):
        kind = classify_path(rel)
        full = repo / rel
        if not kind or not full.is_file() or full.is_symlink():
            continue
        checked += 1
        after = count_file_lines(full)
        before = 0
        if mb_sha:
            prev_rel = mapping[rel]
            old_text = _git_output(repo, "show", f"{mb_sha}:{prev_rel}")
            if old_text is not None:
                before = count_text_lines(old_text)
        msg = evaluate_ratchet(rel, kind, before, after, max_src, max_test)
        if msg:
            errors.append(msg)

    if checked == 0:
        return [], "hygiene-budget: 通过（SKIPPED：本次无受管代码改动）", True
    return errors, f"本次检查 {checked} 个受管改动文件", False


def check_repo_all(repo: Path, max_src: int, max_test: int) -> tuple[list[str], str]:
    src_l, src_f, test_l, test_f, entries = scan_baseline(repo)
    stats_line = format_stats(src_l, src_f, test_l, test_f, label="all")
    errors = []
    for rel, kind, n in entries:
        msg = evaluate_ratchet(rel, kind, None, n, max_src, max_test)
        if msg:
            errors.append(msg)
    return errors, stats_line


def render_output(errors: list[str], summary_line: str, *, warn_only: bool, skipped: bool = False) -> str:
    if skipped and not errors:
        return summary_line
    if not errors:
        return f"{RULE}: 通过\n{summary_line}"
    header = f"WARN_ONLY: {RULE} 发现 {len(errors)} 个体量问题" if warn_only else f"{RULE}: {len(errors)} 个问题"
    lines = [header] + [f"- {err}" for err in errors]
    lines.append("为什么：单文件持续膨胀会稀释 AI 上下文精度并诱发复制粘贴式技术债，test/src 失衡说明测试未做表驱动收敛。")
    lines.append("改成：源码拆分为职责单一的小模块（严禁加压制豁免），测试优先用 subTest/表驱动合并同类用例；存量老文件坚持只降不升。")
    lines.append(summary_line)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="检查跨仓代码与测试体量棘轮（hygiene-budget）")
    p.add_argument("--pr-files", help="GitHub PR changed files JSON 路径")
    p.add_argument("--base-dir", help="与 --pr-files 配合使用的 BASE 分支只读目录")
    p.add_argument("--repo", help="本地 Git 仓库根目录")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--diff", action="store_true", help="仅检查相对基线的改动文件（默认）")
    mode.add_argument("--all", action="store_true", help="全量扫描受管文件并输出体量基线")
    p.add_argument("--base", default=None, help="本地 --diff 模式对比基线引用")
    p.add_argument("--warn-only", action="store_true", help="命中超限仅告警，返回退出码 0")
    p.add_argument("--max-src-lines", type=int, default=DEFAULT_SRC_MAX)
    p.add_argument("--max-test-lines", type=int, default=DEFAULT_TEST_MAX)
    p.add_argument("--out-md", help="将输出结果写入 Markdown 文件")
    a = p.parse_args(argv)

    if not a.pr_files and not a.repo:
        print(f"{RULE}: 至少要给 --pr-files 或 --repo 之一", file=sys.stderr)
        return 2
    if a.max_src_lines < 1 or a.max_test_lines < 1:
        print(f"{RULE}: 行数上限必须 >= 1", file=sys.stderr)
        return 2

    skipped = False
    try:
        if a.pr_files:
            if not a.base_dir or not os.path.isdir(a.base_dir):
                print(f"{RULE}: --pr-files 模式需要有效的 --base-dir 目录", file=sys.stderr)
                return 2
            files = load_json(a.pr_files)
            if not isinstance(files, list):
                raise ValueError("--pr-files 必须是 JSON 数组")
            errors, summary_line = check_pr_files(files, Path(a.base_dir), a.max_src_lines, a.max_test_lines)
        else:
            repo = Path(a.repo).resolve()
            if not repo.is_dir():
                print(f"{RULE}: {a.repo} 不是目录", file=sys.stderr)
                return 2
            if a.all:
                errors, summary_line = check_repo_all(repo, a.max_src_lines, a.max_test_lines)
            else:
                errors, summary_line, skipped = check_repo_diff(repo, a.base, a.max_src_lines, a.max_test_lines)
    except (OSError, ValueError) as exc:
        print(f"{RULE}: 输入有问题：{exc}", file=sys.stderr)
        return 2

    text = render_output(errors, summary_line, warn_only=a.warn_only, skipped=skipped)
    print(text)
    if a.out_md:
        with open(a.out_md, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0 if (not errors or a.warn_only) else 1


if __name__ == "__main__":
    raise SystemExit(main())
