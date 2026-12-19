"""GitHub forge adapter."""
from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from checkup import yamlsub

HUB_WORKFLOW_PREFIX = "haigeerlab/autopilot-hub/.github/workflows/"
HUB_USES_RE = re.compile(
    r"(haigeerlab/autopilot-hub/\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml@)([0-9a-f]{40}|<HUB_SHA>)"
)
HUB_REF_RE = re.compile(r"(\bhub_ref:\s*)([0-9a-f]{40}|<HUB_SHA>)")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_PIN_VALUE_RE = re.compile(r"^(?:[0-9a-f]{40}|<HUB_SHA>)$")
_FLOW_HUB_USES_PIN_RE = re.compile(
    r"haigeerlab/autopilot-hub/\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml@([0-9a-f]{40}|<HUB_SHA>)"
)
_EXACT_HUB_USES_LINE_RE = re.compile(
    r"^(\s*(?:-\s*)?(?:uses|\"uses\"|'uses')\s*:\s*['\"]?haigeerlab/autopilot-hub/\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml@)([0-9a-f]{40}|<HUB_SHA>)(['\"]?\s*)$"
)
RULES_REQUIRED_PERMISSIONS = {
    "contents": "read",
    "checks": "write",
    "pull-requests": "read",
}
_SSH_REMOTE_RE = re.compile(r"^(?:[^@]+@)?([^:]+):(.+)$")


def _extract_hub_workflow_uses_pin(uses: str) -> str | None:
    """Return pinned ref iff `uses` targets `haigeerlab/autopilot-hub/.github/workflows/<name>.ya?ml@<pin>`."""
    m = _FLOW_HUB_USES_PIN_RE.fullmatch(uses.strip())
    return m.group(1) if m else None


class AtomicWriteError(OSError):
    """Raised when atomic batch write fails, reporting honest rollback status."""

    def __init__(self, message: str, *, rolled_back: bool) -> None:
        super().__init__(message)
        self.rolled_back = rolled_back


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _assert_no_symlink_path(root: Path, target: Path) -> None:
    """Reject symlinks on `target` or any ancestor component between `root` and `target`."""
    root_abs = Path(os.path.abspath(root))
    target_abs = Path(os.path.abspath(target))
    try:
        rel_parts = target_abs.relative_to(root_abs).parts
    except ValueError as exc:
        raise ValueError(f"{target} 超出仓库根目录 {root}") from exc
    cur = root_abs
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"{cur.relative_to(root_abs).as_posix()} 路径包含符号链接组件，拒绝写入")
    resolved_root = root_abs.resolve()
    try:
        target.parent.resolve().relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"{target} 解析目录越出仓库根目录") from exc


def _write_staged_temp(target: Path, data: bytes, mode: int | None) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_path, stat.S_IMODE(mode))
    except BaseException:
        _safe_unlink(tmp_path)
        raise
    return tmp_path


def apply_atomic_writes(
    planned: list[tuple[Path, str]],
    *,
    root: Path | None = None,
    expected_originals: dict[Path, bytes | None] | None = None,
) -> None:
    """Atomically write all `(path, content)` targets with full two-phase rollback on failure."""
    if not planned:
        return
    for target, _ in planned:
        if root is not None:
            _assert_no_symlink_path(root, target)
        elif target.is_symlink():
            raise ValueError(f"{target} 为符号链接，拒绝写入")
    backups: list[tuple[Path, bytes | None, int | None]] = []
    staged: list[tuple[Path, Path]] = []
    try:
        for target, content in planned:
            if target.exists():
                st = target.stat()
                orig_bytes: bytes | None = target.read_bytes()
                orig_mode: int | None = st.st_mode
            else:
                orig_bytes = None
                orig_mode = None
            if expected_originals is not None and target in expected_originals:
                if orig_bytes != expected_originals[target]:
                    raise ValueError(f"{target} 在规划后已被修改或创建，拒绝覆盖")
            backups.append((target, orig_bytes, orig_mode))
            tmp_path = _write_staged_temp(target, content.encode("utf-8"), orig_mode)
            staged.append((target, tmp_path))
    except BaseException:
        for _, tmp_path in staged:
            _safe_unlink(tmp_path)
        raise

    replaced_until = 0
    try:
        for idx, (target, tmp_path) in enumerate(staged):
            if expected_originals is not None and target in expected_originals:
                cur_bytes = target.read_bytes() if target.exists() else None
                if cur_bytes != expected_originals[target]:
                    raise ValueError(f"{target} 在提交阶段前已被外部修改，拒绝覆盖")
            replaced_until = idx + 1
            os.replace(tmp_path, target)
    except BaseException as exc:
        rollback_errors: list[str] = []
        for target, orig_bytes, orig_mode in reversed(backups[:replaced_until]):
            try:
                if orig_bytes is None:
                    target.unlink(missing_ok=True)
                else:
                    restore_tmp = _write_staged_temp(target, orig_bytes, orig_mode)
                    try:
                        os.replace(restore_tmp, target)
                    except BaseException:
                        _safe_unlink(restore_tmp)
                        raise
            except OSError as rb_exc:
                rollback_errors.append(f"{target}（{rb_exc}）")
        for _, tmp_path in staged:
            _safe_unlink(tmp_path)
        if rollback_errors:
            raise AtomicWriteError(
                f"写入失败（{exc}），且以下文件回滚失败：{'; '.join(rollback_errors)}",
                rolled_back=False,
            ) from exc
        if isinstance(exc, OSError):
            raise AtomicWriteError(
                f"写入失败（已回滚全部已写入文件）：{exc}",
                rolled_back=True,
            ) from exc
        raise


