"""Static Bash 3.2 / macOS compatibility checker (plugin standard C5).

Catches common shell patterns that pass on Ubuntu (Bash 5 + GNU sed) but break on macOS (Bash 3.2 + BSD sed):
1. Bare `$VAR` immediately followed by non-ASCII bytes (`$VAR中` parses `中`'s leading byte into var name).
2. `cmd | grep -q` / `--quiet` (causes SIGPIPE exit 141 with `set -o pipefail`).
3. Bash 4+ constructs (`declare -A`, `readarray`, `mapfile`).
4. GNU `sed -i` without backup suffix (`sed -i 's/...'` instead of `sed -i ''` or `sed -i.bak`).

    python3 -B rules/check_bash32.py --repo <checkout> [--out-md out.md]
"""
import argparse
import os
import re
import sys

RULE = "bash32"
SPEC = "docs/plugin-standard.md（C5）"
SKIP_DIRS = {".git", ".claude", ".hub", "node_modules", ".venv", "venv", "__pycache__"}

BARE_MULTIBYTE = re.compile(rb"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]")
GREP_QUIET_PIPE = re.compile(rb"(?<!\|)\|(?!\|)\s*(?:[A-Za-z0-9_./-]+\s+)*grep\s+(?:-\w*q\w*\b|--quiet\b)")
BASH4_ONLY = re.compile(rb"^\s*(?:declare\s+-[a-zA-Z]*A|readarray\b|mapfile\b)")
GNU_SED_INPLACE = re.compile(rb"(?:^|[;|&(])\s*sed\s+(?:-[A-Za-z]+\s+)*-i\s+(?!''|\"\")")


def is_shell_file(full_path, rel):
    if rel.endswith(".sh"):
        return True
    try:
        with open(full_path, "rb") as fh:
            first = fh.readline(256)
    except OSError:
        return False
    return first.startswith(b"#!") and (b"bash" in first or first.rstrip().endswith(b"/sh") or b"/sh " in first or b"env sh" in first)


def iter_shell_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if is_shell_file(full, rel):
                yield rel, full


def check(root):
    errors = []
    for rel, full in iter_shell_files(root):
        try:
            with open(full, "rb") as fh:
                lines = fh.read().splitlines()
        except OSError as exc:
            errors.append(f"{rel}：读不了（{exc}）")
            continue
        for lineno, line in enumerate(lines, 1):
            stripped = line.lstrip()
            if stripped.startswith(b"#"):
                continue
            if BARE_MULTIBYTE.search(line):
                errors.append(f"{rel}:{lineno}：`$VAR` 后紧跟非 ASCII 字符，bash 3.2 会吞字节，请改用 `${{VAR}}`")
            if GREP_QUIET_PIPE.search(line):
                errors.append(f"{rel}:{lineno}：`cmd | grep -q` 会触发 SIGPIPE，请改用 herestring `<<<\"$(cmd)\"`")
            if BASH4_ONLY.search(line):
                errors.append(f"{rel}:{lineno}：使用了 Bash 4+ 语法（macOS 自带 Bash 3.2 不支持）")
            if GNU_SED_INPLACE.search(line):
                errors.append(f"{rel}:{lineno}：`sed -i` 未带立即后缀（macOS BSD sed 需 `sed -i ''` 或避免原地替换）")
    return errors


def render(errors):
    if not errors:
        return f"{RULE}: 通过"
    return "\n".join([f"{RULE}: 发现 {len(errors)} 处 Bash 3.2 / macOS 兼容性问题"] + [f"- {e}" for e in errors] + [
        f"详见：{SPEC}"])


def main(argv=None):
    p = argparse.ArgumentParser(description="插件开发规范 C5：Bash 3.2 与 macOS 兼容静态检查")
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
    sys.exit(main())
