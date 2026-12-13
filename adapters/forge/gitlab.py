"""GitLab forge adapter (v2.0 manual-only)."""
from __future__ import annotations

from pathlib import Path
from typing import Any


class GitLabForgeAdapter:
    """GitLab forge behavior: `.gitlab/autopilot.yml`, v2.0 locked `manual-only` (`merge: human`)."""

    name = "gitlab"
    governance_relpath = ".gitlab/autopilot.yml"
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
        checks: list[dict[str, str]] = [
            {
                "id": "forge:gitlab-manual-only",
                "status": "ok" if merge_mode == "human" else "fail",
                "detail": "GitLab v2.0 锁定 manual-only（merge=human）"
                if merge_mode == "human"
                else f"GitLab 不允许 merge={merge_mode!r}",
            },
            {
                "id": "forge:t4-guard",
                "status": "N/A",
                "detail": "GitLab v2.0 锁定 manual-only，GitHub T4 CI 护栏标 N/A",
            },
            {
                "id": "forge:autopilot-rules",
                "status": "N/A",
                "detail": "GitLab v2.0 锁定 manual-only，GitHub rules workflow 标 N/A",
            },
        ]
        return checks
