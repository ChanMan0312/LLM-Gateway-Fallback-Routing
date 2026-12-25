"""Admin API for managing teams, projects, keys and budgets.

Protected by a single bearer token (ADMIN_TOKEN). If that variable is not set the whole API is
disabled. Raw keys are returned exactly once, at creation; only their hash is stored.
"""
from __future__ import annotations

import hmac
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from .auth import generate_key, hash_key
from .gwconfig import DesiredConfig, apply_changes, compute_plan, export_config, load_current

log = logging.getLogger("gateway.admin")


# Declaring the scheme as a dependency (instead of reading the header by hand) is what makes /docs show an
# "Authorize" button and send the token on every call.
bearer = HTTPBearer(auto_error=False, description="The ADMIN_TOKEN value from your .env file (paste the token only).")


async def require_admin(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
    token = request.app.state.settings.admin_token
    if not token:
        raise HTTPException(503, "Admin API is disabled: set ADMIN_TOKEN")
    supplied = creds.credentials if creds else ""
    if not hmac.compare_digest(supplied.encode(), token.encode()):
        raise HTTPException(401, "Invalid admin token", headers={"WWW-Authenticate": "Bearer"})


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)], tags=["admin"])


async def audit(db, request: Request, action: str, target: str | None, detail: dict | None = None) -> None:
    """Record who did what. `db` is a pool or a connection (use the connection to make it part of a transaction).
    The actor is a self-declared label: the admin token is shared, so this is a trail, not authentication."""
    actor = (request.headers.get("x-admin-actor") or "unknown")[:128]
    ip = request.client.host if request.client else None
    safe = json.loads(json.dumps(detail or {}, default=str))
    await db.execute("INSERT INTO admin_audit (actor, client_ip, action, target, detail) VALUES ($1, $2, $3, $4, $5)",
                     actor, ip, action, target, safe)


async def audit_safe(db, request: Request, action: str, target: str | None, detail: dict | None = None) -> None:
    """For changes that are already committed: a failed audit write is logged loudly but does not turn a
    successful change into an error response."""
    try:
        await audit(db, request, action, target, detail)
    except Exception:                                   # noqa: BLE001
        log.exception("AUDIT WRITE FAILED for %s %s", action, target)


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
    await audit_safe(st.pool, request, "key.create", str(key_id), {
        "team": body.team, "project": body.project, "name": body.name, "monthly_budget_usd": body.monthly_budget_usd,
        "rate_limit_rpm": body.rate_limit_rpm, "allowed_models": body.allowed_models, "expires_at": expires_at})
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
    await audit_safe(st.pool, request, "key.update", str(key_id), {f: getattr(body, f) for f in body.model_fields_set})
    return _key_row(await st.pool.fetchrow(_KEY_SELECT + " WHERE k.id = $1", key_id))


@router.post("/keys/{key_id}/revoke")
async def revoke_key(key_id: uuid.UUID, request: Request):
    st = request.app.state
    if await st.pool.fetchval("UPDATE virtual_keys SET revoked_at = coalesce(revoked_at, now()) WHERE id = $1 RETURNING 1", key_id) is None:
        raise HTTPException(404, "Key not found")
    st.keystore.invalidate()                         # other instances pick it up within KEY_CACHE_TTL_S
    await audit_safe(st.pool, request, "key.revoke", str(key_id))
    return {"id": str(key_id), "revoked": True}


@router.put("/teams/{team}")
async def set_team_budget(team: str, body: BudgetBody, request: Request):
    st = request.app.state
    row = await st.pool.fetchrow(
        "INSERT INTO teams (name, monthly_budget_usd) VALUES ($1, $2) "
        "ON CONFLICT (name) DO UPDATE SET monthly_budget_usd = EXCLUDED.monthly_budget_usd "
        "RETURNING id, name, monthly_budget_usd", team, body.monthly_budget_usd)
    st.keystore.invalidate()
    await audit_safe(st.pool, request, "team.set_budget", team, {"monthly_budget_usd": body.monthly_budget_usd})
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
    await audit_safe(st.pool, request, "project.set_budget", f"{team}/{project}", {"monthly_budget_usd": body.monthly_budget_usd})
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


