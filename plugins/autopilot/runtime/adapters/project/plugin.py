"""Plugin project adapter (`template: plugin`)."""
from __future__ import annotations

import json
from pathlib import Path


def _render_base_header(*, forge: str, profile: str, template: str) -> list[str]:
    merge_val = "human" if forge == "gitlab" else "auto"
    release_val = "human" if forge == "gitlab" else "auto-confirm"
    return [
        "version: 1",
        "enabled: true",
        f"profile: {profile}",
        f"forge: {forge}",
        f"template: {template}",
        "takeover:",
        "  design: reviewer",
        f"  merge: {merge_val}",
        f"  release: {release_val}",
        "t4_policy:",
        "  mode: anti-mistake",
        "  allowed_approvers: []",
    ]


class PluginProjectAdapter:
    """Adapter for multi-host AI agent plugin repositories."""

    template = "plugin"

    def _discover_plugin(self, root: Path) -> tuple[str, str, list[str], str | None]:
        plugins_root = root / "plugins"
        if plugins_root.is_dir():
            for pdir in sorted(plugins_root.iterdir()):
                if not pdir.is_dir():
                    continue
                manifests: list[str] = []
                for sub in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", ".antigravity-plugin/plugin.json"):
                    cand = pdir / sub
                    if cand.is_file():
                        manifests.append(cand.relative_to(root).as_posix())
                if manifests:
                    mkt = root / ".claude-plugin" / "marketplace.json"
                    if mkt.is_file():
                        manifests.append(".claude-plugin/marketplace.json")
                    name = pdir.name
                    try:
                        data = json.loads((root / manifests[0]).read_text(encoding="utf-8"))
                        if isinstance(data, dict) and isinstance(data.get("name"), str) and data["name"].strip():
                            name = data["name"].strip()
                    except (OSError, json.JSONDecodeError):
                        pass
                    return pdir.relative_to(root).as_posix(), name, manifests, ".claude-plugin/marketplace.json" if mkt.is_file() else None
        fallback_name = root.name or "plugin"
        return f"plugins/{fallback_name}", fallback_name, [f"plugins/{fallback_name}/.claude-plugin/plugin.json"], None

    def render_governance_yaml(self, root: Path, *, forge: str = "github", profile: str = "lite") -> str:
        plugin_dir, plugin_name, manifests, marketplace = self._discover_plugin(root)
        lines = _render_base_header(forge=forge, profile=profile, template=self.template)
        lines.extend([
            "checks:",
            '  full: "bash scripts/validate.sh"',
            '  quick: "bash scripts/validate.sh --quick"',
            "release:",
            "  mode: solo",
            "  driver: plugin",
            f"  pluginDir: {plugin_dir}",
            f"  pluginName: {plugin_name}",
        ])
        if marketplace:
            lines.append(f"  marketplace: {marketplace}")
        lines.append("  manifests:")
        for m in manifests:
            lines.append(f"    - {m}")
        return "\n".join(lines) + "\n"
