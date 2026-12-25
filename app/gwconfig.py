"""Desired-state configuration (the contents of gateway.yaml) and the logic that diffs it against the database.

What the file manages:   teams, projects, their monthly budgets, and model prices.
What it does NOT manage: keys (they are secrets shown once: use `gwctl keys ...`) and anything it does not mention.

Semantics, chosen to be hard to misuse:
  * Entries in the file are created or updated to match it. A team or project listed WITHOUT a budget is
    UNLIMITED, so dropping a budget line removes the limit. The plan flags every removed limit.
  * Things that exist but are not in the file are left alone, never deleted.
  * Prices are append-only history: a changed price inserts a new version effective now.
  * Unknown keys are rejected, so a typo like `monthy_budget_usd` is an error instead of silently ignored.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator


def _number(v: Any) -> Any:
    if isinstance(v, bool):
        raise ValueError("must be a number, not true/false")
    if isinstance(v, float):
        return Decimal(str(v))          # YAML gives floats; 0.075 must stay exactly 0.075
    return v


Budget = Annotated[Decimal, BeforeValidator(_number), Field(ge=0, max_digits=14, decimal_places=4)]
Price = Annotated[Decimal, BeforeValidator(_number), Field(ge=0, max_digits=12, decimal_places=6)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectCfg(_Strict):
    monthly_budget_usd: Budget | None = None


class TeamCfg(_Strict):
    monthly_budget_usd: Budget | None = None
    projects: dict[str, ProjectCfg | None] = Field(default_factory=dict)


class PriceCfg(_Strict):
    input_per_mtok: Price
    output_per_mtok: Price
    cached_input_per_mtok: Price | None = None      # None = billed at the input price
    cache_write_per_mtok: Price | None = None       # None = billed at the input price
    notes: str | None = Field(None, max_length=500)  # informational; never part of the comparison


class DesiredConfig(_Strict):
    teams: dict[str, TeamCfg | None] = Field(default_factory=dict)
    prices: dict[str, dict[str, PriceCfg]] = Field(default_factory=dict)   # provider -> model -> price

    @model_validator(mode="after")
    def _names(self) -> "DesiredConfig":
        def check(kind: str, name: str, slash_ok: bool = False) -> None:
            if not name or name != name.strip() or len(name) > 200 or any(ord(c) < 32 for c in name) or ("/" in name and not slash_ok):
                raise ValueError(f"invalid {kind} name {name!r}: must be non-empty, without surrounding spaces, control characters or '/'")
        for team, cfg in self.teams.items():
            check("team", team)
            for project in (cfg.projects if cfg else {}):
                check("project", project)
        for provider, models in self.prices.items():
            check("provider", provider)
            for model in models:
                check("model", model, slash_ok=True)
        return self


# ----------------------------------------------------------------------------------- current state
MISSING = object()
PRICE_FIELDS = ("input_per_mtok", "output_per_mtok", "cached_input_per_mtok", "cache_write_per_mtok")


@dataclass
class Current:
    teams: dict[str, Decimal | None]
    projects: dict[tuple[str, str], Decimal | None]
    prices: dict[tuple[str, str], dict[str, Decimal | None]]


async def load_current(conn) -> Current:
    teams = {r["name"]: r["monthly_budget_usd"] for r in await conn.fetch("SELECT name, monthly_budget_usd FROM teams")}
    projects = {(r["team"], r["name"]): r["monthly_budget_usd"] for r in await conn.fetch(
        "SELECT t.name AS team, p.name, p.monthly_budget_usd FROM projects p JOIN teams t ON t.id = p.team_id")}
    prices = {(r["provider"], r["model"]): {f: r[f] for f in PRICE_FIELDS}
              for r in await conn.fetch(
        """SELECT DISTINCT ON (provider, model) provider, model, input_per_mtok, output_per_mtok,
                  cached_input_per_mtok, cache_write_per_mtok
           FROM model_prices WHERE effective_from <= now() ORDER BY provider, model, effective_from DESC""")}
    return Current(teams, projects, prices)


def fmt(d: Decimal | None) -> str | None:
    """Canonical text for a number: 500.0000 -> '500', 0.1500 -> '0.15'."""
    return None if d is None else format(d.normalize(), "f")


def export_config(cur: Current) -> dict:
    """Current state in the same shape as the file, so  export -> edit -> apply  round-trips."""
    teams: dict[str, dict] = {}
    for name in sorted(cur.teams):
        entry: dict[str, Any] = {}
        if cur.teams[name] is not None:
            entry["monthly_budget_usd"] = fmt(cur.teams[name])
        projects = {}
        for (t, p), budget in sorted(cur.projects.items()):
            if t == name:
                projects[p] = {"monthly_budget_usd": fmt(budget)} if budget is not None else {}
        if projects:
            entry["projects"] = projects
        teams[name] = entry
    prices: dict[str, dict] = {}
    for (provider, model), row in sorted(cur.prices.items()):
        prices.setdefault(provider, {})[model] = {k: fmt(v) for k, v in row.items() if v is not None}
    return {"teams": teams, "prices": prices}


# -------------------------------------------------------------------------------------- planning
def _change(action: str, kind: str, name: str, fields: dict[str, tuple]) -> dict:
    ch = {"action": action, "kind": kind, "name": name,
          "changes": {k: {"from": fmt(a), "to": fmt(b)} for k, (a, b) in fields.items()}}
    ch["removes_limit"] = (kind in ("team", "project") and "monthly_budget_usd" in fields
                           and fields["monthly_budget_usd"][0] is not None and fields["monthly_budget_usd"][1] is None)
    return ch


def compute_plan(desired: DesiredConfig, cur: Current) -> dict:
    changes: list[dict] = []
    unchanged = 0
    want_teams = {n: (t or TeamCfg()) for n, t in desired.teams.items()}
    want_projects: set[tuple[str, str]] = set()

    for name in sorted(want_teams):
        team = want_teams[name]
        old = cur.teams.get(name, MISSING)
        if old is MISSING:
            changes.append(_change("create", "team", name, {"monthly_budget_usd": (None, team.monthly_budget_usd)}))
        elif old != team.monthly_budget_usd:
            changes.append(_change("update", "team", name, {"monthly_budget_usd": (old, team.monthly_budget_usd)}))
        else:
            unchanged += 1
        for pname in sorted(team.projects):
            budget = (team.projects[pname] or ProjectCfg()).monthly_budget_usd
            want_projects.add((name, pname))
            oldp = cur.projects.get((name, pname), MISSING)
            if oldp is MISSING:
                changes.append(_change("create", "project", f"{name}/{pname}", {"monthly_budget_usd": (None, budget)}))
            elif oldp != budget:
                changes.append(_change("update", "project", f"{name}/{pname}", {"monthly_budget_usd": (oldp, budget)}))
            else:
                unchanged += 1

    want_prices: set[tuple[str, str]] = set()
    for provider in sorted(desired.prices):
        for model in sorted(desired.prices[provider]):
            cfg = desired.prices[provider][model]
            new = {f: getattr(cfg, f) for f in PRICE_FIELDS}
            want_prices.add((provider, model))
            old = cur.prices.get((provider, model))
            if old is None:
                changes.append(_change("create", "price", f"{provider}/{model}", {f: (None, v) for f, v in new.items()}))
            elif any(old[f] != new[f] for f in PRICE_FIELDS):
                changes.append(_change("update", "price", f"{provider}/{model}",
                                       {f: (old[f], new[f]) for f in PRICE_FIELDS if old[f] != new[f]}))
            else:
                unchanged += 1

    unmanaged = {
        "teams": sorted(set(cur.teams) - set(want_teams)),
        "projects": sorted(f"{t}/{p}" for (t, p) in cur.projects if (t, p) not in want_projects),
        "prices": sorted(f"{p}/{m}" for (p, m) in cur.prices if (p, m) not in want_prices),
    }
    summary = {"create": sum(c["action"] == "create" for c in changes), "update": sum(c["action"] == "update" for c in changes),
               "unchanged": unchanged, "removes_limit": sum(c["removes_limit"] for c in changes)}
    plan_id = hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()[:12]
    return {"plan_id": plan_id, "changes": changes, "unchanged": unchanged, "unmanaged": unmanaged, "summary": summary}


# --------------------------------------------------------------------------------------- applying
_PRICE_UPSERT = """
INSERT INTO model_prices (provider, model, input_per_mtok, output_per_mtok, cached_input_per_mtok,
                          cache_write_per_mtok, effective_from, notes)