def _parse_github_repo_slug(remote_url: str) -> tuple[str, str] | None:
    """Return `(host_lower, owner/repo_lower)` for an exact Git remote URL, or None."""
    raw = remote_url.strip()
    if not raw:
        return None
    if "://" in raw:
        try:
            parsed = urlparse(raw)
            scheme = (parsed.scheme or "").lower()
            if scheme not in ("https", "http", "ssh", "git"):
                return None
            _ = parsed.port  # triggers ValueError on non-numeric or out-of-range ports
            host = (parsed.hostname or "").lower()
        except ValueError:
            return None
        path = parsed.path.lstrip("/")
    else:
        m = _SSH_REMOTE_RE.fullmatch(raw)
        if not m:
            return None
        host = m.group(1).lower()
        path = m.group(2).lstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [p for p in path.split("/") if p]
    if len(parts) != 2 or not host:
        return None
    return host, f"{parts[0].lower()}/{parts[1].lower()}"


def _is_valid_rules_if(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return val is True
    if not isinstance(val, str):
        return False
    expr = val.strip()
    m_expr = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", expr)
    if m_expr:
        expr = m_expr.group(1).strip()
    if expr == "true":
        return True
    return bool(re.fullmatch(r"github\.event_name\s*==\s*'pull_request'", expr))


def _unquote_flow_scalar(raw: str) -> str | None:
    s = raw.strip()
    if not s:
        return ""
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        out: list[str] = []
        i = 1
        end = len(s) - 1
        while i < end:
            ch = s[i]
            if ch == "\\" and i + 1 < end:
                nxt = s[i + 1]
                out.append('"' if nxt == '"' else "\\" if nxt == "\\" else nxt)
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _iter_flow_chars(body: str, start: int, end: int):
    """Yield `(idx, ch, depth)` for every character outside YAML flow quotes."""
    in_q: str | None = None
    depth = 0
    i = start
    while i < end:
        ch = body[i]
        if in_q == '"':
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_q = None
        elif in_q == "'":
            if ch == "'":
                if i + 1 < end and body[i + 1] == "'":
                    i += 2
                    continue
                in_q = None
        else:
            if ch in ('"', "'"):
                in_q = ch
            elif ch in "{[":
                depth += 1
                yield i, ch, depth
            elif ch in "}]":
                depth -= 1
                yield i, ch, depth
            else:
                yield i, ch, depth
        i += 1


def _strip_scalar_span(body: str, start: int, end: int) -> tuple[int, int]:
    s, e = start, end
    while s < e and body[s] in " \t":
        s += 1
    while e > s and body[e - 1] in " \t":
        e -= 1
    if e - s >= 2 and body[s] == body[e - 1] and body[s] in ('"', "'"):
        return s + 1, e - 1
    return s, e


def _find_first_opener(body: str, start: int, end: int, target_char: str = "{") -> int:
    for idx, ch, _ in _iter_flow_chars(body, start, end):
        if ch == target_char:
            return idx
    return -1


def _parse_flow_sequence_spans(body: str, bracket_start: int) -> list[tuple[int, int]]:
    """Parse `[ item0, item1, ... ]` from `bracket_start`; return item spans."""
    if bracket_start < 0 or bracket_start >= len(body) or body[bracket_start] != "[":
        return []
    spans: list[tuple[int, int]] = []
    elem_start = bracket_start + 1
    bracket_end = -1
    for idx, ch, depth in _iter_flow_chars(body, bracket_start, len(body)):
        if idx == bracket_start:
            continue
        if depth == 1 and ch == ",":
            spans.append((elem_start, idx))
            elem_start = idx + 1
        elif depth == 0 and ch == "]":
            spans.append((elem_start, idx))
            bracket_end = idx
            break
    if bracket_end < 0:
        return []
    return [sp for sp in spans if body[sp[0]:sp[1]].strip()]


def _parse_flow_mapping_entries(
    body: str,
    brace_start: int,
) -> tuple[int, dict[str, tuple[int, int]]] | None:
    """Parse `{ k: v, ... }` from `brace_start`; return `(brace_end, {key: (val_start, val_end)})`."""
    if brace_start < 0 or brace_start >= len(body) or body[brace_start] != "{":
        return None
    raw_entries: list[tuple[int, int | None, int]] = []
    entry_start = brace_start + 1
    cur_colon: int | None = None
    brace_end = -1
    for idx, ch, depth in _iter_flow_chars(body, brace_start, len(body)):
        if idx == brace_start:
            continue
        if depth == 1:
            if ch == ":" and cur_colon is None:
                cur_colon = idx
            elif ch == ",":
                raw_entries.append((entry_start, cur_colon, idx))
                entry_start = idx + 1
                cur_colon = None
        elif depth == 0 and ch == "}":
            raw_entries.append((entry_start, cur_colon, idx))
            brace_end = idx
            break
    if brace_end < 0:
        return None
    out: dict[str, tuple[int, int]] = {}
    for e_start, c_idx, e_end in raw_entries:
        if c_idx is None:
            continue
        key_name = _unquote_flow_scalar(body[e_start:c_idx])
        if key_name is not None:
            out[key_name] = (c_idx + 1, e_end)
    return brace_end, out


def _flow_with_pin_span(body: str, open_brace: int, target_key: str) -> list[tuple[int, int]]:
    parsed = _parse_flow_mapping_entries(body, open_brace)
    if parsed is None or target_key not in parsed[1]:
        return []
    inner_s, inner_e = _strip_scalar_span(body, *parsed[1][target_key])
    if _PIN_VALUE_RE.fullmatch(body[inner_s:inner_e]):
        return [(inner_s, inner_e)]
    return []


def _flow_step_pin_spans(body: str, step_brace: int) -> list[tuple[int, int]]:
    parsed = _parse_flow_mapping_entries(body, step_brace)
    if parsed is None or "with" not in parsed[1]:
        return []
    wb = _find_first_opener(body, *parsed[1]["with"], "{")
    return _flow_with_pin_span(body, wb, "ref") if wb >= 0 else []


def _flow_steps_pin_spans(
    body: str,
    open_bracket: int,
    step_indices: set[int],
) -> list[tuple[int, int]]:
    if not step_indices:
        return []
    spans: list[tuple[int, int]] = []
    for idx, (e_s, e_e) in enumerate(_parse_flow_sequence_spans(body, open_bracket)):
        if idx not in step_indices:
            continue
        sb = _find_first_opener(body, e_s, e_e, "{")
        if sb >= 0:
            spans.extend(_flow_step_pin_spans(body, sb))
    return spans


def _flow_job_pin_spans(
    body: str,
    job_brace: int,
    is_hub_caller: bool,
    step_indices: set[int],
) -> list[tuple[int, int]]:
    parsed = _parse_flow_mapping_entries(body, job_brace)
    if parsed is None:
        return []
    entries = parsed[1]
    spans: list[tuple[int, int]] = []
    if is_hub_caller:
        if "uses" in entries:
            u_s, u_e = _strip_scalar_span(body, *entries["uses"])
            m = _FLOW_HUB_USES_PIN_RE.fullmatch(body[u_s:u_e])
            if m:
                spans.append((u_s + m.start(1), u_s + m.end(1)))
        if "with" in entries:
            wb = _find_first_opener(body, *entries["with"], "{")
            if wb >= 0:
                spans.extend(_flow_with_pin_span(body, wb, "hub_ref"))
    if step_indices and "steps" in entries:
        sb = _find_first_opener(body, *entries["steps"], "[")
        if sb >= 0:
            spans.extend(_flow_steps_pin_spans(body, sb, step_indices))
    return spans


def _extract_flow_pin_spans(
    body: str,
    op_kind: str,
    key: str,
    hub_caller_jobs: set[str] | None = None,
    checkout_jobs: dict[str, set[int]] | None = None,
) -> list[tuple[int, int]]:
    cj_map = checkout_jobs or {}
    callers = hub_caller_jobs or set()
    if op_kind == "flow_steps":
        open_bracket = _find_first_opener(body, 0, len(body), "[")
        return _flow_steps_pin_spans(body, open_bracket, cj_map.get(key, set())) if open_bracket >= 0 else []
    open_brace = _find_first_opener(body, 0, len(body), "{")
    if open_brace < 0:
        return []
    if op_kind in ("hub_ref", "checkout_ref"):
        return _flow_with_pin_span(body, open_brace, key)
    if op_kind == "flow_job":
        return _flow_job_pin_spans(body, open_brace, key in callers, cj_map.get(key, set()))
    if op_kind == "flow_step":
        return _flow_step_pin_spans(body, open_brace)
    if op_kind == "flow_jobs":
        parsed = _parse_flow_mapping_entries(body, open_brace)
        if parsed is None:
            return []
        spans: list[tuple[int, int]] = []
        allowed = callers | set(cj_map)
        for jid, jspan in parsed[1].items():
            if jid not in allowed:
                continue
            jb = _find_first_opener(body, *jspan, "{")
            if jb >= 0:
                spans.extend(_flow_job_pin_spans(body, jb, jid in callers, cj_map.get(jid, set())))
        return spans
    return []


def _locate_workflow_pin_ops(
    text: str,
    *,
    strict: bool = False,
) -> tuple[dict[int, tuple[str, str, bool]], set[str], dict[str, set[int]]]:
    """Locate YAML-validated pin lines `(ops_by_line, hub_caller_jobs, checkout_jobs)`."""
    try:
        doc = yamlsub.loads(text)
    except (ValueError, yamlsub.YamlSubsetError) as exc:
        if strict and "haigeerlab/autopilot-hub" in text:
            raise ValueError(f"YAML 解析失败：{exc}") from exc
        return {}, set(), {}
    if not isinstance(doc, dict):
        if strict and "haigeerlab/autopilot-hub" in text:
            raise ValueError("YAML 根节点必须为映射")
        return {}, set(), {}
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return {}, set(), {}

    hub_caller_jobs: set[str] = set()
    checkout_steps: set[tuple[str, int]] = set()
    checkout_jobs: dict[str, set[int]] = {}
    for jid, jcfg in jobs.items():
        if not isinstance(jcfg, dict):
            continue
        jid_str = str(jid)
        uses = str(jcfg.get("uses") or "").strip()
        if _extract_hub_workflow_uses_pin(uses) is not None:
            hub_caller_jobs.add(jid_str)
        steps = jcfg.get("steps")
        if isinstance(steps, list):
            for idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    continue
                s_uses = str(step.get("uses") or "").split("@", 1)[0].strip()
                if s_uses != "actions/checkout":
                    continue
                s_with = step.get("with")
                if not isinstance(s_with, dict):
                    continue
                repo_val = str(s_with.get("repository") or "").strip()
                ref_val = str(s_with.get("ref") or "").strip()
                if repo_val == "haigeerlab/autopilot-hub" and _PIN_VALUE_RE.fullmatch(ref_val):
                    checkout_steps.add((jid_str, idx))
                    checkout_jobs.setdefault(jid_str, set()).add(idx)

    if not hub_caller_jobs and not checkout_steps:
        return {}, set(), {}

    try:
        toks, _ = yamlsub._tokenize(text)
    except (ValueError, yamlsub.YamlSubsetError) as exc:
        if strict and "haigeerlab/autopilot-hub" in text:
            raise ValueError(f"YAML 词法解析失败：{exc}") from exc
        return {}, set(), {}

    ops: dict[int, tuple[str, str, bool]] = {}
    stack: list[list[Any]] = []

    def _pop_for(indent: int, is_item: bool) -> None:
        while stack:
            top = stack[-1]
            if top[0] > indent:
                stack.pop()
                continue
            if top[0] == indent:
                if (
                    is_item
                    and len(stack) == 3
                    and stack[0][2] == "jobs"
                    and top[1] == "key"
                    and top[2] == "steps"
                    and isinstance(top[3], int)
                ):
                    break
                stack.pop()
                continue
            break

    def _record_key(line_no: int, indent: int, key: str, rest: str) -> None:
        r_strip = rest.strip()
        if not stack and key == "jobs" and r_strip.startswith("{"):
            ops[line_no] = ("flow_jobs", "jobs", True)
        elif len(stack) == 1 and stack[0][1] == "key" and stack[0][2] == "jobs":
            if (key in hub_caller_jobs or key in checkout_jobs) and r_strip.startswith("{"):
                ops[line_no] = ("flow_job", key, True)
        elif len(stack) == 2 and stack[0][1] == "key" and stack[0][2] == "jobs" and stack[1][1] == "key":
            jid = stack[1][2]
            if jid in hub_caller_jobs:
                if key == "uses" and rest:
                    ops[line_no] = ("uses", "uses", False)
                elif key == "with" and r_strip.startswith("{"):
                    ops[line_no] = ("hub_ref", "hub_ref", True)
            if jid in checkout_jobs and key == "steps" and r_strip.startswith("["):
                ops[line_no] = ("flow_steps", jid, True)
        elif (
            len(stack) == 3
            and stack[0][1] == "key"
            and stack[0][2] == "jobs"
            and stack[1][1] == "key"
            and stack[2][1] == "key"
            and stack[2][2] == "with"
        ):
            jid = stack[1][2]
            if jid in hub_caller_jobs and key == "hub_ref" and rest:
                ops[line_no] = ("hub_ref", "hub_ref", False)
        elif (
            len(stack) == 4
            and stack[0][1] == "key"
            and stack[0][2] == "jobs"
            and stack[1][1] == "key"
            and stack[2][1] == "key"
            and stack[2][2] == "steps"
            and stack[3][1] == "item"
        ):
            step_key = (stack[1][2], stack[3][2])
            if step_key in checkout_steps and key == "with" and r_strip.startswith("{"):
                ops[line_no] = ("checkout_ref", "ref", True)
        elif (
            len(stack) == 5
            and stack[0][1] == "key"
            and stack[0][2] == "jobs"
            and stack[1][1] == "key"
            and stack[2][1] == "key"
            and stack[2][2] == "steps"
            and stack[3][1] == "item"
            and stack[4][1] == "key"
            and stack[4][2] == "with"
        ):
            step_key = (stack[1][2], stack[3][2])
            if step_key in checkout_steps and key == "ref" and rest:
                ops[line_no] = ("checkout_ref", "ref", False)

        step_init = -1 if (not rest and key == "steps" and len(stack) == 2 and stack[0][2] == "jobs") else None
        stack.append([indent, "key", key, step_init])

    for tok in toks:
        is_item = yamlsub._is_item(tok.text)
        _pop_for(tok.indent, is_item)
        if is_item:
            item_idx = -1
            if (
                len(stack) == 3
                and stack[0][2] == "jobs"
                and stack[-1][1] == "key"
                and stack[-1][2] == "steps"
                and isinstance(stack[-1][3], int)
            ):
                stack[-1][3] += 1
                item_idx = stack[-1][3]
            stack.append([tok.indent, "item", item_idx, None])
            rest = tok.text[1:].lstrip(" ")
            if not rest:
                continue
            if rest.startswith("{"):
                if len(stack) == 4 and (stack[1][2], item_idx) in checkout_steps:
                    ops[tok.line] = ("flow_step", "ref", True)
                continue
            if not rest.startswith("["):
                split = yamlsub._split_key(rest, tok.line)
                if split is not None:
                    vindent = tok.indent + (len(tok.text) - len(rest))
                    _record_key(tok.line, vindent, split[0], split[1])
            continue
        split = yamlsub._split_key(tok.text, tok.line)
        if split is not None:
            _record_key(tok.line, tok.indent, split[0], split[1])
    return ops, hub_caller_jobs, checkout_jobs


def _apply_line_pin_op(
    raw_line: str,
    line_no: int,
    op_kind: str,
    key: str,
    is_inline: bool,
    hub_sha: str | None,
    hub_caller_jobs: set[str] | None = None,
    checkout_jobs: dict[str, set[int]] | None = None,
) -> tuple[str, list[str]]:
    line_no_nl = raw_line.rstrip("\r\n")
    line_ending = raw_line[len(line_no_nl):]
    body = yamlsub._strip_comment(line_no_nl, line_no)
    comment_tail = line_no_nl[len(body):]

    if op_kind == "uses":
        m = _EXACT_HUB_USES_LINE_RE.match(body)
        if not m:
            return raw_line, []
        old_pin = m.group(2)
        if hub_sha is None:
            return raw_line, [old_pin]
        return f"{m.group(1)}{hub_sha}{m.group(3)}{comment_tail}{line_ending}", [old_pin]

    if is_inline:
        spans = _extract_flow_pin_spans(body, op_kind, key, hub_caller_jobs, checkout_jobs)
        if not spans:
            return raw_line, []
        old_pins = [body[s:e] for s, e in spans]
        if hub_sha is None:
            return raw_line, old_pins
        new_body = body
        for s, e in sorted(spans, key=lambda sp: sp[0], reverse=True):
            new_body = new_body[:s] + hub_sha + new_body[e:]
        return f"{new_body}{comment_tail}{line_ending}", old_pins

    ekey = re.escape(key)
    pat = re.compile(rf"^(\s*(?:-\s*)?(?:{ekey}|\"{ekey}\"|'{ekey}')\s*:\s*['\"]?)([0-9a-f]{{40}}|<HUB_SHA>)(['\"]?\s*)$")
    m = pat.match(body)
    if not m:
        return raw_line, []
    old_pin = m.group(2)
    if hub_sha is None:
        return raw_line, [old_pin]
    return f"{m.group(1)}{hub_sha}{m.group(3)}{comment_tail}{line_ending}", [old_pin]


def collect_doc_hub_pins(text: str, *, strict: bool = False) -> set[str]:
    """Read all Hub caller & Hub `actions/checkout` pin values directly from parsed YAML AST."""
    try:
        doc = yamlsub.loads(text)
    except (ValueError, yamlsub.YamlSubsetError) as exc:
        if strict and "haigeerlab/autopilot-hub" in text:
            raise ValueError(f"YAML 解析失败：{exc}") from exc
        return set()
    if not isinstance(doc, dict):
        if strict and "haigeerlab/autopilot-hub" in text:
            raise ValueError("YAML 根节点必须为映射")
        return set()
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return set()
    pins: set[str] = set()
    for jcfg in jobs.values():
        if not isinstance(jcfg, dict):
            continue
        uses = str(jcfg.get("uses") or "").strip()
        upin = _extract_hub_workflow_uses_pin(uses)
        if upin is not None:
            pins.add(upin)
            with_blk = jcfg.get("with")
            if isinstance(with_blk, dict):
                href = str(with_blk.get("hub_ref") or "").strip()
                if _PIN_VALUE_RE.fullmatch(href):
                    pins.add(href)
        steps = jcfg.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, dict):
                    continue
                s_uses = str(step.get("uses") or "").split("@", 1)[0].strip()
                if s_uses != "actions/checkout":
                    continue
                s_with = step.get("with")
                if not isinstance(s_with, dict):
                    continue
                if str(s_with.get("repository") or "").strip() == "haigeerlab/autopilot-hub":
                    rpin = str(s_with.get("ref") or "").strip()
                    if _PIN_VALUE_RE.fullmatch(rpin):
                        pins.add(rpin)
    return pins


