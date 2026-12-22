"""Admin API for managing teams, projects, keys and budgets.

Protected by a single bearer token (ADMIN_TOKEN). If that variable is not set the whole API is
disabled. Raw keys are returned exactly once, at creation; only their hash is stored.
"""
from __future__ import annotations

import hmac
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .auth import generate_key, hash_key


async def require_admin(request: Request) -> None:
    token = request.app.state.settings.admin_token
    if not token:
        raise HTTPException(503, "Admin API is disabled: set ADMIN_TOKEN")
    auth = request.headers.get("authorization", "")
    supplied = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not hmac.compare_digest(supplied.encode(), token.encode()):
        raise HTTPException(401, "Invalid admin token")


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)], tags=["admin"])


class KeyCreate(BaseModel):
    team: str = Field(min_length=1, max_length=128)
    project: str | None = Field(None, min_length=1, max_length=128)
    name: str | None = Field(None, max_length=128, description="Human label, e.g. 'autocomplete-prod'")
    owner: str | None = Field(None, max_length=256)
    monthly_budget_usd: Decimal | None = Field(None, ge=0, max_digits=14, decimal_places=4,
                                               description="USD per calendar month (UTC). 0 blocks all spending; null is unlimited.")
    rate_limit_rpm: int | None = Field(None, ge=1)
    allowed_models: list[str] | None = Field(None, description="Exact names or globs, e.g. ['gpt-4o-mini', 'claude-*']")
    expires_in_days: int | None = Field(None, ge=1)


class KeyUpdate(BaseModel):
    """Send only the fields to change. An explicit null clears a limit."""
    name: str | None = None
    monthly_budget_usd: Decimal | None = Field(None, ge=0, max_digits=14, decimal_places=4)
    rate_limit_rpm: int | None = Field(None, ge=1)
    allowed_models: list[str] | None = None


class BudgetBody(BaseModel):
    monthly_budget_usd: Decimal | None = Field(None, ge=0, max_digits=14, decimal_places=4, description="USD per month; 0 blocks all spending; null = unlimited")


_KEY_COLUMNS = {"name": "name", "monthly_budget_usd": "monthly_budget_usd",
                "rate_limit_rpm": "rate_limit_rpm", "allowed_models": "allowed_models"}


def _key_row(r) -> dict:
    return {"id": str(r["id"]), "name": r["name"], "prefix": r["key_prefix"], "team": r["team"], "project": r["project"],
            "owner": r["owner_label"], "monthly_budget_usd": r["monthly_budget_usd"], "rate_limit_rpm": r["rate_limit_rpm"],
            "allowed_models": r["allowed_models"], "expires_at": r["expires_at"], "revoked_at": r["revoked_at"],
            "created_at": r["created_at"], "spent_this_month_usd": r["spent_usd"]}


_KEY_SELECT = """
SELECT k.*, t.name AS team, p.name AS project, coalesce(u.spent_usd, 0) AS spent_usd
FROM virtual_keys k
LEFT JOIN teams t    ON t.id = k.team_id
LEFT JOIN projects p ON p.id = k.project_id
LEFT JOIN budget_usage u ON u.scope = 'key' AND u.scope_id = k.id
     AND u.period_start = date_trunc('month', now() AT TIME ZONE 'UTC')::date
"""


@router.post("/keys", status_code=201)
async def create_key(body: KeyCreate, request: Request):
    st = request.app.state
    raw = generate_key(st.settings.key_prefix)
    expires_at = datetime.now(timezone.utc) + timedelta(days=body.expires_in_days) if body.expires_in_days else None
    async with st.pool.acquire() as conn, conn.transaction():
        team_id = await conn.fetchval(
            "INSERT INTO teams (name) VALUES ($1) ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id", body.team)
        project_id = None
        if body.project:
            project_id = await conn.fetchval(
                "INSERT INTO projects (team_id, name) VALUES ($1, $2) "
                "ON CONFLICT (team_id, name) DO UPDATE SET name = EXCLUDED.name RETURNING id", team_id, body.project)
        key_id = await conn.fetchval(
            """INSERT INTO virtual_keys (key_hash, key_prefix, team_id, project_id, owner_label, name,
                                         monthly_budget_usd, rate_limit_rpm, allowed_models, expires_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) RETURNING id""",
            hash_key(raw), raw[:len(st.settings.key_prefix) + 6], team_id, project_id, body.owner, body.name,
            body.monthly_budget_usd, body.rate_limit_rpm, body.allowed_models, expires_at)
    return {"id": str(key_id), "key": raw, "team": body.team, "project": body.project, "name": body.name,
            "monthly_budget_usd": body.monthly_budget_usd, "rate_limit_rpm": body.rate_limit_rpm,
            "allowed_models": body.allowed_models, "expires_at": expires_at,
            "warning": "Store this key now. It cannot be shown again."}


