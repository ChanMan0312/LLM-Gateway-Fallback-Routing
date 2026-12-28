from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.gwconfig import Current, DesiredConfig, compute_plan, export_config, fmt


def cfg(**kw):
    return DesiredConfig.model_validate(kw)


def cur(teams=None, projects=None, prices=None):
    return Current(teams or {}, projects or {}, prices or {})


PRICE = {"input_per_mtok": D("0.15"), "output_per_mtok": D("0.60"), "cached_input_per_mtok": D("0.075"), "cache_write_per_mtok": None}
YAML_PRICE = {"input_per_mtok": 0.15, "output_per_mtok": 0.6, "cached_input_per_mtok": 0.075}


# ------------------------------------------------------------------------------------------ planning
def test_everything_is_created_from_an_empty_database():
    plan = compute_plan(cfg(teams={"search": {"monthly_budget_usd": 500, "projects": {"autocomplete": {"monthly_budget_usd": 100}, "rerank": {}}}},
                            prices={"openai": {"gpt-4o-mini": YAML_PRICE}}), cur())
    got = [(c["action"], c["kind"], c["name"]) for c in plan["changes"]]
    assert got == [("create", "team", "search"), ("create", "project", "search/autocomplete"),
                   ("create", "project", "search/rerank"), ("create", "price", "openai/gpt-4o-mini")]
    assert plan["changes"][0]["changes"]["monthly_budget_usd"] == {"from": None, "to": "500"}
    assert plan["changes"][2]["changes"]["monthly_budget_usd"] == {"from": None, "to": None}     # project without a budget
    assert plan["summary"] == {"create": 4, "update": 0, "unchanged": 0, "removes_limit": 0}


def test_matching_state_means_no_changes_and_decimal_scale_does_not_matter():
    live = cur({"search": D("500.0000")}, {("search", "p"): D("100.0000")}, {("openai", "gpt-4o-mini"): PRICE})
    plan = compute_plan(cfg(teams={"search": {"monthly_budget_usd": 500, "projects": {"p": {"monthly_budget_usd": "100"}}}},
                            prices={"openai": {"gpt-4o-mini": YAML_PRICE}}), live)
    assert plan["changes"] == [] and plan["unchanged"] == 3


def test_budget_change_shows_before_and_after():
    plan = compute_plan(cfg(teams={"search": {"monthly_budget_usd": 750}}), cur({"search": D("500")}))
    (c,) = plan["changes"]
    assert (c["action"], c["changes"]["monthly_budget_usd"], c["removes_limit"]) == ("update", {"from": "500", "to": "750"}, False)


def test_omitting_a_budget_removes_the_limit_and_the_plan_says_so():
    plan = compute_plan(cfg(teams={"search": {"projects": {"p": None}}}), cur({"search": D("500")}, {("search", "p"): D("20")}))
    assert [c["removes_limit"] for c in plan["changes"]] == [True, True]
    assert plan["summary"]["removes_limit"] == 2 and plan["changes"][0]["changes"]["monthly_budget_usd"]["to"] is None


def test_a_bare_team_entry_in_yaml_is_unlimited_not_an_error():
    plan = compute_plan(cfg(teams={"support": None}), cur())
    assert plan["changes"][0]["changes"]["monthly_budget_usd"] == {"from": None, "to": None}


def test_things_missing_from_the_file_are_reported_but_never_touched():
    live = cur({"a": None, "b": D("9")}, {("a", "x"): None, ("b", "y"): D("5")}, {("openai", "gpt-4o"): PRICE})
    plan = compute_plan(cfg(teams={"a": {"projects": {"x": {}}}}), live)
    assert plan["changes"] == []
    assert plan["unmanaged"] == {"teams": ["b"], "projects": ["b/y"], "prices": ["openai/gpt-4o"]}