def collect_workflow_pins(text: str, *, strict: bool = False) -> set[str]:
    """Collect all YAML-verified Hub workflow caller pins and `actions/checkout` Hub pins."""
    ops, hub_caller_jobs, checkout_jobs = _locate_workflow_pin_ops(text, strict=strict)
    if not ops:
        return set()
    lines = text.splitlines(keepends=True)
    pins: set[str] = set()
    for line_no, (op_kind, key, is_inline) in ops.items():
        if 1 <= line_no <= len(lines):
            _, line_pins = _apply_line_pin_op(
                lines[line_no - 1], line_no, op_kind, key, is_inline, None, hub_caller_jobs, checkout_jobs
            )
            pins.update(line_pins)
    return pins


def rewrite_workflow_pins(text: str, hub_sha: str, *, strict: bool = False) -> str:
    """Rewrite only YAML-verified Hub caller and `actions/checkout` Hub pins."""
    ops, hub_caller_jobs, checkout_jobs = _locate_workflow_pin_ops(text, strict=strict)
    if not ops:
        return text
    lines = text.splitlines(keepends=True)
    for line_no, (op_kind, key, is_inline) in ops.items():
        if 1 <= line_no <= len(lines):
            lines[line_no - 1], _ = _apply_line_pin_op(
                lines[line_no - 1], line_no, op_kind, key, is_inline, hub_sha, hub_caller_jobs, checkout_jobs
            )
    return "".join(lines)