@router.get("/keys")
async def list_keys(request: Request, team: str | None = None, include_revoked: bool = False):
    where, args = [], []
    if team:
        args.append(team); where.append(f"t.name = ${len(args)}")
    if not include_revoked:
        where.append("k.revoked_at IS NULL")
    rows = await request.app.state.pool.fetch(
        _KEY_SELECT + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY k.created_at DESC", *args)
    return [_key_row(r) for r in rows]


@router.patch("/keys/{key_id}")
async def update_key(key_id: uuid.UUID, body: KeyUpdate, request: Request):
    st = request.app.state
    sets, args = [], []
    for field in body.model_fields_set:               # whitelist mapping: column names never come from input
        args.append(getattr(body, field)); sets.append(f"{_KEY_COLUMNS[field]} = ${len(args)}")
    if not sets:
        raise HTTPException(400, "No fields to update")
    args.append(key_id)
    if await st.pool.fetchval(f"UPDATE virtual_keys SET {', '.join(sets)} WHERE id = ${len(args)} RETURNING 1", *args) is None:
        raise HTTPException(404, "Key not found")
    st.keystore.invalidate()
    return _key_row(await st.pool.fetchrow(_KEY_SELECT + " WHERE k.id = $1", key_id))


@router.post("/keys/{key_id}/revoke")
async def revoke_key(key_id: uuid.UUID, request: Request):
    st = request.app.state
    if await st.pool.fetchval("UPDATE virtual_keys SET revoked_at = coalesce(revoked_at, now()) WHERE id = $1 RETURNING 1", key_id) is None:
        raise HTTPException(404, "Key not found")
    st.keystore.invalidate()                         # other instances pick it up within KEY_CACHE_TTL_S
    return {"id": str(key_id), "revoked": True}


@router.put("/teams/{team}")
async def set_team_budget(team: str, body: BudgetBody, request: Request):
    st = request.app.state
    row = await st.pool.fetchrow(
        "INSERT INTO teams (name, monthly_budget_usd) VALUES ($1, $2) "
        "ON CONFLICT (name) DO UPDATE SET monthly_budget_usd = EXCLUDED.monthly_budget_usd "
        "RETURNING id, name, monthly_budget_usd", team, body.monthly_budget_usd)
    st.keystore.invalidate()
    return {"id": str(row["id"]), "team": row["name"], "monthly_budget_usd": row["monthly_budget_usd"]}


@router.put("/projects/{team}/{project}")
async def set_project_budget(team: str, project: str, body: BudgetBody, request: Request):
    st = request.app.state
    async with st.pool.acquire() as conn, conn.transaction():
        team_id = await conn.fetchval(
            "INSERT INTO teams (name) VALUES ($1) ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id", team)
        row = await conn.fetchrow(
            "INSERT INTO projects (team_id, name, monthly_budget_usd) VALUES ($1, $2, $3) "
            "ON CONFLICT (team_id, name) DO UPDATE SET monthly_budget_usd = EXCLUDED.monthly_budget_usd "
            "RETURNING id, name, monthly_budget_usd", team_id, project, body.monthly_budget_usd)
    st.keystore.invalidate()
    return {"id": str(row["id"]), "team": team, "project": row["name"], "monthly_budget_usd": row["monthly_budget_usd"]}


@router.get("/budgets")
async def budgets(request: Request):
    """Current-month spend against every budget (from the running counters, so it lags by about a second)."""
    rows = await request.app.state.pool.fetch(
        "SELECT scope, scope_id, label, limit_usd, spent_usd, used_fraction FROM budget_status "
        "ORDER BY used_fraction DESC NULLS LAST, spent_usd DESC")
    return [{**dict(r), "scope_id": str(r["scope_id"])} for r in rows]


@router.get("/alerts")
async def alerts(request: Request, limit: int = 100):
    rows = await request.app.state.pool.fetch(
        "SELECT scope, label, period_start, threshold, spent_usd, limit_usd, created_at "
        "FROM budget_alerts ORDER BY created_at DESC LIMIT $1", min(limit, 1000))
    return [dict(r) for r in rows]
