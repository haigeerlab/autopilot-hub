"""Service project adapter (`template: service`)."""
from __future__ import annotations

from pathlib import Path

from adapters.project.plugin import _render_base_header


class ServiceProjectAdapter:
    """Adapter for backend / CLI service repositories."""

    template = "service"

    def render_governance_yaml(self, root: Path, *, forge: str = "github", profile: str = "lite") -> str:
        lines = _render_base_header(forge=forge, profile=profile, template=self.template)
        lines.extend([
            "checks:",
            '  full: "pytest"',
            '  quick: "pytest -q"',
            "release:",
            "  mode: none",
            "  driver: custom",
        ])
        return "\n".join(lines) + "\n"
