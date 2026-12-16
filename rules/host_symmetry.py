"""Multi-host manifest symmetry and host-specific tool routing check for plugins/.

Reuses `rules.version_consistency.collect()` for manifest parsing & version parity.
Stdlib only; Python 3.9+ compatible. Exit codes: 0 pass, 1 violation, 2 bad input.

    python3 -B rules/host_symmetry.py --repo <checkout> [--changed-files files.json] [--out-md out.md]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rules import version_consistency as vc

RULE = "host-symmetry"
SKIP_DIRS = vc.SKIP_DIRS
MANIFESTS = vc.MANIFESTS

INSTRUCTION_FILE_RE = re.compile(
    r"^plugins/[^/]+/(?:rules/[^/]+\.md|skills/[^/]+/SKILL\.md|references/[^/]+\.md)$"
)
HOST_TOOL_TOKEN_RE = re.compile(
    r"`(schedule|manage_task|update_steps|exit_plan_mode|CronCreate|CronDelete|enter_plan_mode|EnterPlanMode)`"
)
HOST_FAMILIES = (
    ("agy", re.compile(r"\b(?:AGY|Antigravity)\b", re.I)),
    ("claude", re.compile(r"\bClaude\b", re.I)),
    ("codex", re.compile(r"\bCodex\b", re.I)),
)
DEGRADE_HINT_RE = re.compile(r"降级|兜底|无会话内|缺失|不支持|fallback|degrade|映射|路由", re.I)


def _norm(path: str) -> str:
    return path.replace(os.sep, "/")


def _discover_plugins(root: str) -> list[str]:
    plugins_dir = os.path.join(root, "plugins")
    if not os.path.isdir(plugins_dir):
        return []
    found: list[str] = []
    for name in sorted(os.listdir(plugins_dir)):
        if name in SKIP_DIRS:
            continue
        pdir = os.path.join(plugins_dir, name)
        if not os.path.isdir(pdir):
            continue
        if any(os.path.isfile(os.path.join(pdir, rel)) for rel in MANIFESTS):
            found.append(name)
    return found


def _check_manifests(root: str, changed_norm: set[str] | None) -> list[str]:
    plugins = _discover_plugins(root)
    if not plugins:
        return []

    check_all = changed_norm is None or vc.MARKETPLACE in changed_norm
    if not check_all:
        plugins = [
            name
            for name in plugins
            if any(p.startswith(f"plugins/{name}/") for p in changed_norm)
        ]
    if not plugins:
        return []

    errors: list[str] = []
    scoped_keys: set[str] = set(plugins)
    for name in plugins:
        pdir = os.path.join(root, "plugins", name)
        missing = [rel for rel in MANIFESTS if not os.path.isfile(os.path.join(pdir, rel))]
        if missing:
            errors.append(f"插件 {name} 缺少宿主清单：{', '.join(missing)}")

        names_seen: dict[str, str] = {}
        for rel in MANIFESTS:
            fpath = os.path.join(pdir, rel)
            if not os.path.isfile(fpath):
                continue
            try:
                with open(fpath, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and isinstance(data.get("name"), str) and data["name"].strip():
                names_seen[rel] = data["name"].strip()
        scoped_keys.update(names_seen.values())
        if len(set(names_seen.values())) > 1:
            detail = "；".join(f"{k}={v}" for k, v in sorted(names_seen.items()))
            errors.append(f"插件 {name} 三宿主清单 name 不一致：{detail}")

    found_versions, problems = vc.collect(root)
    if check_all:
        errors.extend(problems)
        items = sorted(found_versions.items())
    else:
        prefixes = tuple(f"plugins/{d}/" for d in plugins)
        errors.extend(prob for prob in problems if prob.startswith(prefixes))
        items = [
            (plugin_key, places)
            for plugin_key, places in sorted(found_versions.items())
            if plugin_key in scoped_keys or any(w.startswith(prefixes) for w, _ in places)
        ]
    for plugin_key, places in items:
        if len({json.dumps(v) for _, v in places}) > 1:
            errors.append(f"插件 {plugin_key} 的版本号不一致：" + "；".join(f"{w} = {v}" for w, v in places))
    return errors


def _iter_instruction_files(root: str, changed_norm: set[str] | None) -> list[str]:
    if changed_norm is not None:
        return sorted(
            rel
            for rel in changed_norm
            if INSTRUCTION_FILE_RE.match(rel) and os.path.isfile(os.path.join(root, rel))
        )
    plugins_dir = os.path.join(root, "plugins")
    if not os.path.isdir(plugins_dir):
        return []
    matched: list[str] = []
    for dirpath, dirnames, filenames in os.walk(plugins_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fname in sorted(filenames):
            rel = _norm(os.path.relpath(os.path.join(dirpath, fname), root))
            if INSTRUCTION_FILE_RE.match(rel):
                matched.append(rel)
    return matched


def _check_tool_tokens(root: str, changed_norm: set[str] | None) -> list[str]:
    errors: list[str] = []
    for rel in _iter_instruction_files(root, changed_norm):
        fpath = os.path.join(root, rel)
        try:
            with open(fpath, encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{rel} 读取失败：{exc}")
            continue

        tokens = sorted(set(HOST_TOOL_TOKEN_RE.findall(text)))
        if not tokens:
            continue
        families = [fam for fam, rx in HOST_FAMILIES if rx.search(text)]
        has_degrade = bool(DEGRADE_HINT_RE.search(text))
        if len(families) < 2 or not has_degrade:
            errors.append(
                f"{rel} 引用单宿主专有工具 {', '.join(tokens)} 但缺少多宿主路由（>=2 宿主）或降级说明"
            )
    return errors


def check(root: str, changed: list[str] | None = None) -> list[str]:
    """Run manifest symmetry and instruction-file host-token symmetry checks."""
    changed_norm = {_norm(p) for p in changed if p} if changed is not None else None
    return _check_manifests(root, changed_norm) + _check_tool_tokens(root, changed_norm)


def render(errors: list[str]) -> str:
    if not errors:
        return f"{RULE}: 通过"
    return "\n".join(
        [f"{RULE}: {len(errors)} 个问题"]
        + [f"- {err}" for err in errors]
        + [
            "为什么：三宿主清单缺失/版本漂移或插件指令未说明多宿主路由与降级，会导致特定宿主装不上或静默失效。",
            "改成：补齐 Claude/Codex/AGY 三宿主清单并统一 name/version；引用单宿主工具时同文给出多宿主映射与降级口径。",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="检查 plugins/ 三宿主清单对称与单宿主工具词多宿主路由说明")
    p.add_argument("--repo", required=True)
    p.add_argument("--changed-files", help="PR 文件列表 JSON（只看 filename）；不给就检查全部")
    p.add_argument("--out-md")
    a = p.parse_args(argv)

    try:
        if not os.path.isdir(a.repo):
            raise OSError(f"{a.repo} 不是目录")
        changed = None
        if a.changed_files:
            with open(a.changed_files, encoding="utf-8") as fh:
                changed = [f.get("filename") or "" for f in json.load(fh)]
    except (OSError, ValueError, AttributeError) as exc:
        print(f"{RULE}: 输入读不了：{exc}", file=sys.stderr)
        return 2

    errors = check(a.repo, changed)
    text = render(errors)
    print(text)
    if a.out_md:
        with open(a.out_md, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