# ===================================================================================== teams and projects
@router.get("/teams")
async def list_teams(request: Request):
    """Every team with its budget, and its projects with theirs. Spend is for the current month."""
    rows = await request.app.state.pool.fetch(
        "SELECT scope, label, limit_usd, spent_usd, used_fraction FROM budget_status WHERE scope IN ('team', 'project') ORDER BY label")
    teams: dict[str, dict] = {}
    for r in rows:
        if r["scope"] == "team":
            teams[r["label"]] = {"team": r["label"], "monthly_budget_usd": r["limit_usd"], "spent_usd": r["spent_usd"],
                                 "used_fraction": r["used_fraction"], "projects": []}
    for r in rows:
        if r["scope"] == "project":
            team, _, project = r["label"].partition("/")
            teams.setdefault(team, {"team": team, "projects": []})["projects"].append(
                {"project": project, "monthly_budget_usd": r["limit_usd"], "spent_usd": r["spent_usd"], "used_fraction": r["used_fraction"]})
    return list(teams.values())


# ============================================================================================ model prices
# Prices are per 1M tokens in USD. History is append-only: setting a price inserts a NEW version that applies
# from `effective_from` onwards. Requests already logged keep the cost computed with the price that was in
# effect when they ran (each event stores the price_id it used).
class PriceBody(BaseModel):
    input_per_mtok: Decimal = Field(ge=0, max_digits=12, decimal_places=6)
    output_per_mtok: Decimal = Field(ge=0, max_digits=12, decimal_places=6)
    cached_input_per_mtok: Decimal | None = Field(None, ge=0, max_digits=12, decimal_places=6,
                                                  description="Prompt-cache reads. Omit to bill them at the input price.")
    cache_write_per_mtok: Decimal | None = Field(None, ge=0, max_digits=12, decimal_places=6,
                                                 description="Prompt-cache writes (Anthropic). Omit to bill them at the input price.")
    effective_from: datetime | None = Field(None, description="Default: now. A future date schedules the change.")
    notes: str | None = Field(None, max_length=500)


def _price_row(r) -> dict:
    return {"id": r["id"], "provider": r["provider"], "model": r["model"], "input_per_mtok": r["input_per_mtok"],
            "output_per_mtok": r["output_per_mtok"], "cached_input_per_mtok": r["cached_input_per_mtok"],
            "cache_write_per_mtok": r["cache_write_per_mtok"], "effective_from": r["effective_from"], "notes": r["notes"],
            "active": r["effective_from"] <= datetime.now(timezone.utc)}


@router.get("/prices")
async def list_prices(request: Request, history: bool = False):
    """The price in effect for each model now. With ?history=true: every version, including scheduled ones."""
    cols = "id, provider, model, input_per_mtok, output_per_mtok, cached_input_per_mtok, cache_write_per_mtok, effective_from, notes"
    sql = (f"SELECT {cols} FROM model_prices ORDER BY provider, model, effective_from DESC" if history else
           f"SELECT DISTINCT ON (provider, model) {cols} FROM model_prices WHERE effective_from <= now() "
           f"ORDER BY provider, model, effective_from DESC")
    return [_price_row(r) for r in await request.app.state.pool.fetch(sql)]


