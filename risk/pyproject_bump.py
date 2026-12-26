"""Strict pyproject.toml version-bump-only verifier (Python 3.9+ stdlib only)."""
from __future__ import annotations

import os
import re

PYPROJECT_TOML = "pyproject.toml"
PYPROJECT_ALLOWED_SECTIONS = frozenset({"[project]", "[tool.poetry]"})
BAD_NEWLINES = ("\r", "\v", "\f", "\x85", "\u2028", "\u2029")
PYPROJECT_MAX_BASE_BYTES = 256 * 1024
PYPROJECT_VERSION_LINE = re.compile(r'^(version\s*=\s*")([^"]+)("\s*)$')
HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
SEMVER = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")


def is_pyproject_toml(path):
    path = path.replace(os.sep, "/")
    return path == PYPROJECT_TOML or path.endswith("/" + PYPROJECT_TOML)


def _semver_tuple(version_str):
    return tuple(int(part) for part in version_str.split("."))


def _read_safe_base_file(base_root, rel_path):
    """Safely read a regular non-symlink UTF-8 file inside base_root without separator rewriting."""
    if not base_root or not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        return None
    parts = [p for p in rel_path.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    root_real = os.path.realpath(str(base_root))
    cur = root_real
    for part in parts:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return None
    try:
        if os.path.commonpath([root_real, os.path.realpath(cur)]) != root_real or not os.path.isfile(cur):
            return None
        if os.path.getsize(cur) > PYPROJECT_MAX_BASE_BYTES:
            return None
        with open(cur, "rb") as fh:
            data = fh.read(PYPROJECT_MAX_BASE_BYTES + 1)
        return None if len(data) > PYPROJECT_MAX_BASE_BYTES else data.decode("utf-8")
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _scan_toml_prefix_section(lines):
    """Conservative TOML section scan rejecting multiline quotes and tracking bracket depth."""
    section, depth = None, 0
    for text in lines:
        if '"""' in text or "'''" in text:
            return None
        if depth == 0 and text.lstrip().startswith("["):
            stripped = text.rstrip()
            section = stripped if (text.startswith("[") and stripped in PYPROJECT_ALLOWED_SECTIONS) else "__other__"
        in_sq = in_dq = esc = False
        for ch in text:
            if in_dq:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_dq = False
            elif in_sq:
                if ch == "'":
                    in_sq = False
            elif ch == "#":
                break
            elif ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth = max(0, depth - 1)
        if in_sq or in_dq:
            return None
    return section if depth == 0 else None


def _verify_pyproject_tomllib(base_text, head_text):
    """Use stdlib tomllib (3.11+) to prove only project/tool.poetry version bumped upward."""
    try:
        import tomllib
    except ImportError:
        return None
    try:
        old_doc, new_doc = tomllib.loads(base_text), tomllib.loads(head_text)
    except ValueError:
        return False
    hits = []
    for key_path in (("project", "version"), ("tool", "poetry", "version")):
        o, n = old_doc, new_doc
        for part in key_path[:-1]:
            o = o.get(part) if isinstance(o, dict) else None
            n = n.get(part) if isinstance(n, dict) else None
        if isinstance(o, dict) and isinstance(n, dict) and "version" in o and "version" in n:
            if o["version"] != n["version"]:
                hits.append((key_path, o["version"], n["version"]))
    if len(hits) != 1:
        return False
    key_path, old_v, new_v = hits[0]
    if not (isinstance(old_v, str) and isinstance(new_v, str) and SEMVER.fullmatch(old_v) and SEMVER.fullmatch(new_v)):
        return False
    if _semver_tuple(new_v) <= _semver_tuple(old_v):
        return False
    o_parent, n_parent = old_doc, new_doc
    for part in key_path[:-1]:
        o_parent, n_parent = o_parent[part], n_parent[part]
    del o_parent["version"], n_parent["version"]
    return old_doc == new_doc


def _parse_single_pyproject_hunk(patch):
    """Parse exactly one strict hunk with one adjacent -/+ SemVer version line."""
    if any(ch in patch for ch in BAD_NEWLINES):
        return None
    lines = [line for line in patch.split("\n") if line != ""]
    if not lines:
        return None
    m = HUNK_HEADER_RE.match(lines[0])
    if not m:
        return None
    old_start, new_start = int(m.group(1)), int(m.group(3))
    old_count = int(m.group(2)) if m.group(2) is not None else 1
    new_count = int(m.group(4)) if m.group(4) is not None else 1
    if old_start != new_start or old_count != new_count or old_start < 1:
        return None
    old_lines, new_lines, target_offset = [], [], None
    rem_line = add_line = None
    i = 1
    while i < len(lines):
        line = lines[i]
        if line.startswith(" "):
            old_lines.append(line[1:])
            new_lines.append(line[1:])
        elif line.startswith("-") and rem_line is None and i + 1 < len(lines) and lines[i + 1].startswith("+"):
            rem_line, add_line = line[1:], lines[i + 1][1:]
            target_offset = len(old_lines)
            old_lines.append(rem_line)
            new_lines.append(add_line)
            i += 1
        else:
            return None
        i += 1
    if rem_line is None or len(old_lines) != old_count or len(new_lines) != new_count:
        return None
    m1, m2 = PYPROJECT_VERSION_LINE.match(rem_line), PYPROJECT_VERSION_LINE.match(add_line)
    if not (m1 and m2) or m1.group(1) != m2.group(1) or m1.group(3) != m2.group(3):
        return None
    if not (SEMVER.fullmatch(m1.group(2)) and SEMVER.fullmatch(m2.group(2))):
        return None
    if _semver_tuple(m2.group(2)) <= _semver_tuple(m1.group(2)):
        return None
    return old_start, old_lines, target_offset, add_line


def tree_entry_mode(tree_payload, rel_path):
    """Return exact Git blob mode from a non-truncated tree payload, or None."""
    if not isinstance(tree_payload, dict) or tree_payload.get("truncated"):
        return None
    entries = tree_payload.get("tree")
    if not isinstance(entries, list) or not isinstance(rel_path, str) or "\\" in rel_path:
        return None
    for item in entries:
        if isinstance(item, dict) and item.get("path") == rel_path and item.get("type") == "blob":
            mode = item.get("mode")
            return mode if isinstance(mode, str) else None
    return None


def verify_pyproject_mode_unchanged(base_tree, head_tree, rel_path):
    """True only when both base and head Git trees record the exact same regular 100644 mode."""
    base_mode = tree_entry_mode(base_tree, rel_path)
    head_mode = tree_entry_mode(head_tree, rel_path)
    return base_mode == "100644" and head_mode == "100644"


def verify_pyproject_version_bump(path, patch, base_root, *, mode_unchanged=None):
    """Return ('T2', reason) when pyproject.toml only bumps [project]/[tool.poetry] version upward."""
    if "\\" in str(path or ""):
        return None
    if mode_unchanged is False or (base_root is not None and mode_unchanged is not True):
        return None
    parsed = _parse_single_pyproject_hunk(patch)
    if not parsed:
        return None
    old_start, old_lines, target_offset, add_line = parsed
    if base_root is not None:
        base_text = _read_safe_base_file(base_root, path)
        if base_text is None or any(ch in base_text for ch in BAD_NEWLINES):
            return None
        base_lines = base_text.split("\n")
        start_idx = old_start - 1
        if base_lines[start_idx:start_idx + len(old_lines)] != old_lines:
            return None
        head_lines = list(base_lines)
        head_lines[start_idx + target_offset] = add_line
        tomllib_ok = _verify_pyproject_tomllib(base_text, "\n".join(head_lines))
        if tomllib_ok is True:
            return "T2", "version-bump-only：仅递增合法 SemVer 版本号"
        if tomllib_ok is False:
            return None
        sec = _scan_toml_prefix_section(base_lines[:start_idx + target_offset])
        return ("T2", "version-bump-only：仅递增合法 SemVer 版本号") if sec in PYPROJECT_ALLOWED_SECTIONS else None
    if old_start != 1:
        return None
    sec = _scan_toml_prefix_section(old_lines[:target_offset])
    return ("T2", "version-bump-only：仅递增合法 SemVer 版本号") if sec in PYPROJECT_ALLOWED_SECTIONS else None
