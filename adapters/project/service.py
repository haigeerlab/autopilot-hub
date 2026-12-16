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

    def render_constraints_md(self) -> str:
        """Return initial CONSTRAINTS.md seed for service repositories."""
        return (
            "# 仓库自治约束（CONSTRAINTS）\n\n"
            "## 硬红线（MUST NOT）\n\n"
            "- 严禁提交明文密钥、凭据或绕过入参校验与权限边界。\n"
            "- 变更公开接口、Schema 或持久化迁移须显式人工确认并保留回滚路径。\n"
            "- 禁止通过弱化或跳过既有测试断言掩盖回归问题。\n\n"
            "## 预算与权衡线（PREFER）\n\n"
            "- 优先保持零外部重依赖与单职责模块边界，避免过度抽象。\n"
            "- 本文件严格 <= 15 条且 <= 40 行；可机械化规则进 Lint 后即出栈。\n"
        )
