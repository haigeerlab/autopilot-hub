"""Forge and project adapters package."""
from __future__ import annotations

from adapters.forge import get_forge_adapter
from adapters.project import get_project_adapter

__all__ = ["get_forge_adapter", "get_project_adapter"]
