"""Deterministic local check runner (`core/verify.py`) for `autopilot verify`.

Stdlib only; Python 3.9+ compatible.
Defaults to strictly read-only `--dry-run` (zero subprocesses, zero disk writes).
Only executes checks serially with fail-fast when `--execute` is explicitly requested
in a trusted workspace.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

from core.config import ConfigError, GOVERNANCE_FILES, load_governance
from core.harness import probe_arch_harness

MAX_CAPTURED_CHARS = 65536


def _attach_harness(payload: dict[str, Any], harness_info: dict[str, Any] | None) -> dict[str, Any]:
    if harness_info is not None:
        payload["archHarness"] = harness_info
    return payload


def _scrubbed_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _decode_and_bound(raw: bytes | None) -> str:
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="replace")
    if len(text) <= MAX_CAPTURED_CHARS:
        return text
    return text[-MAX_CAPTURED_CHARS:]


def _build_plan_steps(checks: dict[str, Any], *, quick: bool) -> list[tuple[str, str]]:
    steps: list[tuple[str, str]] = []
    if quick:
        if checks.get("quick"):
            steps.append(("quick", str(checks["quick"])))
        elif checks.get("full"):
            steps.append(("full", str(checks["full"])))
        return steps

    if checks.get("full"):
        steps.append(("full", str(checks["full"])))
    for idx, cmd in enumerate(checks.get("extra_verify") or ()):
        steps.append((f"extra_verify[{idx}]", str(cmd)))
    return steps


def run_verify(
    repo_dir: str | Path,
    *,
    quick: bool = False,
    execute: bool = False,
    capture_output: bool = False,
    shell: str = "/bin/sh",
) -> tuple[dict[str, Any], int]:
    """Plan or serially execute repository verification checks.

    Exit codes:
      0: dry-run succeeded, or all planned checks executed with exit 0.
      1: a check exited non-zero or failed to launch (`OSError`).
      2: invalid/missing/conflicting/disabled governance or empty check plan (zero subprocesses).
    """
    mode = "quick" if quick else "full"
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        msg = f"仓库目录不存在：{root}"
        return (
            {
                "ok": False,
                "command": "verify",
                "mode": mode,
                "dryRun": not execute,
                "steps": [],
                "error": msg,
                "summary": f"autopilot verify ({mode}): {msg}",
            },
            2,
        )

    has_gov = any((root / rel).is_file() for rel in GOVERNANCE_FILES.values())
    if not has_gov:
        msg = "缺少 .github/autopilot.yml 或 .gitlab/autopilot.yml"
        return (
            {
                "ok": False,
                "command": "verify",
                "mode": mode,
                "dryRun": not execute,
                "steps": [],
                "error": msg,
                "summary": f"autopilot verify ({mode}): {msg}",
            },
            2,
        )

    try:
        gov = load_governance(root)
    except ConfigError as exc:
        msg = str(exc)
        return (
            {
                "ok": False,
                "command": "verify",
                "mode": mode,
                "dryRun": not execute,
                "steps": [],
                "error": msg,
                "summary": f"autopilot verify ({mode}): {msg}",
            },
            2,
        )

    if not gov or gov.get("enabled") is False:
        msg = "autopilot 已在治理配置中禁用（enabled: false）"
        return (
            {
                "ok": False,
                "command": "verify",
                "mode": mode,
                "dryRun": not execute,
                "steps": [],
                "error": msg,
                "summary": f"autopilot verify ({mode}): {msg}",
            },
            2,
        )

    plan_steps = _build_plan_steps(gov.get("checks") or {}, quick=quick)
    if not plan_steps:
        msg = f"未配置有效的 {mode} 检查命令"
        return (
            {
                "ok": False,
                "command": "verify",
                "mode": mode,
                "dryRun": not execute,
                "steps": [],
                "error": msg,
                "summary": f"autopilot verify ({mode}): {msg}",
            },
            2,
        )

    harness_info = probe_arch_harness(root)

    if not execute:
        preview = [{"id": sid, "command": cmd, "status": "planned"} for sid, cmd in plan_steps]
        return (
            _attach_harness(
                {
                    "ok": True,
                    "command": "verify",
                    "mode": mode,
                    "dryRun": True,
                    "steps": preview,
                    "summary": f"autopilot verify ({mode}, dry-run): {len(preview)} step(s) planned",
                },
                harness_info,
            ),
            0,
        )

    env = _scrubbed_env()
    executed_steps: list[dict[str, Any]] = []
    for sid, cmd in plan_steps:
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                [shell, "-c", cmd],
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                capture_output=capture_output,
                env=env,
                check=False,
            )
        except OSError as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            err_msg = f"启动校验命令失败：{exc}"
            executed_steps.append(
                {
                    "id": sid,
                    "command": cmd,
                    "status": "error",
                    "exitCode": 1,
                    "durationMs": elapsed_ms,
                    "error": err_msg,
                }
            )
            return (
                _attach_harness(
                    {
                        "ok": False,
                        "command": "verify",
                        "mode": mode,
                        "dryRun": False,
                        "steps": executed_steps,
                        "error": err_msg,
                        "summary": f"autopilot verify ({mode}): failed at {sid} (os-error)",
                    },
                    harness_info,
                ),
                1,
            )

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        step_rec: dict[str, Any] = {
            "id": sid,
            "command": cmd,
            "status": "ok" if proc.returncode == 0 else "failed",
            "exitCode": proc.returncode,
            "durationMs": elapsed_ms,
        }
        if capture_output:
            step_rec["stdout"] = _decode_and_bound(proc.stdout)
            step_rec["stderr"] = _decode_and_bound(proc.stderr)
        executed_steps.append(step_rec)

        if proc.returncode != 0:
            err_msg = f"{sid} 退出码为 {proc.returncode}"
            return (
                _attach_harness(
                    {
                        "ok": False,
                        "command": "verify",
                        "mode": mode,
                        "dryRun": False,
                        "steps": executed_steps,
                        "error": err_msg,
                        "summary": f"autopilot verify ({mode}): failed at {sid} (exit={proc.returncode})",
                    },
                    harness_info,
                ),
                1,
            )

    return (
        _attach_harness(
            {
                "ok": True,
                "command": "verify",
                "mode": mode,
                "dryRun": False,
                "steps": executed_steps,
                "summary": f"autopilot verify ({mode}): {len(executed_steps)} step(s) passed",
            },
            harness_info,
        ),
        0,
    )
