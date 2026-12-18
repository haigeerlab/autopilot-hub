"""Forge adapters (`github`, `gitlab`, `local`)."""
from __future__ import annotations

from adapters.forge.github import GitHubForgeAdapter
from adapters.forge.gitlab import GitLabForgeAdapter
from adapters.forge.local import LocalForgeAdapter

_FORGES = {
    "github": GitHubForgeAdapter(),
    "gitlab": GitLabForgeAdapter(),
    "local": LocalForgeAdapter(),
}


def get_forge_adapter(forge: str):
    key = str(forge or "").strip().lower()
    if key not in _FORGES:
        raise ValueError(f"不支持的 forge 适配器：{forge!r}")
    return _FORGES[key]


__all__ = ["GitHubForgeAdapter", "GitLabForgeAdapter", "LocalForgeAdapter", "get_forge_adapter"]
