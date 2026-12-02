"""Data models shared by retrieval components."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolSpec:
    """Normalized metadata for one MCP tool."""

    name: str
    server: str
    description: str
    params: dict[str, Any]
    score: float = 0.0
    meta: dict[str, str] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)

    @property
    def text_blob(self) -> str:
        """Return the searchable text representation used by the index."""
        properties = self.params.get("properties")
        if isinstance(properties, dict):
            param_names = " ".join(
                f"{name} {details.get('description', '') if isinstance(details, dict) else ''}"
                for name, details in properties.items()
            )
        else:
            param_names = " ".join(self.params.keys())
        return " ".join(
            part
            for part in (
                self.name,
                self.description,
                " ".join(self.tags),
                param_names,
            )
            if part
        )