def _validate_hub_caller_jobs(
    jobs: dict[str, Any],
    rel: str,
    expected_wf: str | None,
    expected_hub_sha: str | None,
) -> tuple[bool, str, list[tuple[str, str]]]:
    hub_jobs: list[tuple[str, str]] = []
    errors: list[str] = []
    for jid, jcfg in jobs.items():
        if not isinstance(jcfg, dict):
            continue
        uses = str(jcfg.get("uses") or "")
        if not uses.startswith(HUB_WORKFLOW_PREFIX):
            continue
        if "@" not in uses:
            errors.append(f"job {jid} uses 缺少 @<40-hex>")
            continue
        uses_ref = uses.rsplit("@", 1)[1].strip()
        with_blk = jcfg.get("with") or {}
        hub_ref = str(with_blk.get("hub_ref") or "").strip() if isinstance(with_blk, dict) else ""
        if not SHA40_RE.fullmatch(uses_ref):
            errors.append(f"job {jid} uses 未钉死 40 位 SHA（{uses_ref!r}）")
            continue
        if not SHA40_RE.fullmatch(hub_ref):
            errors.append(f"job {jid} hub_ref 未钉死 40 位 SHA（{hub_ref!r}）")
            continue
        if uses_ref != hub_ref:
            errors.append(f"job {jid} uses ({uses_ref}) != hub_ref ({hub_ref})")
            continue
        hub_jobs.append((str(jid), uses_ref))
    if errors:
        return False, f"{rel}：{'; '.join(errors)}", hub_jobs
    if not hub_jobs:
        return False, f"{rel} 未调用预期的 {expected_wf or 'autopilot-hub reusable workflow'}", hub_jobs
    if expected_wf:
        called_targets = {str(jobs[jid].get("uses") or "").split("@", 1)[0] for jid, _ in hub_jobs}
        if expected_wf not in called_targets:
            return False, f"{rel} 未调用预期的 {expected_wf}（实际为 {sorted(called_targets)}）", hub_jobs
    unique_refs = {ref for _, ref in hub_jobs}
    if len(unique_refs) > 1:
        return False, f"{rel} 各 job SHA 不一致：{sorted(unique_refs)}", hub_jobs
    if expected_hub_sha and unique_refs != {expected_hub_sha}:
        return False, f"{rel} 钉住的 SHA {sorted(unique_refs)} 与目标 {expected_hub_sha} 不一致", hub_jobs
    return True, f"{rel} 已钉住有效 SHA", hub_jobs


