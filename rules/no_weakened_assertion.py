"""Rule `no-weakened-assertion`: a PR must not remove more test assertions than it adds.

Spec: docs/spec/slice-6.md (A14 of lint-starter). Input: the PR files JSON admission already uses
(filename, status, additions, deletions, patch). Only the PR's own patch is looked at, so existing
code is never flagged. A same-line waiver on an added line of the file clears that file.
Exit codes: 0 pass, 1 violation, 2 bad input.
"""
import argparse
import os
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from risk.tiers import any_match, changed_lines, count_markers, load_templates
from rules.common import emit, load_json, parse_today, render, waived

RULE = "no-weakened-assertion"
_TEST_PREFIXES = ("test_", "test-")
_TEST_SUFFIXES = ("_test", "-test", ".test", ".spec")
_SKILL_FILE = re.compile(r"(?:^|/)skills/([^/]+)/SKILL\.md$")
_COMMAND_FILE = re.compile(r"(?:^|/)commands/([^/]+)\.md$")
_DOC_DIRS = ("docs/**", "spec/**", "tasks/**", "research/**")
_CODE_EXTS = frozenset({
    ".py", ".sh", ".bash", ".zsh",
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".rb", ".java", ".kt", ".swift",
    ".c", ".cc", ".cpp", ".h", ".hpp",
})
_GENERIC_STEMS = frozenset({"__init__", "index", "main"})
_INTEGRATION_TOKENS = frozenset({"entry", "integration", "e2e", "acceptance", "suite", "contract"})
_RETIREMENT_MIN_REMOVED_FILES = 2
_RETIREMENT_MIN_SOURCE_DELETIONS = 200
_RETIREMENT_MIN_DELETE_RATIO = 4


def _normalize_stem(stem):
    return stem.replace("-", "_").lower()


def _capability_stem(filename, templates):
    filename = (filename or "").replace(os.sep, "/")
    if (
        not filename
        or any_match(templates["test_files"], filename)
        or any_match(templates["dependency_files"], filename)
        or any_match(_DOC_DIRS, filename)
    ):
        return None
    skill_match = _SKILL_FILE.search(filename)
    if skill_match:
        return _normalize_stem(skill_match.group(1))
    command_match = _COMMAND_FILE.search(filename)
    if command_match:
        return _normalize_stem(command_match.group(1))
    if any_match(templates["prose_files"], filename):
        return None
    base = os.path.basename(filename)
    if base.startswith("."):
        return None
    stem, ext = os.path.splitext(base)
    if ext.lower() not in _CODE_EXTS:
        return None
    norm = _normalize_stem(stem)
    return None if not norm or norm == "__init__" else norm


def _module_root(filename):
    parts = (filename or "").replace(os.sep, "/").split("/")
    if len(parts) >= 3 and parts[0] in ("plugins", "packages"):
        return f"{parts[0]}/{parts[1]}/"
    return ""


def _family_prefix(stem):
    parts = [p for p in stem.split("_") if p]
    if len(parts) >= 3:
        prefix = "_".join(parts[:2])
        if len(prefix) >= 6:
            return prefix
    return None


def _matches_removed_source(subject, removed_sources, shared_prefixes=()):
    if subject in removed_sources:
        return True
    if any(len(src) >= 4 and src not in _GENERIC_STEMS and subject.startswith(src + "_") for src in removed_sources):
        return True
    return any(subject == p or subject.startswith(p + "_") for p in shared_prefixes)


def _in_retirement_scope(filename, scope_roots):
    root = _module_root(filename)
    if root:
        return root in scope_roots
    return bool(scope_roots)


def _is_retired_integration_test(filename, patch, removed, scope_roots, removed_sources):
    if patch is None or not _in_retirement_scope(filename, scope_roots):
        return False
    stem = _normalize_stem(os.path.splitext(os.path.basename(filename))[0])
    if any(tok in _INTEGRATION_TOKENS for tok in stem.split("_")):
        return True
    removed_text = "\n".join(removed).lower().replace("-", "_")
    return any(len(src) >= 4 and src not in _GENERIC_STEMS and src in removed_text for src in removed_sources)