def test_price_update_lists_only_the_fields_that_differ():
    live = cur(prices={("openai", "gpt-4o-mini"): PRICE})
    plan = compute_plan(cfg(prices={"openai": {"gpt-4o-mini": {**YAML_PRICE, "output_per_mtok": 0.8}}}), live)
    (c,) = plan["changes"]
    assert c["action"] == "update" and c["changes"] == {"output_per_mtok": {"from": "0.6", "to": "0.8"}}


def test_price_cache_fields_none_versus_value_are_different_and_notes_are_ignored():
    live = cur(prices={("openai", "m"): PRICE})
    drop_cache = compute_plan(cfg(prices={"openai": {"m": {"input_per_mtok": 0.15, "output_per_mtok": 0.6}}}), live)
    assert drop_cache["changes"][0]["changes"] == {"cached_input_per_mtok": {"from": "0.075", "to": None}}
    notes_only = compute_plan(cfg(prices={"openai": {"m": {**YAML_PRICE, "notes": "re-checked"}}}), live)
    assert notes_only["changes"] == []


def test_plan_id_is_stable_and_changes_with_the_plan():
    d1, d2 = cfg(teams={"a": {"monthly_budget_usd": 1}}), cfg(teams={"a": {"monthly_budget_usd": 2}})
    assert compute_plan(d1, cur())["plan_id"] == compute_plan(d1, cur())["plan_id"]
    assert compute_plan(d1, cur())["plan_id"] != compute_plan(d2, cur())["plan_id"]


def test_export_round_trips_into_an_empty_plan():
    live = cur({"search": D("500.0000"), "free": None}, {("search", "p"): D("100"), ("search", "q"): None},
               {("openai", "gpt-4o-mini"): PRICE, ("anthropic", "claude-3-5-haiku"): {"input_per_mtok": D("0.8"), "output_per_mtok": D("4"), "cached_input_per_mtok": None, "cache_write_per_mtok": D("1")}})
    exported = export_config(live)
    assert exported["teams"]["search"] == {"monthly_budget_usd": "500", "projects": {"p": {"monthly_budget_usd": "100"}, "q": {}}}
    assert exported["teams"]["free"] == {}
    assert compute_plan(DesiredConfig.model_validate(exported), live)["changes"] == []


def test_fmt_normalizes_numbers():
    assert [fmt(D("500.0000")), fmt(D("0.1500")), fmt(D("0")), fmt(D("0.0000")), fmt(None)] == ["500", "0.15", "0", "0", None]


# --------------------------------------------------------------------------------------- validation
def test_unknown_fields_are_rejected_so_typos_cannot_silently_do_nothing():
    with pytest.raises(ValidationError) as e:
        cfg(teams={"search": {"monthy_budget_usd": 5}})
    assert "monthy_budget_usd" in str(e.value) and "Extra inputs" in str(e.value)
    with pytest.raises(ValidationError):
        cfg(team={})                                        # top-level typo


@pytest.mark.parametrize("bad", [-1, "abc", True, 0.00001, 1e15])
def test_bad_budgets_are_rejected(bad):
    with pytest.raises(ValidationError):
        cfg(teams={"a": {"monthly_budget_usd": bad}})


def test_yaml_floats_keep_their_exact_decimal_value():
    d = cfg(prices={"openai": {"m": {"input_per_mtok": 0.1, "output_per_mtok": 0.075}}})
    p = d.prices["openai"]["m"]
    assert (p.input_per_mtok, p.output_per_mtok) == (D("0.1"), D("0.075"))       # not 0.1000000000000000055...


@pytest.mark.parametrize("name", ["", " padded", "a/b", "x" * 201, "tab\there"])
def test_bad_team_names_are_rejected(name):
    with pytest.raises(ValidationError):
        cfg(teams={name: {}})


def test_model_names_may_contain_slashes_but_prices_must_be_complete():
    cfg(prices={"openai": {"org/model:v1": {"input_per_mtok": 1, "output_per_mtok": 2}}})
    with pytest.raises(ValidationError):
        cfg(prices={"openai": {"m": {"input_per_mtok": 1}}})
