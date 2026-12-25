"""gwctl against a fake gateway: checks which requests it sends and what it prints."""
import json
import sys

import httpx
import pytest
import yaml

from app.gwconfig import DesiredConfig
from cli import gwctl

CREATE = {"action": "create", "kind": "team", "name": "search", "removes_limit": False,
          "changes": {"monthly_budget_usd": {"from": None, "to": "500"}}}
REMOVE = {"action": "update", "kind": "project", "name": "search/rerank", "removes_limit": True,
          "changes": {"monthly_budget_usd": {"from": "20", "to": None}}}
UNMANAGED = {"teams": ["old-team"], "projects": [], "prices": ["openai/gpt-4o", "openai/gpt-4o-mini"]}


def plan(*changes, unchanged=0):
    s = {"create": sum(c["action"] == "create" for c in changes), "update": sum(c["action"] == "update" for c in changes),
         "unchanged": unchanged, "removes_limit": sum(c["removes_limit"] for c in changes)}
    return {"plan_id": "abc123def456", "changes": list(changes), "unchanged": unchanged, "unmanaged": UNMANAGED, "summary": s, "applied": False}


class Fake:
    def __init__(self, preview, status=200, apply_status=200):
        self.preview, self.status, self.apply_status, self.requests = preview, status, apply_status, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/admin/config" and request.method == "PUT":
            if request.url.params.get("apply") == "true":
                return httpx.Response(self.apply_status, json={**self.preview, "applied": True} if self.apply_status == 200
                                      else {"detail": "The plan changed since you previewed it"})
            return httpx.Response(self.status, json=self.preview)
        return httpx.Response(404, json={"detail": "unexpected request"})

    def client(self):
        return httpx.Client(base_url="http://gw", transport=httpx.MockTransport(self), headers={"Authorization": "Bearer t"})


@pytest.fixture
def cfgfile(tmp_path):
    p = tmp_path / "gateway.yaml"
    p.write_text("teams:\n  search:\n    monthly_budget_usd: 500\n")
    return str(p)


def run(argv, fake, capsys):
    code = gwctl.main(argv, client=fake.client())
    out = capsys.readouterr()
    return code, out.out, out.err


class Tty:
    def isatty(self): return True
    def read(self, *a): return ""


# ------------------------------------------------------------------------------------------ plan
def test_plan_prints_the_changes_and_what_it_leaves_alone(cfgfile, capsys):
    fake = Fake(plan(CREATE, REMOVE, unchanged=3))
    code, out, _ = run(["plan", "-f", cfgfile], fake, capsys)
    assert code == 0 and len(fake.requests) == 1 and "apply" not in fake.requests[0].url.params
    assert "1 to create, 1 to update, 3 unchanged" in out
    assert "+ team" in out and "monthly_budget_usd=500" in out
    assert "monthly_budget_usd: 20 -> unlimited" in out and "removes a limit" in out
    assert "left unchanged: 1 team (old-team); 2 prices (openai/gpt-4o, openai/gpt-4o-mini)" in out


def test_plan_check_exit_codes_for_ci(cfgfile, capsys):
    assert run(["plan", "-f", cfgfile, "--check"], Fake(plan(CREATE)), capsys)[0] == 2
    code, out, _ = run(["plan", "-f", cfgfile, "--check"], Fake(plan()), capsys)
    assert code == 0 and "No changes" in out


def test_the_file_is_sent_to_the_gateway_as_json(cfgfile, capsys):
    fake = Fake(plan())
    run(["plan", "-f", cfgfile], fake, capsys)
    assert json.loads(fake.requests[0].content) == {"teams": {"search": {"monthly_budget_usd": 500}}}


# ------------------------------------------------------------------------------------------ apply
def test_apply_yes_sends_the_previewed_plan_id_with_the_apply_request(cfgfile, capsys):
    fake = Fake(plan(CREATE))
    code, out, _ = run(["apply", "-f", cfgfile, "--yes"], fake, capsys)
    assert code == 0 and len(fake.requests) == 2
    assert dict(fake.requests[1].url.params) == {"apply": "true", "expect": "abc123def456"}
    assert "Applied 1 change(s)" in out