@router.put("/prices/{provider}/{model:path}")
async def set_price(provider: str, model: str, body: PriceBody, request: Request):
    """Add a model or change its price. Takes effect immediately on this instance (others within PRICE_REFRESH_INTERVAL_S)."""
    st = request.app.state
    if provider not in st.proxy.providers:
        raise HTTPException(400, f"Unknown provider '{provider}'. Known: {sorted(st.proxy.providers)}")
    row = await st.pool.fetchrow(
        """INSERT INTO model_prices (provider, model, input_per_mtok, output_per_mtok, cached_input_per_mtok,
                                     cache_write_per_mtok, effective_from, notes)
           VALUES ($1, $2, $3, $4, $5, $6, coalesce($7::timestamptz, now()), $8)
           ON CONFLICT (provider, model, effective_from) DO UPDATE SET
               input_per_mtok = EXCLUDED.input_per_mtok, output_per_mtok = EXCLUDED.output_per_mtok,
               cached_input_per_mtok = EXCLUDED.cached_input_per_mtok, cache_write_per_mtok = EXCLUDED.cache_write_per_mtok,
               notes = EXCLUDED.notes
           RETURNING *""",
        provider, model, body.input_per_mtok, body.output_per_mtok, body.cached_input_per_mtok,
        body.cache_write_per_mtok, body.effective_from, body.notes)
    await st.pricebook.refresh(st.pool)
    await audit_safe(st.pool, request, "price.set", f"{provider}/{model}", {
        "input_per_mtok": body.input_per_mtok, "output_per_mtok": body.output_per_mtok,
        "cached_input_per_mtok": body.cached_input_per_mtok, "cache_write_per_mtok": body.cache_write_per_mtok,
        "effective_from": row["effective_from"]})
    out = _price_row(row)
    if not out["active"]:
        out["message"] = "Scheduled: this price applies from effective_from onwards."
    return out


@router.get("/prices/unpriced")
async def unpriced(request: Request, days: int = Query(30, ge=1, le=365)):
    """Models that received traffic but have no price, so their requests have no cost. Add a price, then backfill."""
    rows = await request.app.state.pool.fetch(
        """SELECT provider, model_raw AS model, count(*) AS requests, min(ts) AS first_seen, max(ts) AS last_seen
           FROM llm_requests WHERE cost_usd IS NULL AND ts >= now() - make_interval(days => $1)
           GROUP BY 1, 2 ORDER BY requests DESC""", days)
    return [dict(r) for r in rows]


# Prices still-unpriced events with the CURRENT price and adds the cost to the budget counters, all in one statement
# (and one transaction), so counters and events cannot disagree.
_BACKFILL = """
WITH upd AS (
    UPDATE llm_requests r SET
        model = $3, price_id = $4,
        cost_usd = round((r.input_tokens * $5::numeric + r.cached_tokens * $6::numeric
                          + r.cache_write_tokens * $7::numeric + r.output_tokens * $8::numeric) / 1000000, 8)
    WHERE r.provider = $1 AND r.model_raw = $2 AND r.cost_usd IS NULL AND r.ts >= now() - make_interval(days => $9)
    RETURNING r.virtual_key_id, r.project_id, r.team_id, r.ts, r.cost_usd
), scoped AS (
    SELECT 'key'::text AS scope, virtual_key_id AS id, ts, cost_usd FROM upd WHERE virtual_key_id IS NOT NULL
    UNION ALL SELECT 'project', project_id, ts, cost_usd FROM upd WHERE project_id IS NOT NULL
    UNION ALL SELECT 'team', team_id, ts, cost_usd FROM upd WHERE team_id IS NOT NULL
), agg AS (
    SELECT scope, id, date_trunc('month', ts AT TIME ZONE 'UTC')::date AS period, sum(cost_usd) AS amount
    FROM scoped WHERE cost_usd > 0 GROUP BY 1, 2, 3
), bump AS (
    INSERT INTO budget_usage (scope, scope_id, period_start, spent_usd)
    SELECT scope, id, period, amount FROM agg ORDER BY scope, id, period
    ON CONFLICT (scope, scope_id, period_start)
    DO UPDATE SET spent_usd = budget_usage.spent_usd + EXCLUDED.spent_usd, updated_at = now()
    RETURNING 1
)
SELECT (SELECT count(*) FROM upd) AS events, (SELECT coalesce(sum(cost_usd), 0) FROM upd) AS cost
"""