VALUES ($1, $2, $3, $4, $5, $6, now(), $7)
ON CONFLICT (provider, model, effective_from) DO UPDATE SET
    input_per_mtok = EXCLUDED.input_per_mtok, output_per_mtok = EXCLUDED.output_per_mtok,
    cached_input_per_mtok = EXCLUDED.cached_input_per_mtok, cache_write_per_mtok = EXCLUDED.cache_write_per_mtok,
    notes = EXCLUDED.notes
"""


async def apply_changes(conn, desired: DesiredConfig, plan: dict) -> None:
    """Runs inside the caller's transaction: either every change lands or none does."""
    want_teams = {n: (t or TeamCfg()) for n, t in desired.teams.items()}
    for ch in plan["changes"]:
        kind, name = ch["kind"], ch["name"]
        if kind == "team":
            await conn.execute(
                "INSERT INTO teams (name, monthly_budget_usd) VALUES ($1, $2) "
                "ON CONFLICT (name) DO UPDATE SET monthly_budget_usd = EXCLUDED.monthly_budget_usd",
                name, want_teams[name].monthly_budget_usd)
        elif kind == "project":
            team, _, project = name.partition("/")
            budget = (want_teams[team].projects[project] or ProjectCfg()).monthly_budget_usd
            team_id = await conn.fetchval("SELECT id FROM teams WHERE name = $1", team)
            await conn.execute(
                "INSERT INTO projects (team_id, name, monthly_budget_usd) VALUES ($1, $2, $3) "
                "ON CONFLICT (team_id, name) DO UPDATE SET monthly_budget_usd = EXCLUDED.monthly_budget_usd",
                team_id, project, budget)
        elif kind == "price":
            provider, _, model = name.partition("/")
            p = desired.prices[provider][model]
            await conn.execute(_PRICE_UPSERT, provider, model, p.input_per_mtok, p.output_per_mtok,
                               p.cached_input_per_mtok, p.cache_write_per_mtok, p.notes or "applied from desired-state config")
