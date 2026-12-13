"""Autopilot lifecycle commands (`init`, `doctor`, `upgrade`, `sync-pin`, `teardown`).

Spec: `spec/autopilot-plugin-cli.md`. Stdlib only; Python 3.9+ compatible.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from adapters.forge import get_forge_adapter
from adapters.forge.github import HUB_REF_RE, HUB_USES_RE
from adapters.project import get_project_adapter
from checkup import yamlsub
from core.config import (
    ConfigError,
    GOVERNANCE_FILES,
    LEGACY_INTERFACE_FILE,
    LEGACY_RISK_FILES,
    _validate_governance_schema,
    effective_takeover,
    load_governance,
)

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
    other_forge = "gitlab" if chosen_forge == "github" else "github"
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
        _validate_governance_schema(raw_doc, chosen_forge)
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

    return {
        "ok": True,
        "command": "init",
        "forge": chosen_forge,
        "template": chosen_tpl,
        "profile": profile,
        "hub_sha": resolved_sha,
        "written": written,
    }


def lifecycle_doctor(
    repo_dir: str | Path,
    *,
    expected_hub_sha: str | None = None,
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

    ok = all(c["status"] not in {"fail", "missing"} for c in checks)
    return {
        "ok": ok,
        "command": "doctor",
        "forge": gov["forge"],
        "template": gov["template"],
        "enabled": gov["enabled"],
        "takeover": takeover,
        "checks": checks,
        "summary": "doctor 检查通过" if ok else "doctor 检查发现待修复项",
    }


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
    updated = f_adapter.sync_pins(root, sha)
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

    if not dry_run:
        updated_pins = f_adapter.sync_pins(root, resolved_sha)
        actions.extend(f"sync-pin:{p}" for p in updated_pins)
        for rel, content in f_adapter.render_caller_workflows(resolved_sha).items():
            wf = root / rel
            if not wf.exists():
                wf.parent.mkdir(parents=True, exist_ok=True)
                wf.write_text(content, encoding="utf-8")
                actions.append(f"create:{rel}")
    else:
        wf_dir = root / ".github" / "workflows"
        if f_adapter.name == "github":
            for rel in f_adapter.managed_workflow_relpaths:
                if not (root / rel).exists():
                    actions.append(f"create:{rel}")
            if wf_dir.is_dir():
                for path in sorted(wf_dir.glob("*.y*ml")):
                    text = path.read_text(encoding="utf-8")
                    pins = {m.group(2) for m in HUB_USES_RE.finditer(text)} | {m.group(2) for m in HUB_REF_RE.finditer(text)}
                    if pins and pins != {resolved_sha}:
                        actions.append(f"sync-pin:{path.relative_to(root).as_posix()}")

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
