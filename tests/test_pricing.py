from decimal import Decimal

from app.events import Usage
from app.pricing import Price, PriceBook, compute_cost


def row(i, provider, model, inp, out, cached=None, write=None):
    return dict(id=i, provider=provider, model=model, input_per_mtok=inp, output_per_mtok=out,
                cached_input_per_mtok=cached, cache_write_per_mtok=write)


def book():
    b = PriceBook()
    b.load([row(1, "openai", "gpt-4o", "2.50", "10.00", "1.25"),
            row(2, "openai", "gpt-4o-mini", "0.15", "0.60", "0.075"),
            row(3, "anthropic", "claude-sonnet-4", "3.00", "15.00", "0.30", "3.75"),
            row(4, "openai", "text-embedding-3-small", "0.02", "0")])
    return b


def test_cost_is_exact_decimal_math():
    p = Price(1, Decimal("3"), Decimal("15"), Decimal("0.30"), Decimal("3.75"))
    u = Usage(input_tokens=1_000, cached_tokens=10_000, cache_write_tokens=2_000, output_tokens=500)
    # (1000*3 + 10000*0.30 + 2000*3.75 + 500*15) / 1e6 = 0.021
    assert compute_cost(u, p) == Decimal("0.02100000")


def test_exact_and_dated_model_names_resolve_to_canonical():
    b = book()
    assert b.lookup("openai", "gpt-4o-mini")[0] == "gpt-4o-mini"
    assert b.lookup("openai", "gpt-4o-mini-2024-07-18")[0] == "gpt-4o-mini"      # not "gpt-4o"
    assert b.lookup("openai", "gpt-4o-2024-08-06")[0] == "gpt-4o"
    assert b.lookup("anthropic", "claude-sonnet-4-20250514")[0] == "claude-sonnet-4"
    assert b.lookup("anthropic", "claude-sonnet-4-latest")[0] == "claude-sonnet-4"


def test_lookalike_models_are_unpriced_rather_than_misattributed():
    b = book()
    assert b.lookup("anthropic", "claude-sonnet-4-5") is None      # a different, newer model family member
    assert b.lookup("openai", "gpt-4o-minimal") is None
    assert b.lookup("openai", "ft:gpt-4o-mini:acme::abc") is None
    assert b.lookup("openai", None) is None
    assert b.lookup("anthropic", "gpt-4o") is None                 # provider-scoped


def test_missing_cache_prices_fall_back_to_input_price():
    _, p = book().lookup("openai", "text-embedding-3-small")
    assert p.cached_input == p.input == Decimal("0.02") and p.cache_write == p.input
