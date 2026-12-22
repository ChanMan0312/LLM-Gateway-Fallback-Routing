"""Data classes shared by the proxy, the pricing code and the writer."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field, fields
from datetime import datetime
from decimal import Decimal
from typing import Any


@dataclass
class Usage:
    """Token usage, normalized across providers (see the column notes in 001_init.sql)."""
    input_tokens: int = 0         # billable input NOT served from cache
    output_tokens: int = 0        # includes reasoning / thinking tokens
    cached_tokens: int = 0        # input read from the provider's prompt cache
    cache_write_tokens: int = 0   # input written to the cache (Anthropic)
    reasoning_tokens: int = 0     # informational subset of output_tokens
    estimated: bool = False       # True when we guessed instead of reading provider numbers


@dataclass
class UsageEvent:
    """One row of llm_requests. Field names MUST match the table's column names."""
    event_id: uuid.UUID
    ts: datetime
    request_id: uuid.UUID
    attempt_no: int
    team: str
    project: str
    end_user: str | None
    environment: str | None
    tags: dict[str, Any]
    virtual_key_id: uuid.UUID | None
    team_id: uuid.UUID | None
    project_id: uuid.UUID | None
    provider: str
    endpoint: str
    model: str
    model_raw: str | None
    streamed: bool
    status_code: int
    error_type: str | None
    client_disconnected: bool
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    usage_estimated: bool
    cost_usd: Decimal | None
    price_id: int | None
    latency_ms: int
    ttft_ms: int | None

    def as_record(self) -> tuple:
        return tuple(getattr(self, c) for c in COLUMNS)


COLUMNS: list[str] = [f.name for f in fields(UsageEvent)]


@dataclass
class Attribution:
    """Who made the request. Header-based until virtual keys arrive in step 4."""
    team: str = "unassigned"
    project: str = "unassigned"
    end_user: str | None = None
    environment: str | None = None
    tags: dict[str, str] = field(default_factory=dict)
    virtual_key_id: uuid.UUID | None = None
    team_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None

    @classmethod
    def from_headers(cls, headers) -> "Attribution":
        tags: dict[str, str] = {}
        for part in (headers.get("x-gateway-tags") or "").split(",")[:20]:
            k, sep, v = part.partition("=")
            if sep and k.strip():
                tags[k.strip()[:64]] = v.strip()[:256]
        return cls(
            team=(headers.get("x-gateway-team") or "unassigned")[:128],
            project=(headers.get("x-gateway-project") or "unassigned")[:128],
            end_user=(headers.get("x-gateway-user") or None),
            environment=(headers.get("x-gateway-env") or None),
            tags=tags,
        )
