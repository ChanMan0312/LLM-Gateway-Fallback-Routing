"""Virtual API keys.

Clients authenticate to the gateway with a key like  gw-<43 random chars>  and never see the
real provider keys. Only the SHA-256 of a key is stored. A fast hash is correct here (unlike for
passwords) because keys are 256 bits of randomness: there is nothing to brute-force.
"""
from __future__ import annotations

import fnmatch
import hashlib
import logging
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Mapping

from .limits import BudgetLimit

log = logging.getLogger("gateway.auth")


def generate_key(prefix: str = "gw-") -> str:
    return prefix + secrets.token_urlsafe(32)


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def extract_key(headers: Mapping[str, str], prefix: str, query_params: Mapping[str, str] | None = None) -> str | None:
    """OpenAI SDKs send `Authorization: Bearer`; Anthropic SDKs send `x-api-key`; Google SDKs send `x-goog-api-key`
    (and the Gemini REST API also accepts `?key=`).
    A key without our prefix (e.g. someone pasting a real provider key) is treated as absent,
    so real provider keys are never accepted, logged or forwarded."""
    auth = headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        token = auth[7:].strip()
        if token.startswith(prefix):
            return token
    for token in (headers.get("x-api-key"), headers.get("x-goog-api-key"), (query_params or {}).get("key")):
        token = (token or "").strip()
        if token.startswith(prefix):
            return token
    return None


@dataclass(frozen=True)
class KeyInfo:
    id: uuid.UUID
    name: str | None
    prefix: str
    owner: str | None
    team_id: uuid.UUID | None
    team: str
    project_id: uuid.UUID | None
    project: str
    key_budget: Decimal | None
    project_budget: Decimal | None
    team_budget: Decimal | None
    rate_limit_rpm: int | None
    allowed_models: tuple[str, ...] | None
    expires_at: datetime | None
    revoked: bool

    def unusable_reason(self, now: datetime | None = None) -> str | None:
        if self.revoked:
            return "revoked"
        if self.expires_at is not None and self.expires_at <= (now or datetime.now(timezone.utc)):
            return "expired"
        return None

    def model_allowed(self, *names: str | None) -> bool:
        """allowed_models entries are exact names or glob patterns, e.g. 'gpt-4o-mini' or 'claude-*'."""
        if self.allowed_models is None:
            return True
        return any(fnmatch.fnmatchcase(n, pat) for n in names if n for pat in self.allowed_models)

    def budget_limits(self) -> list[BudgetLimit]:
        out: list[BudgetLimit] = []
        label = self.name or self.prefix
        if self.key_budget is not None:
            out.append(BudgetLimit(("key", self.id), f"key {label}", self.key_budget))
        if self.project_budget is not None and self.project_id:
            out.append(BudgetLimit(("project", self.project_id), f"project {self.team}/{self.project}", self.project_budget))
        if self.team_budget is not None and self.team_id:
            out.append(BudgetLimit(("team", self.team_id), f"team {self.team}", self.team_budget))
        return out


_FETCH = """
SELECT k.id, k.name, k.key_prefix, k.owner_label, k.monthly_budget_usd AS key_budget,
       k.rate_limit_rpm, k.allowed_models, k.expires_at, (k.revoked_at IS NOT NULL) AS revoked,
       t.id AS team_id, t.name AS team, t.monthly_budget_usd AS team_budget,
       p.id AS project_id, p.name AS project, p.monthly_budget_usd AS project_budget
FROM virtual_keys k
LEFT JOIN teams t    ON t.id = k.team_id
LEFT JOIN projects p ON p.id = k.project_id
WHERE k.key_hash = $1
"""


class KeyStore:
    """Looks keys up in Postgres, with a small TTL cache so the hot path rarely touches the DB.

    * a revoke or limit change takes effect within `ttl_s` (immediately in this process, because
      the admin API calls invalidate());
    * unknown keys are cached briefly too, so a flood of bad keys cannot hammer the database;
    * if the database is down, a stale cached entry is served rather than failing every request.
    """

    def __init__(self, pool, *, ttl_s: float = 30.0, negative_ttl_s: float = 10.0,
                 clock: Callable[[], float] = time.monotonic, max_entries: int = 50_000) -> None:
        self._pool, self._ttl, self._neg_ttl, self._clock, self._max = pool, ttl_s, negative_ttl_s, clock, max_entries
        self._cache: dict[str, tuple[float, KeyInfo | None]] = {}

    def invalidate(self) -> None:
        self._cache.clear()

    async def lookup(self, raw_key: str) -> KeyInfo | None:
        h = hash_key(raw_key)
        entry = self._cache.get(h)
        now = self._clock()
        if entry and entry[0] > now:
            return entry[1]
        try:
            info = await self._fetch(h)
        except Exception:                                       # noqa: BLE001
            if entry is not None:
                log.warning("key lookup failed; serving stale cache entry", exc_info=True)
                return entry[1]
            raise
        if len(self._cache) >= self._max:
            self._cache.clear()
        self._cache[h] = (now + (self._ttl if info else self._neg_ttl), info)
        return info

    async def _fetch(self, key_hash: str) -> KeyInfo | None:
        r = await self._pool.fetchrow(_FETCH, key_hash)
        if r is None:
            return None
        return KeyInfo(
            id=r["id"], name=r["name"], prefix=r["key_prefix"], owner=r["owner_label"],
            team_id=r["team_id"], team=r["team"] or "unassigned",
            project_id=r["project_id"], project=r["project"] or "unassigned",
            key_budget=r["key_budget"], project_budget=r["project_budget"], team_budget=r["team_budget"],
            rate_limit_rpm=r["rate_limit_rpm"],
            allowed_models=tuple(r["allowed_models"]) if r["allowed_models"] is not None else None,
            expires_at=r["expires_at"], revoked=r["revoked"],
        )
