"""Data models for trimmed MCP results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class TrimmedResult:
    result_id: str
    source: str
    summary: str
    data: dict[str, Any]
    trimmed: bool
    removed: str
