import uuid
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from app.limits import BudgetLimit, BudgetTracker, RateLimiter

# ----------------------------------------------------------------------------- rate limiter


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def test_rate_limiter_allows_up_to_limit_then_blocks_with_accurate_retry_after():
    clock = Clock(); rl = RateLimiter(clock)
    results = []
    for _ in range(3):
        results.append(rl.hit("k", 3)); clock.t += 1
    assert [r.allowed for r in results] == [True, True, True]
    assert [r.remaining for r in results] == [2, 1, 0]
    blocked = rl.hit("k", 3)                      # first hit was at t=1000, now t=1003
    assert not blocked.allowed and blocked.remaining == 0
    assert blocked.retry_after_s == pytest.approx(57.0)


def test_rate_limiter_window_slides_instead_of_resetting_on_the_minute():
    clock = Clock(); rl = RateLimiter(clock)
    assert rl.hit("k", 2).allowed                 # t=1000
    clock.t += 30; assert rl.hit("k", 2).allowed  # t=1030
    clock.t += 29; assert not rl.hit("k", 2).allowed   # t=1059: both still inside the window
    clock.t += 2;  assert rl.hit("k", 2).allowed       # t=1061: the t=1000 hit has expired, one slot frees
    assert not rl.hit("k", 2).allowed             # ...but only one (a fixed-window counter would have allowed 2)


def test_rate_limiter_keys_are_independent_and_sweep_frees_idle_keys():
    clock = Clock(); rl = RateLimiter(clock)
    assert rl.hit("a", 1).allowed and not rl.hit("a", 1).allowed and rl.hit("b", 1).allowed
    clock.t += 61
    assert rl.sweep() == 2 and rl.hit("a", 1).allowed


# ------------------------------------------------------------------------------- budgets
TEAM = ("team", uuid.uuid4())
KEY = ("key", uuid.uuid4())


class DB:
    """Stands in for the budget_usage table."""
    def __init__(self, totals=None): self.totals, self.calls, self.fail = dict(totals or {}), 0, False
    async def __call__(self, scopes, period):
        self.calls += 1
        if self.fail: raise ConnectionError("db down")
        return {s: self.totals[s] for s in scopes if s in self.totals}


def tracker(db, alerts=None, **kw):
    now = kw.pop("now", lambda: datetime(2026, 12, 15, tzinfo=timezone.utc))
    return BudgetTracker(db, alert=(lambda l, t, s: alerts.append((l.label, int(t * 100)))) if alerts is not None else None, now=now, **kw)


L_TEAM = BudgetLimit(TEAM, "team search", D("100"))
L_KEY = BudgetLimit(KEY, "key a", D("10"))


async def test_loads_each_scope_once_and_enforces_the_limit():
    db = DB({TEAM: D("99.5")}); t = tracker(db)
    await t.ensure_loaded([L_TEAM]); await t.ensure_loaded([L_TEAM])
    assert db.calls == 1                                   # cached after the first touch
    assert t.check([L_TEAM]) is None                       # 99.5 < 100
    res = t.reserve([L_TEAM], D("0.5")); t.settle(res, D("0.5"))
    assert t.check([L_TEAM]) is L_TEAM                     # spent has reached the limit


async def test_the_strictest_applicable_limit_wins():
    t = tracker(DB({KEY: D("10")})); await t.ensure_loaded([L_TEAM, L_KEY])
    assert t.check([L_TEAM, L_KEY]) is L_KEY               # key exhausted even though the team has headroom


async def test_reservations_count_against_concurrent_requests_then_settle_to_actual_cost():
    t = tracker(DB({KEY: D("9")})); await t.ensure_loaded([L_KEY])
    r1 = t.reserve([L_KEY], D("0.6"))
    assert t.check([L_KEY]) is None                        # 9.6 < 10
    r2 = t.reserve([L_KEY], D("0.6"))
    assert t.check([L_KEY]) is L_KEY                       # 10.2 >= 10: a third request would be refused
    t.settle(r1, D("0.01")); t.settle(r2, D("0.02"))       # real costs were far below the estimates
    assert t.check([L_KEY]) is None and t.effective_spend(KEY) == D("9.03")


async def test_settle_is_idempotent():
    t = tracker(DB({KEY: D("1")})); await t.ensure_loaded([L_KEY])
    r = t.reserve([L_KEY], D("1")); t.settle(r, D("2")); t.settle(r, D("2")); t.settle(None, D("5"))
    assert t.effective_spend(KEY) == D("3")


async def test_alerts_fire_once_per_threshold():
    alerts = []; t = tracker(DB({KEY: D("7")}), alerts); await t.ensure_loaded([L_KEY])
    for cost in ("0.5", "0.6", "0.1", "2", "5"):            # 7.5, 8.1 (crosses 80%), 8.2, 10.2 (100%), 15.2
        t.settle(t.reserve([L_KEY], D("0")), D(cost))
    assert alerts == [("key a", 80), ("key a", 100)]


async def test_refresh_merges_with_max_so_neither_side_lowers_the_other():
    db = DB({KEY: D("5")}); t = tracker(db); await t.ensure_loaded([L_KEY])
    t.settle(t.reserve([L_KEY], D("0")), D("2"))            # local 7 (2 not flushed to the DB yet)
    await t.refresh(); assert t.effective_spend(KEY) == D("7")      # DB still says 5: local count kept
    db.totals[KEY] = D("12")                                 # another instance spent more
    await t.refresh(); assert t.effective_spend(KEY) == D("12")


async def test_new_month_starts_from_the_new_periods_total():
    now = [datetime(2026, 12, 31, 23, tzinfo=timezone.utc)]
    db = DB({KEY: D("9.9")}); t = tracker(db, now=lambda: now[0]); await t.ensure_loaded([L_KEY])
    assert t.effective_spend(KEY) == D("9.9")
    now[0] = datetime(2027, 1, 1, 0, 1, tzinfo=timezone.utc); db.totals.clear()
    await t.ensure_loaded([L_KEY])
    assert t.effective_spend(KEY) == D("0") and t.check([L_KEY]) is None


async def test_budget_store_outage_fails_open_by_default_and_closed_on_request():
    db = DB(); db.fail = True
    t = tracker(db); await t.ensure_loaded([L_KEY]); assert t.check([L_KEY]) is None      # request allowed
    with pytest.raises(ConnectionError):
        await tracker(db, fail_open=False).ensure_loaded([L_KEY])


async def test_sweep_releases_reservations_that_never_settled():
    clock = [0.0]; t = tracker(DB({KEY: D("0")}), clock=lambda: clock[0]); await t.ensure_loaded([L_KEY])
    t.reserve([L_KEY], D("4"))
    assert t.effective_spend(KEY) == D("4")
    clock[0] = 2000; assert t.sweep() == 1 and t.effective_spend(KEY) == D("0")
