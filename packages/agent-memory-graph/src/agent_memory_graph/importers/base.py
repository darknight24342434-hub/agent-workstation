from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RawRecord:
    source_name: str
    source_type: str
    event_type: str
    title: str
    content: str
    source_ref: str
    external_id: str | None = None
    occurred_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ImportResult:
    inserted: int
    skipped: int
    failed: int
    errors: list[str] = field(default_factory=list)

