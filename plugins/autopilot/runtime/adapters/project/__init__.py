"""Project adapters (`plugin`, `frontend`, `service`)."""
from __future__ import annotations

from adapters.project.frontend import FrontendProjectAdapter
from adapters.project.plugin import PluginProjectAdapter
from adapters.project.service import ServiceProjectAdapter

_PROJECTS = {
    "plugin": PluginProjectAdapter(),
    "frontend": FrontendProjectAdapter(),
    "service": ServiceProjectAdapter(),
}


def get_project_adapter(template: str):
    key = str(template or "").strip().lower()
    if key not in _PROJECTS:
        raise ValueError(f"不支持的 project 适配器：{template!r}")
    return _PROJECTS[key]


__all__ = [
    "FrontendProjectAdapter",
    "PluginProjectAdapter",
    "ServiceProjectAdapter",
    "get_project_adapter",
]
