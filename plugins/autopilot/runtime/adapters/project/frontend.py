"""Frontend project adapter (`template: frontend`)."""
from __future__ import annotations

from pathlib import Path

from adapters.project.plugin import _render_base_header


class FrontendProjectAdapter:
    """Adapter for frontend web/SPA repositories."""

    template = "frontend"

    def render_governance_yaml(self, root: Path, *, forge: str = "github", profile: str = "lite") -> str:
        lines = _render_base_header(forge=forge, profile=profile, template=self.template)
        lines.extend([
            "checks:",
            '  full: "npm test"',
            '  quick: "npm test"',
            "release:",
            "  mode: none",
            "  driver: custom",
        ])
        return "\n".join(lines) + "\n"
