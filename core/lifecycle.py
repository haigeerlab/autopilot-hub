"""Autopilot lifecycle commands (`init`, `doctor`, `upgrade`, `sync-pin`, `teardown`).

Spec: `spec/autopilot-plugin-cli.md`. Stdlib only; Python 3.9+ compatible.
"""
from __future__ import annotations

import importlib
import json
import os
import re
from pathlib import Path
from typing import Any

from adapters.forge import get_forge_adapter
from adapters.forge.github import _assert_no_symlink_path, apply_atomic_writes
from adapters.project import get_project_adapter
from checkup import yamlsub
from core.config import ConfigError, GOVERNANCE_FILES, LEGACY_INTERFACE_FILE, LEGACY_RISK_FILES, _validate_governance_schema, effective_takeover, load_governance
from core.harness import build_doctor_check, probe_arch_harness

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
HUB_ROOT = Path(__file__).resolve().parents[1]


class LifecycleError(ValueError):
    """Raised when lifecycle operation parameters or repository state are invalid."""


PRE_V2_BASELINE_SHA = "b34560f8d398cd946f2fc3f0cd7526d336f59a01"


def default_hub_sha() -> str | None:
    target = HUB_ROOT / "standard-target.json"
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    sha = str((data or {}).get("hub_target") or "").strip()
    if not SHA40_RE.fullmatch(sha) or sha == PRE_V2_BASELINE_SHA:
        return None
    return sha


def _validate_sha(hub_sha: str | None) -> str:
    sha = (hub_sha or default_hub_sha() or "").strip()
    if not SHA40_RE.fullmatch(sha):
        raise LifecycleError("请显式传入 40 位 --hub-sha（当前 standard-target.json 尚未升级到含 t4-guard 的发布基线）")
    return sha


def _detect_forge(root: Path, forge: str | None) -> str:
    if forge:
        return str(forge).strip().lower()
    if (root / ".gitlab" / "autopilot.yml").is_file() or (root / ".gitlab-ci.yml").is_file():
        return "gitlab"
    return "github"


def _detect_template(root: Path, template: str | None) -> str:
    if template:
        return str(template).strip().lower()
    if (root / "plugins").is_dir():
        return "plugin"
    if (root / "package.json").is_file():
        return "frontend"
    return "service"


def lifecycle_init(
    repo_dir: str | Path,
    *,
    forge: str | None = None,
    template: str | None = None,
    profile: str = "lite",
    hub_sha: str | None = None,
    force: bool = False,
    with_constraints: bool = False,
) -> dict[str, Any]:
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        raise LifecycleError(f"仓库目录不存在：{root}")
    chosen_forge = _detect_forge(root, forge)
    chosen_tpl = _detect_template(root, template)
    resolved_sha = _validate_sha(hub_sha)

    try:
        f_adapter = get_forge_adapter(chosen_forge)
        p_adapter = get_project_adapter(chosen_tpl)
    except ValueError as exc:
        raise LifecycleError(str(exc)) from exc

    # Fail-closed preflight: forbid cross-forge conflict and unhandled legacy dual-source
    other_forge = "gitlab" if chosen_forge in ("github", "local") else "github"
    other_gov = root / GOVERNANCE_FILES[other_forge]
    if other_gov.exists():
        raise LifecycleError(f"冲突：仓库已存在另一平台的治理文件 {GOVERNANCE_FILES[other_forge]}，请先清理或移除")

    legacy_present = [
        rel for rel in (*LEGACY_RISK_FILES, LEGACY_INTERFACE_FILE)
        if (root / rel).exists()
    ]
    if legacy_present:
        raise LifecycleError(
            f"冲突：仓库仍保留旧版配置 {', '.join(legacy_present)}；"
            "请先迁移删除旧文件，或在手动配置中显式启用 migration_mode: true 后再执行 init"
        )

    gov_text = p_adapter.render_governance_yaml(root, forge=chosen_forge, profile=profile)
    try:
        raw_doc = yamlsub.loads(gov_text)
        _validate_governance_schema(raw_doc, "github" if chosen_forge == "local" else chosen_forge)
    except (ConfigError, yamlsub.YamlSubsetError, ValueError) as exc:
        raise LifecycleError(f"生成的候选治理配置未通过校验：{exc}") from exc

    gov_path = root / f_adapter.governance_relpath
    written: list[str] = []
    if force or not gov_path.exists():
        gov_path.parent.mkdir(parents=True, exist_ok=True)
        gov_path.write_text(gov_text, encoding="utf-8")
        written.append(f_adapter.governance_relpath)

    for rel, content in f_adapter.render_caller_workflows(resolved_sha).items():
        wf_path = root / rel
        if force or not wf_path.exists():
            wf_path.parent.mkdir(parents=True, exist_ok=True)
            wf_path.write_text(content, encoding="utf-8")
            written.append(rel)

    if with_constraints:
        constraints_path = root / "CONSTRAINTS.md"
        # Existing CONSTRAINTS.md (including symlink) must never be overwritten even with force=True.
        if not (constraints_path.exists() or constraints_path.is_symlink()):
            constraints_path.write_text(p_adapter.render_constraints_md(), encoding="utf-8")
            written.append("CONSTRAINTS.md")

    return {
        "ok": True,
        "command": "init",
        "forge": chosen_forge,
        "template": chosen_tpl,
        "profile": profile,
        "hub_sha": resolved_sha,
        "written": written,
    }