def _retirement_context(files, templates):
    removed_sources = set()
    shared_prefixes = set()
    scope_roots = set()
    removed_count = 0
    source_additions = 0
    source_deletions = 0
    for f in files:
        name = f.get("filename") or ""
        stem = _capability_stem(name, templates)
        if not stem:
            continue
        if f.get("status") == "removed":
            removed_count += 1
            removed_sources.add(stem)
            prefix = _family_prefix(stem)
            if prefix:
                shared_prefixes.add(prefix)
            scope_roots.add(_module_root(name))
        source_additions += f.get("additions") or 0
        source_deletions += f.get("deletions") or 0
    is_retirement = (
        removed_count >= _RETIREMENT_MIN_REMOVED_FILES
        and source_deletions >= _RETIREMENT_MIN_SOURCE_DELETIONS
        and source_deletions >= source_additions * _RETIREMENT_MIN_DELETE_RATIO
    )
    return is_retirement, removed_sources, shared_prefixes, scope_roots


def _test_subject_stem(filename):
    stem = os.path.splitext(os.path.basename(filename))[0]
    for prefix in _TEST_PREFIXES:
        if stem.startswith(prefix) and len(stem) > len(prefix):
            return _normalize_stem(stem[len(prefix):])
    for suffix in _TEST_SUFFIXES:
        if stem.endswith(suffix) and len(stem) > len(suffix):
            return _normalize_stem(stem[:-len(suffix)])
    return None


def check(files, templates, today):
    is_retirement, removed_sources, shared_prefixes, scope_roots = _retirement_context(files, templates)
    errors = []
    for f in files:
        name = f.get("filename") or ""
        if not name or not any_match(templates["test_files"], name):
            continue
        subject = _test_subject_stem(name)
        if f.get("status") == "removed" and subject and _matches_removed_source(subject, removed_sources, shared_prefixes):
            continue
        patch = f.get("patch")
        if patch is None:
            if (f.get("deletions") or 0) > 0:
                errors.append(render(RULE, f"{name}：补丁读不到，但有 {f['deletions']} 行删除，无法确认没删断言",
                                     "删掉断言是最常见的让自己变绿的方式，读不到补丁就没法排除",
                                     "把这个测试文件的改动拆小，让补丁能读到；或转交人审", "不要靠删测试让检查变绿"))
            continue
        removed, added = changed_lines(patch)
        markers = templates["assertion_markers"]
        gone, new = count_markers(removed, markers), count_markers(added, markers)
        if gone <= new:
            continue
        if is_retirement and _is_retired_integration_test(name, patch, removed, scope_roots, removed_sources):
            continue
        if any(waived(line, RULE, today) for line in added):
            continue
        errors.append(render(RULE, f"{name}：删除了 {gone} 处断言，只新增 {new} 处",
                             "断言少了，测试还绿也证明不了行为没变",
                             "保留原断言；行为确实要变，在 PR 里写明原因并转交人审", "不要删断言、注释掉断言或改成永远为真"))
    return errors


def main(argv=None):
    p = argparse.ArgumentParser(description="autopilot rule: no-weakened-assertion")
    p.add_argument("--pr-files", required=True)
    p.add_argument("--templates")
    p.add_argument("--today", help="YYYY-MM-DD, default UTC today")
    p.add_argument("--out-md")
    a = p.parse_args(argv)
    try:
        files = load_json(a.pr_files)
        if not isinstance(files, list):
            raise ValueError("--pr-files 必须是 JSON 数组")
        templates = load_templates(a.templates) if a.templates else load_templates()
        today = parse_today(a.today)
    except (OSError, ValueError, KeyError) as e:
        print(f"{RULE}: 输入有问题：{e}", file=sys.stderr)
        return 2
    return emit(check(files, templates, today), a.out_md, RULE)


if __name__ == "__main__":
    sys.exit(main())