def _validate_rules_caller_doc(
    doc: Any,
    rel: str,
    expected_wf: str,
    expected_hub_sha: str | None,
) -> tuple[bool, str]:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return False, f"{rel} 缺少 jobs 定义"
    ok, msg, hub_jobs = _validate_hub_caller_jobs(jobs, rel, expected_wf, expected_hub_sha)
    if not ok:
        return False, msg
    if not _has_pr_trigger(doc.get("on") if isinstance(doc, dict) else None):
        return False, f"{rel} 缺少有效 pull_request 触发器或存在禁止的分支/路径过滤器"
    if "permissions" not in doc or doc.get("permissions") != {}:
        return False, f"{rel} 顶层 permissions 必须显式收紧为 {{}}"
    rules_jids = [
        jid for jid, _ in hub_jobs
        if str(jobs[jid].get("uses") or "").split("@", 1)[0] == expected_wf
    ]
    if not rules_jids:
        return False, f"{rel} rules caller 无效：无可用 job"
    for jid in rules_jids:
        jcfg = jobs[jid]
        if jcfg.get("permissions") != RULES_REQUIRED_PERMISSIONS:
            return False, f"{rel} job {jid} permissions 必须严格为 {RULES_REQUIRED_PERMISSIONS}"
        if jcfg.get("needs"):
            return False, f"{rel} job {jid} 不得设置 needs 依赖"
        if not _is_valid_rules_if(jcfg.get("if")):
            return False, f"{rel} job {jid} 的 if 条件未保证在 PR 事件执行"
    return True, f"{rel} 已钉住有效 SHA"