def test_apply_without_yes_in_a_script_refuses_instead_of_changing_things(cfgfile, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", type("S", (), {"isatty": lambda self: False})())
    fake = Fake(plan(CREATE))
    code, _, err = run(["apply", "-f", cfgfile], fake, capsys)
    assert code == 1 and "--yes" in err and len(fake.requests) == 1                # only the preview was sent


@pytest.mark.parametrize("answer,applied", [("n", False), ("", False), ("y", True), ("YES", True)])
def test_apply_interactive_confirmation(cfgfile, capsys, monkeypatch, answer, applied):
    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr("builtins.input", lambda prompt="": answer)
    fake = Fake(plan(CREATE))
    code, out, _ = run(["apply", "-f", cfgfile], fake, capsys)
    assert (len(fake.requests) == 2) is applied and code == (0 if applied else 1)
    assert ("Applied" in out) is applied and ("Cancelled" in out) is not applied


def test_removing_limits_gets_an_extra_warning_before_the_prompt(cfgfile, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    _, out, _ = run(["apply", "-f", cfgfile], Fake(plan(REMOVE)), capsys)
    assert "1 limit(s) will be REMOVED" in out


def test_apply_with_nothing_to_do_makes_no_second_request(cfgfile, capsys):
    fake = Fake(plan())
    code, out, _ = run(["apply", "-f", cfgfile, "--yes"], fake, capsys)
    assert code == 0 and "Nothing to do" in out and len(fake.requests) == 1


def test_a_plan_that_changed_underneath_you_is_reported_not_applied_silently(cfgfile, capsys):
    code, _, err = run(["apply", "-f", cfgfile, "--yes"], Fake(plan(CREATE), apply_status=409), capsys)
    assert code == 1 and "409" in err and "changed" in err


# --------------------------------------------------------------------------------------- errors
def test_helpful_errors(cfgfile, capsys, tmp_path):
    assert "token was rejected" in run(["plan", "-f", cfgfile], Fake(plan(), status=401), capsys)[2]
    bad = {"detail": [{"loc": ["body", "teams", "search", "monthy_budget_usd"], "msg": "Extra inputs are not permitted", "type": "x"}]}
    code, _, err = run(["plan", "-f", cfgfile], Fake(bad, status=422), capsys)
    assert code == 1 and "teams.search.monthy_budget_usd: Extra inputs are not permitted" in err and "body" not in err
    assert "file not found" in run(["plan", "-f", str(tmp_path / "nope.yaml")], Fake(plan()), capsys)[2]
    broken = tmp_path / "broken.yaml"; broken.write_text("teams:\n  search: [unclosed\n")
    assert "not valid YAML (line" in run(["plan", "-f", str(broken)], Fake(plan()), capsys)[2]
    listy = tmp_path / "list.yaml"; listy.write_text("- a\n- b\n")
    assert "top level must be a mapping" in run(["plan", "-f", str(listy)], Fake(plan()), capsys)[2]


def test_unreachable_gateway_and_missing_token(cfgfile, capsys, monkeypatch):
    def refuse(request): raise httpx.ConnectError("refused")
    client = httpx.Client(base_url="http://gw", transport=httpx.MockTransport(refuse))
    assert gwctl.main(["plan", "-f", cfgfile], client=client) == 1
    assert "cannot reach the gateway at http://gw" in capsys.readouterr().err
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    assert gwctl.main(["plan", "-f", cfgfile]) == 1
    assert "no admin token" in capsys.readouterr().err


# --------------------------------------------------------------------------------------- export
def test_export_writes_readable_yaml_that_the_server_accepts_back(tmp_path, capsys):
    exported = {"teams": {"search": {"monthly_budget_usd": "500", "projects": {"p": {"monthly_budget_usd": "100.5"}, "q": {}}}, "free": {}},
                "prices": {"openai": {"gpt-4o-mini": {"input_per_mtok": "0.15", "output_per_mtok": "0.6", "cached_input_per_mtok": "0.075"}}}}
    handler = lambda request: httpx.Response(200, json=exported)
    out = tmp_path / "out.yaml"
    client = httpx.Client(base_url="http://gw", transport=httpx.MockTransport(handler))
    assert gwctl.main(["export", "-o", str(out)], client=client) == 0
    text = out.read_text()
    assert "monthly_budget_usd: 500\n" in text and "input_per_mtok: 0.15" in text and "'500'" not in text    # numbers, not quoted strings
    DesiredConfig.model_validate(yaml.safe_load(text))                                                       # and it validates


# ------------------------------------------------------------------------------------------ keys
def test_keys_create_prints_the_key_once_with_a_warning(capsys):
    seen = {}
    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "k1", "key": "gw-SECRET123"})
    client = httpx.Client(base_url="http://gw", transport=httpx.MockTransport(handler))
    assert gwctl.main(["keys", "create", "--team", "search", "--project", "p", "--budget", "25", "--rpm", "60",
                       "--models", "gpt-4o-mini, claude-*"], client=client) == 0
    out = capsys.readouterr().out
    assert "gw-SECRET123" in out and "cannot be shown again" in out
    assert seen["body"] == {"team": "search", "project": "p", "name": None, "monthly_budget_usd": "25", "rate_limit_rpm": 60,
                            "allowed_models": ["gpt-4o-mini", "claude-*"]}


def test_keys_update_sends_only_what_you_pass_and_none_clears_a_limit(capsys):
    seen = {}
    def handler(request):
        seen["body"], seen["method"] = json.loads(request.content), request.method
        return httpx.Response(200, json={"name": "k", "prefix": "gw-x", "monthly_budget_usd": None, "rate_limit_rpm": 5, "allowed_models": None})
    client = httpx.Client(base_url="http://gw", transport=httpx.MockTransport(handler))
    assert gwctl.main(["keys", "update", "abc", "--budget", "none", "--rpm", "5"], client=client) == 0
    assert seen == {"body": {"monthly_budget_usd": None, "rate_limit_rpm": 5}, "method": "PATCH"}
    assert gwctl.main(["keys", "update", "abc"], client=client) == 1
    assert "nothing to update" in capsys.readouterr().err
    assert gwctl.main(["keys", "create", "--team", "t", "--budget", "lots"], client=client) == 1
    assert "not a number" in capsys.readouterr().err
