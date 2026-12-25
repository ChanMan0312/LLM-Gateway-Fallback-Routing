"""End-to-end check of gwctl against a running gateway (real CLI process, real HTTP, real database).

    ADMIN_TOKEN=admin-secret python scripts/smoke_gwctl.py
"""
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
GW = os.getenv("GATEWAY_URL", "http://localhost:8000")
TOKEN = os.environ["ADMIN_TOKEN"]
ENV = {**os.environ, "GATEWAY_URL": GW, "GWCTL_ACTOR": "smoke-tester", "NO_COLOR": "1"}
RUN = secrets.token_hex(3)
TEAM, MODEL = f"cfg-{RUN}", f"gpt-x-{RUN}"
results: list[bool] = []
http = httpx.Client(base_url=GW, timeout=30, headers={"Authorization": f"Bearer {TOKEN}"})


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail else ""))


def gw(*args):
    r = subprocess.run([sys.executable, str(ROOT / "cli" / "gwctl.py"), *args], capture_output=True, text=True, env=ENV, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout, r.stderr


def team_row():
    return next((t for t in http.get("/admin/teams").json() if t["team"] == TEAM), None)


def write(path, budget="5", extra=""):
    budget_line = f"    monthly_budget_usd: {budget}\n" if budget is not None else ""
    Path(path).write_text(f"""teams:
  {TEAM}:
{budget_line}    projects:
      web:
        monthly_budget_usd: 2
      batch: {{}}
prices:
  openai:
    {MODEL}:
      input_per_mtok: 1.0
      output_per_mtok: 2.0
{extra}""")


def chat(key):
    return httpx.post(f"{GW}/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                      json={"model": MODEL, "messages": [{"role": "user", "content": "Say hello"}]}, timeout=30).status_code


with tempfile.TemporaryDirectory() as tmp:
    f = str(Path(tmp) / "gateway.yaml")
    write(f)

    # ---- preview, then create ------------------------------------------------------------------------------------
    code, out, _ = gw("plan", "-f", f)
    check("plan previews creations and changes nothing", code == 0 and "4 to create" in out and team_row() is None, out.splitlines()[0])
    check("plan reports existing things it leaves alone", "left unchanged" in out)
    check("plan --check exits 2 while changes are pending", gw("plan", "-f", f, "--check")[0] == 2)
    code, _, err = gw("apply", "-f", f)
    check("apply without --yes in a script refuses, changing nothing", code == 1 and "--yes" in err and team_row() is None)
    code, out, _ = gw("apply", "-f", f, "--yes")
    t = team_row()
    check("apply --yes creates team, projects and budgets", code == 0 and t and float(t["monthly_budget_usd"]) == 5
          and {p["project"]: p["monthly_budget_usd"] for p in t["projects"]}.keys() == {"web", "batch"}, out.strip().splitlines()[-1])
    check("project budget stored, project without one is unlimited",
          {p["project"]: (float(p["monthly_budget_usd"]) if p["monthly_budget_usd"] else None) for p in t["projects"]} == {"web": 2.0, "batch": None})
    code, out, _ = gw("plan", "-f", f, "--check")
    check("applying twice changes nothing (idempotent)", code == 0 and "No changes" in out)

    # ---- the applied price and budget are live immediately -----------------------------------------------------------------
    code, out, _ = gw("keys", "create", "--team", TEAM, "--project", "web", "--name", f"k-{RUN}")
    key = re.search(r"gw-[A-Za-z0-9_\-]+", out).group(0)
    check("keys create prints the key", code == 0 and "cannot be shown again" in out)
    check("request succeeds under the budget", chat(key) == 200)
    time.sleep(2.2)
    spent = float(http.get("/admin/keys", params={"team": TEAM}).json()[0]["spent_this_month_usd"])
    check("price from the file is live immediately (request was costed)", spent > 0, f"${spent:.8f}")

    write(f, budget="0")
    code, out, _ = gw("plan", "-f", f)
    check("plan shows the budget change as before -> after", "monthly_budget_usd: 5 -> 0" in out)
    gw("apply", "-f", f, "--yes")
    check("budget 0 blocks requests right away (402)", chat(key) == 402)
    write(f, budget="5")
    gw("apply", "-f", f, "--yes")
    check("restoring the budget unblocks right away", chat(key) == 200)

    # ---- removing a limit is flagged and needs consent ---------------------------------------------------------------------------
    write(f, budget=None)
    code, out, _ = gw("plan", "-f", f)
    check("dropping a budget line is flagged as removing a limit", "removes a limit" in out and "5 -> unlimited" in out)
    code, _, err = gw("apply", "-f", f)
    check("...and cannot be applied without explicit consent", code == 1 and float(team_row()["monthly_budget_usd"]) == 5)
    gw("apply", "-f", f, "--yes")
    check("with --yes the team becomes unlimited", team_row()["monthly_budget_usd"] is None)

    # ---- mistakes are caught ----------------------------------------------------------------------------------------------------------
    write(f, budget="5")
    Path(f).write_text(Path(f).read_text().replace("monthly_budget_usd: 5", "monthy_budget_usd: 5"))
    code, _, err = gw("plan", "-f", f)
    check("a typo in a field name is an error, not silently ignored", code == 1 and f"teams.{TEAM}.monthy_budget_usd" in err, err.strip().splitlines()[-1])
    write(f, budget="5", extra="  nonsense:\n    m:\n      input_per_mtok: 1\n      output_per_mtok: 1\n")
    code, _, err = gw("plan", "-f", f)
    check("an unknown provider is rejected", code == 1 and "Unknown provider" in err)
    check("a wrong admin token is explained", "token was rejected" in subprocess.run(
        [sys.executable, str(ROOT / "cli" / "gwctl.py"), "plan", "-f", f], capture_output=True, text=True, env={**ENV, "ADMIN_TOKEN": "wrong"}).stderr)

    # ---- someone else changes things between plan and apply -------------------------------------------------------------------------------
    write(f, budget="1")
    body_plan = httpx.Client(base_url=GW, headers=http.headers)
    import yaml
    body = yaml.safe_load(Path(f).read_text())
    plan_id = http.put("/admin/config", json=body).json()["plan_id"]
    http.put(f"/admin/teams/{TEAM}", json={"monthly_budget_usd": "7"})           # a colleague edits the budget meanwhile
    r = http.put("/admin/config", params={"apply": "true", "expect": plan_id}, json=body)
    check("an approved plan that went stale is refused (409)", r.status_code == 409, r.json()["detail"][:60])
    check("...and nothing was overwritten", float(team_row()["monthly_budget_usd"]) == 7)

    # ---- export round-trips ------------------------------------------------------------------------------------------------------------------
    out_file = str(Path(tmp) / "export.yaml")
    code, _, _ = gw("export", "-o", out_file)
    code2, out2, _ = gw("plan", "-f", out_file, "--check")
    check("export -> plan shows no changes (round-trip)", code == 0 and code2 == 0 and "No changes" in out2)

    # ---- audit + the shipped example + read-only commands ---------------------------------------------------------------------------------------
    code, out, _ = gw("audit", "--action", "config.apply")
    applies = [l for l in out.splitlines() if "smoke-tester" in l]
    check("every apply is in the audit log with the actor", code == 0 and len(applies) >= 4, f"{len(applies)} entries")
    code, out, _ = gw("plan", "-f", str(ROOT / "gateway.example.yaml"))
    check("the shipped gateway.example.yaml is valid", code == 0 and "Plan" in out)
    for cmd in (["budgets"], ["keys", "list"], ["prices", "list"], ["prices", "unpriced"]):
        check(f"gwctl {' '.join(cmd)} works", gw(*cmd)[0] == 0)

sys.exit(0 if all(results) else 1)