def _is_static_false_if(val: Any) -> bool:
    if val is False:
        return True
    s = str(val or "").strip().lower()
    if s == "false":
        return True
    return bool(re.fullmatch(r"\$\{\{\s*false\s*\}\}", s))


def _has_pr_trigger(on_blk: Any) -> bool:
    if on_blk == "pull_request":
        return True
    if isinstance(on_blk, list):
        return "pull_request" in on_blk
    if isinstance(on_blk, dict) and "pull_request" in on_blk:
        pr_cfg = on_blk["pull_request"]
        if pr_cfg is None or pr_cfg == {}:
            return True
        if not isinstance(pr_cfg, dict):
            return False
        if any(k in pr_cfg for k in ("branches", "branches-ignore", "paths", "paths-ignore", "tags", "tags-ignore")):
            return False
        if "types" in pr_cfg:
            types = pr_cfg["types"]
            if not isinstance(types, list) or not all(isinstance(t, str) for t in types):
                return False
            return {"opened", "synchronize"}.issubset(set(types))
        return True
    return False


def _is_hub_self_repo(root: Path) -> bool:
    """Identify autopilot-hub itself via exact git origin host+slug + hub markers."""
    if not (root / "rules" / "t4_guard.py").is_file() or not (root / "standard-target.json").is_file():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    parsed = _parse_github_repo_slug(proc.stdout)
    if parsed != ("github.com", "haigeerlab/autopilot-hub"):
        return False
    wf = root / ".github" / "workflows" / "t4-guard.yml"
    if not wf.is_file():
        return False
    try:
        doc = yamlsub.load(wf)
    except (OSError, ValueError):
        return False
    on_blk = doc.get("on") if isinstance(doc, dict) else None
    return isinstance(on_blk, dict) and "workflow_call" in on_blk


