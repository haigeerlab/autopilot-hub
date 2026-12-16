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

    def render_constraints_md(self) -> str:
        """Return initial CONSTRAINTS.md seed for frontend repositories."""
        return (
            "# 仓库自治约束（CONSTRAINTS）\n\n"
            "## 硬红线（MUST NOT）\n\n"
            "- 严禁在前端代码中硬编码生产密钥或绕过鉴权/权限校验。\n"
            "- 涉 UI 改动须附同条件改前/改后验证实证与 Console 零报错说明。\n"
            "- 禁止通过注释抑制或删减既有测试断言来换取构建通过。\n\n"
            "## 预算与权衡线（PREFER）\n\n"
            "- 优先复用现有公共组件与设计 Token，避免新增重复样式或状态层。\n"
            "- 本文件严格 <= 15 条且 <= 40 行；可机械化规则进 Lint 后即出栈。\n"
        )
