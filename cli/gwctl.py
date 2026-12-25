#!/usr/bin/env python3
"""gwctl: manage the LLM gateway from the command line.

  Configuration as code (teams, projects, budgets, model prices):
      gwctl export -o gateway.yaml        write the live configuration to a file
      gwctl plan   -f gateway.yaml        show what would change (changes nothing)
      gwctl apply  -f gateway.yaml        show the plan, ask, then apply it atomically

  Day-to-day:
      gwctl keys create|list|update|revoke      gwctl budgets      gwctl audit
      gwctl prices list|unpriced|backfill

Settings: GATEWAY_URL (default http://localhost:8000), ADMIN_TOKEN, and optionally GWCTL_ACTOR
(the name recorded in the audit log; defaults to your OS user).
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from decimal import Decimal, InvalidOperation

import httpx
import yaml

CLEAR = ("none", "unlimited", "null")
CACHE_FIELDS = ("cached_input_per_mtok", "cache_write_per_mtok")


class CliError(Exception):
    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


# ----------------------------------------------------------------------------------------- output
_COLOR = False


def paint(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


green, yellow, red, dim, bold = (lambda t, c=c: paint(c, t) for c in ("32", "33", "31", "2", "1"))


def table(headers: list[str], rows: list[list]) -> None:
    rows = [[("" if v is None else str(v)) for v in r] for r in rows]
    widths = [max(len(c) for c in col) for col in zip(headers, *rows)]
    print(bold("  ".join(h.ljust(w) for h, w in zip(headers, widths))))
    for r in rows:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())


def money(v, places: int = 4) -> str:
    return "-" if v is None else f"${float(v):,.{places}f}"


def show(field: str, v):
    if v is None:
        return "unlimited" if field == "monthly_budget_usd" else "(input price)" if field in CACHE_FIELDS else "none"
    return v


def print_plan(plan: dict) -> None:
    s = plan["summary"]
    print(f"{bold('Plan ' + plan['plan_id'])}: {s['create']} to create, {s['update']} to update, {plan['unchanged']} unchanged\n")
    changes = plan["changes"]
    kw = max((len(c["kind"]) for c in changes), default=0)
    nw = max((len(c["name"]) for c in changes), default=0)
    for c in changes:
        if c["action"] == "create":
            detail = "  ".join(f"{k}={show(k, v['to'])}" for k, v in c["changes"].items()
                               if v["to"] is not None or k == "monthly_budget_usd")
            mark = green("+")
        else:
            detail = "  ".join(f"{k}: {show(k, v['from'])} -> {show(k, v['to'])}" for k, v in c["changes"].items())
            mark = yellow("~")
        warn = red("   ! removes a limit") if c["removes_limit"] else ""
        print(f"  {mark} {c['kind'].ljust(kw)}  {c['name'].ljust(nw)}  {detail}{warn}")
    if changes:
        print()
    u = plan["unmanaged"]
    parts = []
    for label, items in (("team", u["teams"]), ("project", u["projects"]), ("price", u["prices"])):
        if items:
            names = ", ".join(items[:4]) + (", ..." if len(items) > 4 else "")
            parts.append(f"{len(items)} {label}{'' if len(items) == 1 else 's'} ({names})")
    if parts:
        print(dim("Not in the file, left unchanged: " + "; ".join(parts)))


# --------------------------------------------------------------------------------------------- API
class Api:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def call(self, method: str, path: str, **kw):
        try:
            r = self.client.request(method, path, **kw)
        except httpx.ConnectError:
            raise CliError(f"cannot reach the gateway at {self.client.base_url}. Is it running? (set GATEWAY_URL or --url)")
        except httpx.TimeoutException:
            raise CliError("the gateway did not answer in time")
        if r.status_code < 400:
            return r.json()
        detail = ""
        try:
            detail = r.json().get("detail", "")
        except Exception:                                   # noqa: BLE001
            detail = r.text[:200]
        if r.status_code == 401:
            raise CliError("the admin token was rejected. Check ADMIN_TOKEN (or --token).")
        if r.status_code == 503:
            raise CliError(f"{detail or 'the admin API is unavailable'}")
        if r.status_code == 422 and isinstance(detail, list):
            lines = ["the configuration is invalid:"]
            for d in detail:
                loc = ".".join(str(p) for p in d.get("loc", []) if p != "body")
                lines.append(f"  {loc or '(root)'}: {d.get('msg')}")
            raise CliError("\n".join(lines))
        raise CliError(f"{r.status_code}: {detail}")


# --------------------------------------------------------------------------------------- helpers
def load_yaml(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except FileNotFoundError:
        raise CliError(f"file not found: {path}")
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
        raise CliError(f"{path} is not valid YAML{where}: {getattr(e, 'problem', e)}")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise CliError(f"{path}: the top level must be a mapping with 'teams' and/or 'prices'")
    return data


def confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        raise CliError("refusing to change anything without confirmation: re-run with --yes")
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def parse_money(text: str) -> str | None:
    if text.lower() in CLEAR:
        return None
    try:
        Decimal(text)
    except InvalidOperation:
        raise CliError(f"not a number: {text!r}")
    return text


def numberize(v):
    """'500' -> 500, '0.075' -> 0.075 so the exported YAML reads naturally."""
    if isinstance(v, dict):
        return {k: numberize(x) for k, x in v.items()}
    if isinstance(v, str):
        try:
            d = Decimal(v)
        except InvalidOperation:
            return v
        return int(d) if d == d.to_integral_value() else float(d)
    return v


# -------------------------------------------------------------------------------------- commands
def cmd_plan(api: Api, args) -> int:
    plan = api.call("PUT", "/admin/config", json=load_yaml(args.file))
    print_plan(plan)
    if not plan["changes"]:
        print("No changes. The gateway matches the file.")
    return 2 if (args.check and plan["changes"]) else 0


def cmd_apply(api: Api, args) -> int:
    body = load_yaml(args.file)
    plan = api.call("PUT", "/admin/config", json=body)
    print_plan(plan)
    if not plan["changes"]:
        print("Nothing to do.")
        return 0
    n = plan["summary"]["create"] + plan["summary"]["update"]
    if not args.yes:
        if plan["summary"]["removes_limit"]:
            print(red(f"! {plan['summary']['removes_limit']} limit(s) will be REMOVED: those budgets become unlimited."))
        if not confirm(f"Apply {n} change(s)?"):
            print("Cancelled. Nothing was changed.")
            return 1
    result = api.call("PUT", "/admin/config", params={"apply": "true", "expect": plan["plan_id"]}, json=body)
    print(green(f"Applied {n} change(s)") + f" (plan {result['plan_id']}). Budgets and prices are live now.")
    return 0


def cmd_export(api: Api, args) -> int:
    cfg = numberize(api.call("GET", "/admin/config"))
    text = ("# Exported from the live gateway. Edit it, then:  gwctl plan -f <file>  and  gwctl apply -f <file>\n"
            "# A team or project WITHOUT monthly_budget_usd is unlimited. Keys are not managed here.\n"
            + yaml.safe_dump(cfg, sort_keys=False, default_flow_style=False))
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"Wrote {args.output}")
    else:
        print(text, end="")
    return 0


def cmd_keys_list(api: Api, args) -> int:
    rows = api.call("GET", "/admin/keys", params={"team": args.team} if args.team else None)
    table(["ID", "NAME", "TEAM/PROJECT", "BUDGET", "SPENT", "RPM", "MODELS", "EXPIRES"],
          [[k["id"], k["name"] or k["prefix"], f"{k['team']}/{k['project'] or '-'}", money(k["monthly_budget_usd"], 2),
            money(k["spent_this_month_usd"]), k["rate_limit_rpm"] or "-", ",".join(k["allowed_models"] or []) or "all",
            (k["expires_at"] or "-")[:10]] for k in rows])
    return 0


def cmd_keys_create(api: Api, args) -> int:
    body = {"team": args.team, "project": args.project, "name": args.name}
    if args.budget is not None:
        body["monthly_budget_usd"] = parse_money(args.budget)
    if args.rpm is not None:
        body["rate_limit_rpm"] = args.rpm
    if args.models:
        body["allowed_models"] = [m.strip() for m in args.models.split(",") if m.strip()]
    if args.expires_days:
        body["expires_in_days"] = args.expires_days
    k = api.call("POST", "/admin/keys", json=body)
    print(f"Created key {k['id']} for {args.team}/{args.project or '-'}\n\n    {bold(k['key'])}\n")
    print(yellow("Store it now. It cannot be shown again."))
    return 0


def cmd_keys_update(api: Api, args) -> int:
    body = {}
    if hasattr(args, "budget"):
        body["monthly_budget_usd"] = parse_money(args.budget)
    if hasattr(args, "rpm"):
        body["rate_limit_rpm"] = None if args.rpm.lower() in CLEAR else int(args.rpm)
    if hasattr(args, "models"):
        body["allowed_models"] = None if args.models.lower() in CLEAR else [m.strip() for m in args.models.split(",") if m.strip()]
    if hasattr(args, "name"):
        body["name"] = args.name
    if not body:
        raise CliError("nothing to update: pass --budget, --rpm, --models or --name (use 'none' to remove a limit)")
    k = api.call("PATCH", f"/admin/keys/{args.id}", json=body)
    print(f"Updated {k['name'] or k['prefix']}: budget {money(k['monthly_budget_usd'], 2)}, rpm {k['rate_limit_rpm'] or '-'}, "
          f"models {','.join(k['allowed_models'] or []) or 'all'}")
    return 0


def cmd_keys_revoke(api: Api, args) -> int:
    api.call("POST", f"/admin/keys/{args.id}/revoke")
    print(f"Revoked {args.id}. It stops working immediately on the instance you called, within 30 s on others.")
    return 0


def cmd_budgets(api: Api, args) -> int:
    rows = api.call("GET", "/admin/budgets")
    table(["SCOPE", "NAME", "BUDGET", "SPENT", "USED"],
          [[r["scope"], r["label"], money(r["limit_usd"], 2), money(r["spent_usd"]),
            "-" if r["used_fraction"] is None else f"{float(r['used_fraction']) * 100:.0f}%"] for r in rows])
    return 0


def cmd_prices_list(api: Api, args) -> int:
    rows = api.call("GET", "/admin/prices", params={"history": "true"} if args.history else None)
    table(["PROVIDER", "MODEL", "INPUT", "OUTPUT", "CACHED IN", "CACHE WRITE", "FROM"],
          [[r["provider"], r["model"], r["input_per_mtok"], r["output_per_mtok"], r["cached_input_per_mtok"] or "-",
            r["cache_write_per_mtok"] or "-", r["effective_from"][:16].replace("T", " ") + ("" if r["active"] else " (scheduled)")]
           for r in rows])
    return 0


def cmd_prices_unpriced(api: Api, args) -> int:
    rows = api.call("GET", "/admin/prices/unpriced", params={"days": args.days})
    if not rows:
        print("Every model that received traffic has a price.")
        return 0
    table(["PROVIDER", "MODEL", "REQUESTS", "LAST SEEN"], [[r["provider"], r["model"], r["requests"], r["last_seen"][:16].replace("T", " ")] for r in rows])
    print(dim("\nAdd them under 'prices:' in your file, apply, then run: gwctl prices backfill"))
    return 0


def cmd_prices_backfill(api: Api, args) -> int:
    r = api.call("POST", "/admin/prices/backfill", params={"days": args.days})
    print(f"Priced {r['updated_events']} earlier request(s), adding ${float(r['added_cost_usd']):.6f} to budgets.")
    for m in r["still_unpriced"]:
        print(yellow(f"  still no price: {m['provider']}/{m['model']}"))
    return 0


def cmd_audit(api: Api, args) -> int:
    rows = api.call("GET", "/admin/audit", params={"limit": args.limit, **({"action": args.action} if args.action else {})})
    table(["WHEN (UTC)", "WHO", "ACTION", "TARGET"], [[r["ts"][:19].replace("T", " "), r["actor"], r["action"], r["target"]] for r in rows])
    return 0


# ------------------------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gwctl", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.getenv("GATEWAY_URL", "http://localhost:8000"), help="gateway address (env GATEWAY_URL)")
    p.add_argument("--token", default=os.getenv("ADMIN_TOKEN"), help="admin token (env ADMIN_TOKEN)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    def add(parent, name, func, help_, **kw):
        sp = parent.add_parser(name, help=help_, description=help_, **kw)
        sp.set_defaults(func=func)
        return sp

    sp = add(sub, "plan", cmd_plan, "Show what applying the file would change. Changes nothing.")
    sp.add_argument("-f", "--file", required=True)
    sp.add_argument("--check", action="store_true", help="exit with status 2 if there are pending changes (for CI drift checks)")
    sp = add(sub, "apply", cmd_apply, "Apply the file: show the plan, ask for confirmation, then change everything in one transaction.")
    sp.add_argument("-f", "--file", required=True)
    sp.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    sp = add(sub, "export", cmd_export, "Write the live configuration as YAML (a starting point for your file).")
    sp.add_argument("-o", "--output")

    keys = add(sub, "keys", None, "Manage API keys.").add_subparsers(dest="keys_cmd", required=True, metavar="action")
    sp = add(keys, "list", cmd_keys_list, "List keys with limits and spend this month.")
    sp.add_argument("--team")
    sp = add(keys, "create", cmd_keys_create, "Create a key. The key is printed once.")
    sp.add_argument("--team", required=True)
    sp.add_argument("--project")
    sp.add_argument("--name")
    sp.add_argument("--budget", help="monthly USD budget for this key")
    sp.add_argument("--rpm", type=int, help="requests per minute")
    sp.add_argument("--models", help="comma-separated allow-list; globs ok, e.g. gpt-4o-mini,claude-*")
    sp.add_argument("--expires-days", type=int)
    sp = add(keys, "update", cmd_keys_update, "Change a key's limits. Use 'none' to remove a limit.")
    sp.add_argument("id")
    for flag in ("--budget", "--rpm", "--models", "--name"):
        sp.add_argument(flag, default=argparse.SUPPRESS)
    sp = add(keys, "revoke", cmd_keys_revoke, "Revoke a key.")
    sp.add_argument("id")

    add(sub, "budgets", cmd_budgets, "Spend against every budget this month.")
    prices = add(sub, "prices", None, "Inspect model prices (change them in the file).").add_subparsers(dest="prices_cmd", required=True, metavar="action")
    sp = add(prices, "list", cmd_prices_list, "Current prices.")
    sp.add_argument("--history", action="store_true")
    sp = add(prices, "unpriced", cmd_prices_unpriced, "Models that received traffic but have no price.")
    sp.add_argument("--days", type=int, default=30)
    sp = add(prices, "backfill", cmd_prices_backfill, "Cost requests that were logged before their model had a price.")
    sp.add_argument("--days", type=int, default=30)
    sp = add(sub, "audit", cmd_audit, "Recent admin changes.")
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--action", help="e.g. config.apply, key.create, price.set")
    return p


def make_client(args) -> httpx.Client:
    if not args.token:
        raise CliError("no admin token: set ADMIN_TOKEN or pass --token")
    try:
        actor = os.getenv("GWCTL_ACTOR") or getpass.getuser()
    except Exception:                                       # noqa: BLE001
        actor = "unknown"
    return httpx.Client(base_url=args.url, timeout=30, headers={"Authorization": f"Bearer {args.token}", "X-Admin-Actor": actor})


def main(argv: list[str] | None = None, client: httpx.Client | None = None) -> int:
    global _COLOR
    _COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    args = build_parser().parse_args(argv)
    try:
        return args.func(Api(client or make_client(args)), args)
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