def _strip_toml_comment_outside_quotes(line: str) -> str:
    """Strip `#` comments outside quoted strings; raise ValueError on unclosed quotes."""
    in_q: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if in_q == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
        elif in_q == "'":
            if ch == "'":
                in_q = None
        else:
            if ch in ('"', "'"):
                in_q = ch
            elif ch == "#":
                return line[:idx].strip()
    if in_q is not None:
        raise ValueError("unclosed TOML string")
    return line.strip()


def _parse_toml_scalar_py39(raw: str) -> Any:
    s = raw.strip()
    if not s:
        raise ValueError("empty TOML value")
    if s in ("true", "false"):
        return s == "true"
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        inner = s[1:-1]
        if s[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return s


def _split_toml_kv_py39(line: str) -> tuple[str, str]:
    in_q: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if in_q == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
        elif in_q == "'":
            if ch == "'":
                in_q = None
        else:
            if ch in ('"', "'"):
                in_q = ch
            elif ch == "=":
                return line[:idx].strip(), line[idx + 1:].strip()
    raise ValueError("missing '=' in TOML assignment")


def _parse_inline_toml_dict_py39(raw: str) -> dict[str, Any]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return {}
    out: dict[str, Any] = {}
    parts: list[str] = []
    cur: list[str] = []
    in_q: str | None = None
    escaped = False
    depth = 0
    for ch in inner:
        if in_q == '"':
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
            continue
        if in_q == "'":
            cur.append(ch)
            if ch == "'":
                in_q = None
            continue
        if ch in ('"', "'"):
            in_q = ch
            cur.append(ch)
        elif ch in "{[":
            depth += 1
            cur.append(ch)
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced inline TOML brackets")
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if in_q is not None or depth != 0:
        raise ValueError("unclosed inline TOML value")
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    for item in parts:
        k, v = _split_toml_kv_py39(item)
        pk = _parse_toml_scalar_py39(k)
        out[pk] = _parse_inline_toml_dict_py39(v) if v.startswith("{") and v.endswith("}") else _parse_toml_scalar_py39(v)
    return out


def _split_toml_table_path_py39(sec: str) -> list[str]:
    """Split a TOML table path like `plugins . \"autopilot@mkt\"` into unquoted segments."""
    segs: list[str] = []
    cur: list[str] = []
    in_q: str | None = None
    escaped = False
    for ch in sec:
        if in_q == '"':
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
            continue
        if in_q == "'":
            cur.append(ch)
            if ch == "'":
                in_q = None
            continue
        if ch in ('"', "'"):
            in_q = ch
            cur.append(ch)
        elif ch == ".":
            part = "".join(cur).strip()
            if not part:
                raise ValueError("empty TOML table path segment")
            segs.append(_parse_toml_scalar_py39(part))
            cur = []
        else:
            cur.append(ch)
    if in_q is not None:
        raise ValueError("unclosed quote in TOML table header")
    tail = "".join(cur).strip()
    if not tail:
        raise ValueError("trailing dot in TOML table header")
    segs.append(_parse_toml_scalar_py39(tail))
    return segs


def _set_nested_toml_value(root: dict[str, Any], path: list[str], val: Any) -> None:
    cur = root
    for seg in path[:-1]:
        nxt = cur.get(seg)
        if nxt is None:
            nxt = {}
            cur[seg] = nxt
        elif not isinstance(nxt, dict):
            raise ValueError(f"conflicting non-table segment {seg!r}")
        cur = nxt
    cur[path[-1]] = val


def _toml_bracket_delta(fragment: str) -> int:
    """Count `[` minus `]` outside quotes/comments in a TOML line fragment."""
    delta = 0
    in_q: str | None = None
    escaped = False
    for ch in fragment:
        if in_q == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
        elif in_q == "'":
            if ch == "'":
                in_q = None
        else:
            if ch in ('"', "'"):
                in_q = ch
            elif ch == "#":
                break
            elif ch == "[":
                delta += 1
            elif ch == "]":
                delta -= 1
    return delta


def _parse_codex_tables(text: str, *, force_fallback: bool = False) -> dict[str, dict[str, Any]]:
    """Parse Codex config.toml into `(plugins, hooks_state)` using stdlib tomllib on 3.11+ or strict fallback."""
    if not force_fallback:
        try:
            tomllib_mod = importlib.import_module("tomllib")
            doc = tomllib_mod.loads(text)
            if not isinstance(doc, dict):
                raise ValueError("TOML root must be table")
            plugins = doc.get("plugins") or {}
            hooks = doc.get("hooks") or {}
            if not isinstance(plugins, dict) or (hooks and not isinstance(hooks, dict)):
                raise ValueError("invalid plugins/hooks table")
            state = hooks.get("state") or {} if isinstance(hooks, dict) else {}
            if not isinstance(state, dict):
                raise ValueError("invalid hooks.state table")
            return {"plugins": plugins, "hooks_state": state}
        except ModuleNotFoundError:
            pass

    root_doc: dict[str, Any] = {}
    current_path: list[str] = []
    in_ml_delim: str | None = None
    array_depth = 0

    for raw_line in text.splitlines():
        if array_depth > 0:
            array_depth += _toml_bracket_delta(raw_line)
            if array_depth < 0:
                raise ValueError("unbalanced TOML array brackets")
            continue

        if in_ml_delim is not None:
            pos = 0
            while pos < len(raw_line):
                idx = raw_line.find(in_ml_delim, pos)
                if idx == -1:
                    break
                if in_ml_delim == '"""':
                    bs = 0
                    k = idx - 1
                    while k >= 0 and raw_line[k] == "\\":
                        bs += 1
                        k -= 1
                    if bs % 2 == 1:
                        pos = idx + 3
                        continue
                in_ml_delim = None
                rest = _strip_toml_comment_outside_quotes(raw_line[idx + 3:])
                if rest:
                    raise ValueError("unexpected trailing tokens after multiline string")
                break
            continue

        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            cleaned = _strip_toml_comment_outside_quotes(stripped)
            if not cleaned.endswith("]"):
                raise ValueError("unclosed TOML table header")
            is_array = cleaned.startswith("[[") and cleaned.endswith("]]")
            sec = (cleaned[2:-2] if is_array else cleaned[1:-1]).strip()
            current_path = _split_toml_table_path_py39(sec)
            if not is_array and current_path:
                cur = root_doc
                for seg in current_path:
                    nxt = cur.get(seg)
                    if nxt is None:
                        nxt = {}
                        cur[seg] = nxt
                    elif not isinstance(nxt, dict):
                        raise ValueError(f"conflicting table header {seg!r}")
                    cur = nxt
            continue

        raw_key, raw_rhs = _split_toml_kv_py39(stripped)
        key_path = _split_toml_table_path_py39(raw_key)
        for ml in ('"""', "'''"):
            if raw_rhs.startswith(ml):
                tail = raw_rhs[3:]
                close_idx = tail.find(ml)
                if close_idx == -1:
                    in_ml_delim = ml
                    val: Any = ""
                else:
                    after = _strip_toml_comment_outside_quotes(tail[close_idx + 3:])
                    if after:
                        raise ValueError("unexpected tokens after multiline string")
                    val = tail[:close_idx]
                break
        else:
            if raw_rhs.lstrip().startswith("["):
                delta = _toml_bracket_delta(raw_rhs)
                if delta > 0:
                    array_depth = delta
                    val = "[]"
                else:
                    val = _strip_toml_comment_outside_quotes(raw_rhs)
            else:
                rhs_clean = _strip_toml_comment_outside_quotes(raw_rhs)
                if rhs_clean.startswith("{"):
                    if not rhs_clean.endswith("}"):
                        raise ValueError("unsupported multiline/incomplete inline TOML table")
                    val = _parse_inline_toml_dict_py39(rhs_clean)
                else:
                    val = _parse_toml_scalar_py39(rhs_clean)

        if current_path and current_path[0] not in ("plugins", "hooks") and key_path[0] not in ("plugins", "hooks"):
            continue
        _set_nested_toml_value(root_doc, current_path + key_path, val)

    if in_ml_delim is not None or array_depth != 0:
        raise ValueError("unclosed multiline TOML value")
    plugins = root_doc.get("plugins") or {}
    hooks = root_doc.get("hooks") or {}
    if not isinstance(plugins, dict) or (hooks and not isinstance(hooks, dict)):
        raise ValueError("invalid plugins/hooks table")
    state = hooks.get("state") or {} if isinstance(hooks, dict) else {}
    if not isinstance(state, dict):
        raise ValueError("invalid hooks.state table")
    return {"plugins": plugins, "hooks_state": state}


def _resolve_default_codex_config_path() -> Path:
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    base = Path(codex_home).expanduser() if codex_home else (Path.home() / ".codex")
    return base / "config.toml"


def _check_codex_hook_status(codex_config_path: Path | None = None) -> dict[str, str] | None:
    """Inspect Codex config.toml hook state fail-closed without guessing private Codex trusted_hash digests."""
    try:
        cfg = codex_config_path if codex_config_path is not None else _resolve_default_codex_config_path()
        if not cfg.is_file():
            return None
        text = cfg.read_text(encoding="utf-8")
    except (OSError, RuntimeError, UnicodeDecodeError):
        return {"id": "host:codex-hook", "status": "warn", "detail": "Codex hook 状态 unknown（无法解析用户目录、读取或解码 config.toml）"}

    try:
        tables = _parse_codex_tables(text)
    except ValueError as exc:
        return {"id": "host:codex-hook", "status": "warn", "detail": f"Codex hook 状态 unknown（config.toml 解析失败：{exc}）"}

    plugins_tbl = tables["plugins"]
    state_tbl = tables["hooks_state"]
    enabled_plugin_ids = [
        pid for pid, kv in plugins_tbl.items()
        if isinstance(pid, str) and pid.startswith("autopilot@") and isinstance(kv, dict) and kv.get("enabled") is True
    ]
    if not enabled_plugin_ids:
        return None

    for pid in sorted(enabled_plugin_ids):
        prefix = f"{pid}:hooks/hooks.json:session_start:"
        matches = [(k, v) for k, v in state_tbl.items() if isinstance(k, str) and k.startswith(prefix) and isinstance(v, dict)]
        if not matches:
            return {
                "id": "host:codex-hook",
                "status": "warn",
                "detail": f"Codex SessionStart hook 处于 pending-approval（{pid} 待终端 /hooks 批准并重启 Codex 桌面端，绝不假报绿）",
            }
        for _, kv in matches:
            if kv.get("enabled") is False:
                return {
                    "id": "host:codex-hook",
                    "status": "warn",
                    "detail": f"Codex SessionStart hook 已禁用（disabled：{pid}）",
                }
            if not str(kv.get("trusted_hash") or "").strip():
                return {
                    "id": "host:codex-hook",
                    "status": "warn",
                    "detail": f"Codex SessionStart hook 处于 pending-approval（缺少 trusted_hash：{pid}）",
                }
    return {
        "id": "host:codex-hook",
        "status": "warn",
        "detail": (
            f"Codex hook 状态 unknown（已检测到 {', '.join(sorted(enabled_plugin_ids))} 存在 hooks.state 历史记录，"
            "Codex 未公开外部指纹复算接口，升级/首次安装后请以终端 /hooks 核验并重启 Codex 桌面端确认，绝不假报绿）"
        ),
    }


def lifecycle_doctor(
    repo_dir: str | Path,
    *,
    expected_hub_sha: str | None = None,
    codex_config_path: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        raise LifecycleError(f"仓库目录不存在：{root}")

    checks: list[dict[str, str]] = []
    try:
        gov = load_governance(root)
    except ConfigError as exc:
        return {
            "ok": False,
            "command": "doctor",
            "forge": _detect_forge(root, None),
            "template": "unknown",
            "checks": [{"id": "config:governance", "status": "fail", "detail": str(exc)}],
            "summary": f"治理配置非法：{exc}",
        }

    if gov is None:
        return {
            "ok": False,
            "command": "doctor",
            "forge": _detect_forge(root, None),
            "template": "unknown",
            "checks": [{"id": "config:governance", "status": "missing", "detail": "缺少 .github/autopilot.yml 或 .gitlab/autopilot.yml"}],
            "summary": "未初始化 autopilot v2 治理配置",
        }

    checks.append({"id": "config:governance", "status": "ok", "detail": f"配置解析通过（profile={gov['profile']}, template={gov['template']}）"})
    takeover = effective_takeover(root)
    checks.append({"id": "config:takeover", "status": "ok", "detail": f"effective={takeover['design']}/{takeover['merge']}/{takeover['release']}"})

    f_adapter = get_forge_adapter(gov["forge"])
    if gov.get("enabled") is False:
        checks.append({"id": "config:enabled", "status": "warn", "detail": "enabled: false（仓库级总开关关闭）"})
    else:
        checks.extend(f_adapter.doctor_checks(root, gov, expected_hub_sha))
    harness_info = probe_arch_harness(root)
    harness_check = build_doctor_check(harness_info)
    if harness_check is not None:
        checks.append(harness_check)

    codex_check = _check_codex_hook_status(Path(codex_config_path) if codex_config_path is not None else None)
    host_ready = True
    if codex_check is not None:
        checks.append(codex_check)
        host_ready = codex_check.get("status") == "ok"

    repo_ok = all(c["status"] not in {"fail", "missing"} for c in checks)
    ok = repo_ok
    if not repo_ok:
        summary = "doctor 检查发现待修复项"
    elif codex_check is not None and not host_ready:
        summary = f"仓库配置检查通过；宿主提醒：{codex_check['detail']}"
    else:
        summary = "doctor 检查通过"
    result: dict[str, Any] = {
        "ok": ok, "repo_ok": repo_ok, "host_ready": host_ready, "command": "doctor",
        "forge": gov["forge"], "template": gov["template"], "enabled": gov["enabled"],
        "takeover": takeover, "checks": checks, "summary": summary,
    }
    if harness_info is not None:
        result["archHarness"] = harness_info
    return result


def lifecycle_sync_pin(
    repo_dir: str | Path,
    *,
    hub_sha: str,
) -> dict[str, Any]:
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        raise LifecycleError(f"仓库目录不存在：{root}")
    if not SHA40_RE.fullmatch((hub_sha or "").strip()):
        raise LifecycleError(f"hub_sha 必须为 40 位小写十六进制 SHA：{hub_sha!r}")
    sha = hub_sha.strip()
    forge = _detect_forge(root, None)
    gov = None
    try:
        gov = load_governance(root)
    except ConfigError:
        gov = None
    if gov:
        forge = gov["forge"]
    f_adapter = get_forge_adapter(forge)
    try:
        updated = f_adapter.sync_pins(root, sha)
    except (ValueError, OSError) as exc:
        raise LifecycleError(str(exc)) from exc
    return {
        "ok": True,
        "command": "sync-pin",
        "forge": forge,
        "hub_sha": sha,
        "updated": updated,
    }


def lifecycle_upgrade(
    repo_dir: str | Path,
    *,
    hub_sha: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        raise LifecycleError(f"仓库目录不存在：{root}")
    resolved_sha = _validate_sha(hub_sha)
    try:
        gov = load_governance(root)
    except ConfigError as exc:
        raise LifecycleError(str(exc)) from exc
    if gov is None:
        raise LifecycleError("仓库尚未初始化 autopilot v2 治理配置")

    f_adapter = get_forge_adapter(gov["forge"])
    actions: list[str] = []

    skip_autopilot_rules = False
    if f_adapter.name == "github" and not (root / ".github" / "workflows" / "autopilot-rules.yml").exists():
        emb_state, emb_detail = f_adapter.inspect_embedded_rules_ci(root, expected_hub_sha=None)
        if emb_state == "invalid":
            raise LifecycleError(f".github/workflows/ci.yml 内嵌 rules 配置无效：{emb_detail}")
        skip_autopilot_rules = emb_state == "valid"

    planned_rewrites: list[tuple[Path, str, str]] = []
    planned_creates: list[tuple[Path, str, str]] = []

    expected_originals: dict[Path, bytes | None] = {}
    if f_adapter.name == "github":
        try:
            planned_rewrites, expected_originals = f_adapter.plan_pin_sync_with_originals(root, resolved_sha)
        except (ValueError, OSError) as exc:
            raise LifecycleError(str(exc)) from exc
        if skip_autopilot_rules:
            ci_path = root / ".github" / "workflows" / "ci.yml"
            ci_planned = next((nt for p, _, nt in planned_rewrites if p == ci_path), None)
            if ci_planned is None:
                try:
                    ci_planned = ci_path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    raise LifecycleError(f"读取 .github/workflows/ci.yml 失败：{exc}") from exc
            ok_post, post_detail = f_adapter.validate_embedded_rules_text(ci_planned, expected_hub_sha=resolved_sha)
            if not ok_post:
                raise LifecycleError(f".github/workflows/ci.yml 升级计划未对齐目标 SHA：{post_detail}")
        for rel, content in f_adapter.render_caller_workflows(resolved_sha).items():
            if skip_autopilot_rules and rel == ".github/workflows/autopilot-rules.yml":
                continue
            wf = root / rel
            try:
                _assert_no_symlink_path(root, wf)
            except ValueError as exc:
                raise LifecycleError(str(exc)) from exc
            if not wf.exists():
                planned_creates.append((wf, rel, content))
                expected_originals[wf] = None

    actions = [f"sync-pin:{rel}" for _, rel, _ in planned_rewrites] + [f"create:{rel}" for _, rel, _ in planned_creates]

    if not dry_run:
        if f_adapter.name == "github":
            write_batch = [(path, new_text) for path, _, new_text in planned_rewrites] + [
                (wf, content) for wf, _, content in planned_creates
            ]
            try:
                apply_atomic_writes(write_batch, root=root, expected_originals=expected_originals)
            except (ValueError, OSError) as exc:
                raise LifecycleError(str(exc)) from exc
        else:
            updated_pins = f_adapter.sync_pins(root, resolved_sha)
            actions.extend(f"sync-pin:{p}" for p in updated_pins)
            for rel, content in f_adapter.render_caller_workflows(resolved_sha).items():
                wf = root / rel
                if not wf.exists():
                    wf.parent.mkdir(parents=True, exist_ok=True)
                    wf.write_text(content, encoding="utf-8")
                    actions.append(f"create:{rel}")

    return {
        "ok": True,
        "command": "upgrade",
        "dry_run": dry_run,
        "forge": gov["forge"],
        "hub_sha": resolved_sha,
        "changed": bool(actions),
        "actions": actions,
    }


def lifecycle_teardown(
    repo_dir: str | Path,
    *,
    remove_workflows: bool = True,
    purge_agent_config: bool = False,
) -> dict[str, Any]:
    """Remove autopilot governance files and managed caller workflows without touching pre-existing custom CI or `.agent/config.json`."""
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        raise LifecycleError(f"仓库目录不存在：{root}")

    removed: list[str] = []
    preserved: list[str] = []
    for rel in GOVERNANCE_FILES.values():
        p = root / rel
        if p.is_file():
            p.unlink()
            removed.append(rel)

    if remove_workflows:
        for rel in (".github/workflows/t4-guard.yml", ".github/workflows/autopilot-rules.yml"):
            p = root / rel
            if not p.is_file():
                continue
            head = p.read_text(encoding="utf-8", errors="replace").lstrip()
            if head.startswith("# Generated by `autopilot init`"):
                p.unlink()
                removed.append(rel)
            else:
                preserved.append(rel)

    if purge_agent_config:
        cfg_path = root / ".agent" / "config.json"
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "takeover" in data:
                    del data["takeover"]
                    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    removed.append(".agent/config.json#takeover")
            except (OSError, json.JSONDecodeError):
                pass

    return {
        "ok": True,
        "command": "teardown",
        "removed": removed,
        "preserved": preserved,
        "agent_config_preserved": not purge_agent_config,
    }
