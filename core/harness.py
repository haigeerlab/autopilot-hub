"""Read-only optional probe for `arch-harness` (`.harness/manifest.json`).

Stdlib only; Python 3.9+ compatible.
Zero subprocess execution and zero hard dependency on `arch-harness`.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

MANIFEST_REL = ".harness/manifest.json"
MAX_MANIFEST_BYTES = 262144
KNOWN_STAGES = ("module", "milestone", "final")


def _invalid_info(error: str, *, cli_available: bool) -> dict[str, Any]:
    return {
        "present": True,
        "manifestPath": MANIFEST_REL,
        "valid": False,
        "error": error,
        "cliAvailable": cli_available,
        "testPlanPresent": False,
        "recommendedCommands": [],
    }


def _has_regular_test_plan(root: Path) -> bool:
    docs_dir = root / "docs"
    if docs_dir.is_symlink():
        return False
    plan_path = docs_dir / "TEST-PLAN.md"
    return not plan_path.is_symlink() and plan_path.is_file()


def probe_arch_harness(repo_dir: str | Path) -> dict[str, Any] | None:
    """Inspect `.harness/manifest.json` read-only; return None when absent."""
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        return None

    harness_dir = root / ".harness"
    manifest = harness_dir / "manifest.json"

    if harness_dir.is_symlink():
        return _invalid_info(".harness 为符号链接，跳过读取", cli_available=shutil.which("arch-harness") is not None)
    if not manifest.is_symlink() and not manifest.exists():
        return None
    cli_available = shutil.which("arch-harness") is not None
    if manifest.is_symlink():
        return _invalid_info(".harness/manifest.json 为符号链接，跳过读取", cli_available=cli_available)
    if not manifest.is_file():
        return _invalid_info(".harness/manifest.json 不是普通文件", cli_available=cli_available)

    try:
        if manifest.stat().st_size > MAX_MANIFEST_BYTES:
            return _invalid_info(
                f".harness/manifest.json 超过大小上限（{MAX_MANIFEST_BYTES} 字节）",
                cli_available=cli_available,
            )
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _invalid_info(f"解析失败：{exc}", cli_available=cli_available)

    if not isinstance(data, dict):
        return _invalid_info("顶层 JSON 必须为对象", cli_available=cli_available)

    gates = data.get("gates")
    deferred_gates: list[str] = []
    stage_counts: dict[str, int] = {stage: 0 for stage in KNOWN_STAGES}
    gate_count = 0
    if isinstance(gates, dict):
        gate_count = len(gates)
        for name, cfg in sorted(gates.items()):
            if not isinstance(cfg, dict):
                continue
            if cfg.get("status") == "deferred":
                deferred_gates.append(str(name))
            stage = cfg.get("stage", "module")
            if isinstance(stage, str) and stage in stage_counts:
                stage_counts[stage] += 1

    recommended = ["arch-harness check --json"]
    if stage_counts["milestone"] > 0:
        recommended.append("arch-harness check --stage milestone --json")
    if stage_counts["final"] > 0:
        recommended.append("arch-harness check --stage final --json")
    recommended.append("arch-harness evolve --json")

    return {
        "present": True,
        "manifestPath": MANIFEST_REL,
        "valid": True,
        "schemaVersion": data.get("schemaVersion"),
        "cliAvailable": cli_available,
        "testPlanPresent": _has_regular_test_plan(root),
        "gateCount": gate_count,
        "deferredGates": deferred_gates,
        "stageCounts": stage_counts,
        "recommendedCommands": recommended,
    }


def build_doctor_check(harness_info: dict[str, Any] | None) -> dict[str, str] | None:
    """Convert a probe result into a non-blocking `lifecycle_doctor` check entry."""
    if harness_info is None:
        return None
    if not harness_info.get("valid"):
        return {
            "id": "harness:arch-harness",
            "status": "warn",
            "detail": f"检测到 .harness/manifest.json 但读取/解析异常（{harness_info.get('error')}），跳过联动（不阻塞）",
        }
    plan_label = "含 docs/TEST-PLAN.md" if harness_info.get("testPlanPresent") else "无 docs/TEST-PLAN.md"
    deferred = harness_info.get("deferredGates") or []
    summary = f"gates={harness_info.get('gateCount', 0)}, deferred={len(deferred)}, {plan_label}"
    if not harness_info.get("cliAvailable"):
        return {
            "id": "harness:arch-harness",
            "status": "warn",
            "detail": f"检测到 .harness/manifest.json（{summary}），但 PATH 未找到 arch-harness CLI（不阻塞）",
        }
    cmds = " / ".join(harness_info.get("recommendedCommands") or [])
    return {
        "id": "harness:arch-harness",
        "status": "ok",
        "detail": f"检测到 .harness/manifest.json（{summary}）；可按需执行 {cmds}",
    }
