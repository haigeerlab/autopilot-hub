"""Local-only forge adapter (no remote / no CI workflows, manual-only)."""
from __future__ import annotations

from pathlib import Path
from typing import Any


class LocalForgeAdapter:
    """Local forge behavior: `.github/autopilot.yml` with `forge: local`, locked `merge: human`."""

    name = "local"
    governance_relpath = ".github/autopilot.yml"
    allowed_merge_modes = ("human",)
    manual_only = True
    managed_workflow_relpaths: tuple[str, ...] = ()

    def render_caller_workflows(self, hub_sha: str) -> dict[str, str]:
        return {}

    def sync_pins(self, root: Path, hub_sha: str) -> list[str]:
        return []

    def doctor_checks(
        self,
        root: Path,
        gov: dict[str, Any],
        expected_hub_sha: str | None = None,
    ) -> list[dict[str, str]]:
        takeover = (gov or {}).get("takeover") or {}
        merge_mode = takeover.get("merge", "human")
        return [
            {
                "id": "forge:local-manual-only",
                "status": "ok" if merge_mode == "human" else "fail",
                "detail": "纯本机仓库模式（forge=local, merge=human）"
                if merge_mode == "human"
                else f"local 模式不允许 merge={merge_mode!r}",
            },
            {
                "id": "forge:t4-guard",
                "status": "N/A",
                "detail": "纯本机仓库无远端 CI，GitHub T4 CI 护栏标 N/A",
            },
            {
                "id": "forge:autopilot-rules",
                "status": "N/A",
                "detail": "纯本机仓库无远端 CI，GitHub rules workflow 标 N/A",
            },
        ]