@router.post("/prices/backfill")
async def backfill_prices(request: Request, days: int = Query(30, ge=1, le=365)):
    """Cost the requests of the last `days` days that were logged before their model had a price."""
    st = request.app.state
    await st.pricebook.refresh(st.pool)
    pairs = await st.pool.fetch(
        "SELECT provider, model_raw FROM llm_requests WHERE cost_usd IS NULL AND model_raw IS NOT NULL "
        "AND ts >= now() - make_interval(days => $1) GROUP BY 1, 2", days)
    done, still_unpriced = [], []
    async with st.pool.acquire() as conn, conn.transaction():
        for r in pairs:
            hit = st.pricebook.lookup(r["provider"], r["model_raw"])
            if hit is None:
                still_unpriced.append({"provider": r["provider"], "model": r["model_raw"]})
                continue
            canonical, p = hit
            res = await conn.fetchrow(_BACKFILL, r["provider"], r["model_raw"], canonical, p.id, p.input,
                                      p.cached_input, p.cache_write, p.output, days)
            done.append({"provider": r["provider"], "model": r["model_raw"], "priced_as": canonical,
                         "events": res["events"], "cost_usd": res["cost"]})
        if done:   # hourly rollups group by model name, which just changed: rebuild the window
            await conn.execute("DELETE FROM usage_hourly WHERE hour >= date_trunc('hour', now() - make_interval(days => $1))", days)
            await conn.execute("SELECT refresh_usage_hourly(make_interval(days => $1))", days)
    await audit_safe(st.pool, request, "price.backfill", f"last {days} days", {"events": sum(d["events"] for d in done), "models": [d["model"] for d in done]})
    return {"updated_events": sum(d["events"] for d in done), "added_cost_usd": sum(d["cost_usd"] for d in done),
            "models": done, "still_unpriced": still_unpriced}


# ================================================================================ desired-state config (gwctl)
@router.get("/config")
async def get_config(request: Request):
    """Current teams, projects, budgets and prices in the same shape that PUT /admin/config accepts."""
    async with request.app.state.pool.acquire() as conn:
        return export_config(await load_current(conn))


@router.put("/config")
async def put_config(body: DesiredConfig, request: Request, apply: bool = False, expect: str | None = Query(
        None, description="plan_id from an earlier preview; the apply is refused if the plan has changed since")):
    """Make teams, projects, budgets and prices match the body.

    Without `apply=true` this only PREVIEWS the changes. Applying is one transaction: all changes land or none do.
    Anything not mentioned in the body is left untouched; a team or project listed without a budget becomes unlimited.
    """
    st = request.app.state
    unknown = sorted(set(body.prices) - set(st.proxy.providers))
    if unknown:
        raise HTTPException(422, f"Unknown provider(s) in prices: {unknown}. Known: {sorted(st.proxy.providers)}")
    async with st.pool.acquire() as conn, conn.transaction():
        if apply:
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('gateway.config.apply'))")   # one apply at a time
        plan = compute_plan(body, await load_current(conn))
        if not apply or not plan["changes"]:
            return {**plan, "applied": False}
        if expect and expect != plan["plan_id"]:
            raise HTTPException(409, f"The plan changed since you previewed it (was {expect}, now {plan['plan_id']}). "
                                     "Someone else changed the configuration: run the plan again.")
        await apply_changes(conn, body, plan)
        await audit(conn, request, "config.apply", plan["plan_id"], {"summary": plan["summary"], "changes": plan["changes"]})
    st.keystore.invalidate()                                       # budgets live inside cached key settings
    if any(c["kind"] == "price" for c in plan["changes"]):
        await st.pricebook.refresh(st.pool)
    return {**plan, "applied": True}


@router.get("/audit")
async def audit_log(request: Request, limit: int = Query(30, ge=1, le=500), action: str | None = None):
    """Most recent admin changes."""
    rows = await request.app.state.pool.fetch(
        "SELECT id, ts, actor, client_ip, action, target, detail FROM admin_audit "
        "WHERE ($2::text IS NULL OR action = $2) ORDER BY ts DESC, id DESC LIMIT $1", limit, action)
    return [dict(r) for r in rows]