class GitHubForgeAdapter:
    """GitHub forge behavior: `.github/autopilot.yml`, caller workflows & T4 CI guard."""

    name = "github"
    governance_relpath = ".github/autopilot.yml"
    allowed_merge_modes = ("human", "auto")
    manual_only = False
    managed_workflow_relpaths = (
        ".github/workflows/t4-guard.yml",
        ".github/workflows/autopilot-rules.yml",
    )
    expected_workflow_targets = {
        ".github/workflows/t4-guard.yml": "haigeerlab/autopilot-hub/.github/workflows/t4-guard.yml",
        ".github/workflows/autopilot-rules.yml": "haigeerlab/autopilot-hub/.github/workflows/rules.yml",
    }

    def render_caller_workflows(self, hub_sha: str) -> dict[str, str]:
        t4_yml = (
            "# Generated by `autopilot init`. Pin BOTH refs to the same 40-char hub SHA.\n"
            "name: t4-guard\n\n"
            "on:\n"
            "  pull_request:\n"
            "    types: [opened, synchronize, reopened, edited, ready_for_review, converted_to_draft, auto_merge_enabled, auto_merge_disabled]\n"
            "  pull_request_review:\n"
            "    types: [submitted, edited, dismissed]\n"
            "  # Only reads PR metadata/comments via trusted base_sha + pinned hub; never checks out or executes PR head code.\n"
            "  issue_comment: # zizmor: ignore[dangerous-triggers]\n"
            "    types: [created, edited, deleted]\n\n"
            "permissions: {}\n\n"
            "jobs:\n"
            "  t4-guard:\n"
            "    permissions:\n"
            "      contents: read\n"
            "      pull-requests: read\n"
            "      issues: read\n"
            "      statuses: write\n"
            f"    uses: haigeerlab/autopilot-hub/.github/workflows/t4-guard.yml@{hub_sha}\n"
            "    with:\n"
            f"      hub_ref: {hub_sha}\n"
        )
        rules_yml = (
            "# Generated by `autopilot init`. Pin BOTH refs to the same 40-char hub SHA.\n"
            "name: autopilot-rules\n\n"
            "on:\n"
            "  pull_request:\n"
            "    types: [opened, synchronize, reopened, edited, ready_for_review]\n\n"
            "permissions: {}\n\n"
            "jobs:\n"
            "  rules:\n"
            "    permissions:\n"
            "      contents: read\n"
            "      checks: write\n"
            "      pull-requests: read\n"
            f"    uses: haigeerlab/autopilot-hub/.github/workflows/rules.yml@{hub_sha}\n"
            "    with:\n"
            f"      hub_ref: {hub_sha}\n"
        )
        return {
            ".github/workflows/t4-guard.yml": t4_yml,
            ".github/workflows/autopilot-rules.yml": rules_yml,
        }

    def validate_embedded_rules_text(
        self,
        text: str,
        *,
        expected_hub_sha: str | None = None,
    ) -> tuple[bool, str]:
        ci_rel = ".github/workflows/ci.yml"
        expected_wf = self.expected_workflow_targets[".github/workflows/autopilot-rules.yml"]
        try:
            doc = yamlsub.loads(text)
        except yamlsub.YamlSubsetError as exc:
            return False, f"{ci_rel} YAML 解析失败：{exc}"
        return _validate_rules_caller_doc(doc, ci_rel, expected_wf, expected_hub_sha)

    def plan_pin_rewrite(self, text: str, hub_sha: str, *, strict: bool = True) -> str:
        if "haigeerlab/autopilot-hub" not in text:
            return text
        return rewrite_workflow_pins(text, hub_sha, strict=strict)

    def inspect_embedded_rules_ci(
        self,
        root: Path,
        *,
        expected_hub_sha: str | None = None,
    ) -> tuple[str, str | None]:
        """Inspect `.github/workflows/ci.yml` for an embedded `rules.yml` caller.

        Returns `(status, detail)` where `status` is one of `"absent"`, `"valid"`, `"invalid"`.
        """
        ci_rel = ".github/workflows/ci.yml"
        ci_wf = root / ci_rel
        if not ci_wf.is_file():
            return "absent", None
        expected_wf = self.expected_workflow_targets[".github/workflows/autopilot-rules.yml"]
        try:
            text = ci_wf.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return "invalid", f"{ci_rel} 读取失败：{exc}"
        try:
            doc = yamlsub.loads(text)
        except yamlsub.YamlSubsetError as exc:
            if expected_wf in text:
                return "invalid", f"{ci_rel} YAML 解析失败：{exc}"
            return "absent", None
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        if not isinstance(jobs, dict):
            return "absent", None
        has_rules_caller = any(
            isinstance(jcfg, dict)
            and str(jcfg.get("uses") or "").strip().split("@", 1)[0] == expected_wf
            for jcfg in jobs.values()
        )
        if not has_rules_caller:
            return "absent", None
        ok, detail = _validate_rules_caller_doc(doc, ci_rel, expected_wf, expected_hub_sha)
        return ("valid" if ok else "invalid"), detail

    def plan_pin_sync_with_originals(
        self,
        root: Path,
        hub_sha: str,
    ) -> tuple[list[tuple[Path, str, str]], dict[Path, bytes | None]]:
        """Plan atomic pin updates and snapshot raw original bytes for optimistic concurrency verification."""
        gh_dir = root / ".github"
        if gh_dir.is_symlink():
            raise ValueError(".github 目录为符号链接，拒绝修改")
        wf_dir = gh_dir / "workflows"
        if wf_dir.is_symlink():
            raise ValueError(".github/workflows 目录为符号链接，拒绝修改")
        if not wf_dir.is_dir():
            return [], {}
        _assert_no_symlink_path(root, wf_dir)
        planned: list[tuple[Path, str, str]] = []
        originals: dict[Path, bytes | None] = {}
        for path in sorted(wf_dir.glob("*.y*ml")):
            _assert_no_symlink_path(root, path)
            rel = path.relative_to(root).as_posix()
            raw_bytes = path.read_bytes()
            text = raw_bytes.decode("utf-8")
            try:
                new_text = self.plan_pin_rewrite(text, hub_sha, strict=True)
                unaligned = collect_doc_hub_pins(new_text, strict=True) - {hub_sha}
                rem = collect_workflow_pins(new_text, strict=True) - {hub_sha}
            except ValueError as exc:
                raise ValueError(f"{rel} 包含 autopilot-hub 引用但无法安全解析/同步：{exc}") from exc
            if unaligned or rem:
                raise ValueError(f"{rel} 存在无法对齐目标 SHA 的 Hub pin：{sorted(unaligned | rem)}")
            if new_text != text:
                planned.append((path, rel, new_text))
                originals[path] = raw_bytes
        return planned, originals

    def plan_pin_sync(self, root: Path, hub_sha: str) -> list[tuple[Path, str, str]]:
        """Plan atomic pin updates across all `.github/workflows/*.y*ml` files fail-closed."""
        planned, _ = self.plan_pin_sync_with_originals(root, hub_sha)
        return planned

    def sync_pins(self, root: Path, hub_sha: str) -> list[str]:
        planned, originals = self.plan_pin_sync_with_originals(root, hub_sha)
        apply_atomic_writes(
            [(path, new_text) for path, _, new_text in planned],
            root=root,
            expected_originals=originals,
        )
        return [rel for _, rel, _ in planned]

    def doctor_checks(
        self,
        root: Path,
        gov: dict[str, Any],
        expected_hub_sha: str | None = None,
    ) -> list[dict[str, str]]:
        checks: list[dict[str, str]] = []
        is_hub_self = _is_hub_self_repo(root)
        workflow_pairs = (
            (
                (".github/workflows/self-t4-guard.yml", "t4-guard"),
                (".github/workflows/self-rules.yml", "autopilot-rules"),
            )
            if is_hub_self
            else tuple((rel, rel) for rel in self.managed_workflow_relpaths)
        )
        for rel, logical_role in workflow_pairs:
            cid = f"forge:{Path(rel).stem}"
            p = root / rel
            if not p.is_file():
                if not is_hub_self and logical_role == ".github/workflows/autopilot-rules.yml":
                    emb_state, emb_detail = self.inspect_embedded_rules_ci(root, expected_hub_sha=expected_hub_sha)
                    if emb_state == "valid":
                        checks.append({"id": cid, "status": "ok", "detail": emb_detail or ".github/workflows/ci.yml 已钉住有效 SHA"})
                        continue
                    if emb_state == "invalid":
                        checks.append({"id": cid, "status": "fail", "detail": emb_detail or ".github/workflows/ci.yml 内嵌 rules 配置无效"})
                        continue
                checks.append({"id": cid, "status": "missing", "detail": f"缺少 caller workflow：{rel}"})
                continue
            text = p.read_text(encoding="utf-8")
            try:
                doc = yamlsub.loads(text)
            except yamlsub.YamlSubsetError as exc:
                checks.append({"id": cid, "status": "fail", "detail": f"{rel} YAML 解析失败：{exc}"})
                continue
            jobs = doc.get("jobs") if isinstance(doc, dict) else None
            if not isinstance(jobs, dict):
                checks.append({"id": cid, "status": "fail", "detail": f"{rel} 缺少 jobs 定义"})
                continue
            if is_hub_self and logical_role == "autopilot-rules":
                if not _has_pr_trigger(doc.get("on") if isinstance(doc, dict) else None):
                    checks.append({"id": cid, "status": "fail", "detail": f"{rel} 缺少 pull_request 触发器"})
                    continue
                rules_wf = root / ".github" / "workflows" / "rules.yml"
                rules_valid = False
                if rules_wf.is_file():
                    try:
                        rules_doc = yamlsub.load(rules_wf)
                        rules_on = rules_doc.get("on") if isinstance(rules_doc, dict) else None
                        rules_jobs = rules_doc.get("jobs") if isinstance(rules_doc, dict) else None
                        active_callee_jobs = (
                            [
                                rjid
                                for rjid, rjcfg in rules_jobs.items()
                                if isinstance(rjcfg, dict) and not _is_static_false_if(rjcfg.get("if"))
                            ]
                            if isinstance(rules_jobs, dict)
                            else []
                        )
                        rules_valid = isinstance(rules_on, dict) and "workflow_call" in rules_on and bool(active_callee_jobs)
                    except (OSError, ValueError):
                        rules_valid = False
                if not rules_valid:
                    checks.append({"id": cid, "status": "fail", "detail": f"{rel} 引用的本地 .github/workflows/rules.yml 不存在或未声明 workflow_call"})
                    continue
                active_local_rules = [
                    jid
                    for jid, jcfg in jobs.items()
                    if isinstance(jcfg, dict)
                    and str(jcfg.get("uses") or "").strip() == "./.github/workflows/rules.yml"
                    and not _is_static_false_if(jcfg.get("if"))
                ]
                if active_local_rules:
                    checks.append({"id": cid, "status": "ok", "detail": f"{rel} 已接入本地 rules.yml 自检"})
                    continue
                checks.append({"id": cid, "status": "fail", "detail": f"{rel} 未启用有效的本地 rules.yml 自检 job"})
                continue

            target_key = (
                ".github/workflows/t4-guard.yml"
                if logical_role in (".github/workflows/t4-guard.yml", "t4-guard")
                else ".github/workflows/autopilot-rules.yml"
                if logical_role in (".github/workflows/autopilot-rules.yml", "autopilot-rules")
                else rel
            )
            expected_wf = self.expected_workflow_targets.get(target_key)
            ok_jobs, msg_jobs, hub_jobs = _validate_hub_caller_jobs(jobs, rel, expected_wf, expected_hub_sha)
            if not ok_jobs:
                checks.append({"id": cid, "status": "fail", "detail": msg_jobs})
                continue
            if expected_wf and logical_role in (".github/workflows/t4-guard.yml", "t4-guard"):
                on_blk = doc.get("on") if isinstance(doc, dict) else None
                if not isinstance(on_blk, dict):
                    checks.append({"id": cid, "status": "fail", "detail": f"{rel} 缺少有效 on: 触发器配置"})
                    continue
                req_events = {
                    "pull_request": {"synchronize", "auto_merge_enabled"},
                    "pull_request_review": {"submitted", "dismissed"},
                    "issue_comment": {"created", "edited", "deleted"},
                }
                missing_ev: list[str] = []
                for ev_name, req_types in req_events.items():
                    ev_cfg = on_blk.get(ev_name)
                    if not isinstance(ev_cfg, dict):
                        missing_ev.append(ev_name)
                    else:
                        ev_types = set(ev_cfg.get("types") or []) if isinstance(ev_cfg.get("types"), list) else set()
                        if not req_types.issubset(ev_types):
                            missing_ev.append(f"{ev_name}({','.join(sorted(req_types - ev_types))})")
                        elif ev_name == "pull_request" and any(
                            k in ev_cfg for k in ("branches", "branches-ignore", "paths", "paths-ignore", "tags", "tags-ignore")
                        ):
                            missing_ev.append("pull_request(forbidden-filter)")
                if missing_ev:
                    checks.append({"id": cid, "status": "fail", "detail": f"{rel} 缺少关键 T4 触发器：{', '.join(missing_ev)}"})
                    continue
                disabled_jobs = [
                    jid for jid, _ in hub_jobs
                    if _is_static_false_if(jobs[jid].get("if"))
                ]
                if disabled_jobs:
                    checks.append({"id": cid, "status": "fail", "detail": f"{rel} 中调用 job 被条件禁用：{', '.join(disabled_jobs)}"})
                    continue
            checks.append({"id": cid, "status": "ok", "detail": msg_jobs})
        return checks
