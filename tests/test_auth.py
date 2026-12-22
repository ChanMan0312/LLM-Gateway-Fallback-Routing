import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from app.auth import KeyInfo, KeyStore, extract_key, generate_key, hash_key
from app.limits import BudgetLimit


def info(**kw):
    base = dict(id=uuid.uuid4(), name="k", prefix="gw-abc123", owner=None, team_id=uuid.uuid4(), team="search",
                project_id=uuid.uuid4(), project="autocomplete", key_budget=None, project_budget=None, team_budget=None,
                rate_limit_rpm=None, allowed_models=None, expires_at=None, revoked=False)
    return KeyInfo(**{**base, **kw})


def test_keys_are_random_prefixed_and_hash_is_stable():
    a, b = generate_key(), generate_key()
    assert a.startswith("gw-") and a != b and len(a) > 40
    assert hash_key(a) == hash_key(a) != hash_key(b) and len(hash_key(a)) == 64 and a not in hash_key(a)


def test_extract_key_reads_bearer_or_x_api_key_and_ignores_real_provider_keys():
    assert extract_key({"authorization": "Bearer gw-abc"}, "gw-") == "gw-abc"
    assert extract_key({"authorization": "bearer   gw-abc "}, "gw-") == "gw-abc"
    assert extract_key({"x-api-key": "gw-xyz"}, "gw-") == "gw-xyz"
    assert extract_key({"authorization": "Bearer sk-real-openai-key"}, "gw-") is None
    assert extract_key({"x-api-key": "sk-ant-real"}, "gw-") is None
    assert extract_key({}, "gw-") is None


def test_revoked_and_expired_keys_are_unusable():
    now = datetime.now(timezone.utc)
    assert info().unusable_reason() is None
    assert info(revoked=True).unusable_reason() == "revoked"
    assert info(expires_at=now - timedelta(seconds=1)).unusable_reason() == "expired"
    assert info(expires_at=now + timedelta(days=1)).unusable_reason() is None


def test_model_allow_list_supports_exact_names_and_globs():
    assert info().model_allowed("anything")                                    # no list = everything
    k = info(allowed_models=("gpt-4o-mini", "claude-*"))
    assert k.model_allowed("gpt-4o-mini") and k.model_allowed("claude-3-5-haiku-20241022")
    assert k.model_allowed("gpt-4o-mini-2024-07-18", "gpt-4o-mini")            # canonical name also checked
    assert not k.model_allowed("gpt-4o") and not k.model_allowed(None)


def test_budget_limits_collect_every_level_that_has_one():
    k = info(key_budget=D("5"), team_budget=D("100"))
    assert [(l.scope[0], l.limit) for l in k.budget_limits()] == [("key", D("5")), ("team", D("100"))]
    assert info().budget_limits() == []


class Row(dict):
    pass


class FakePool:
    def __init__(self, row): self.row, self.calls, self.fail = row, 0, False
    async def fetchrow(self, sql, h):
        self.calls += 1
        if self.fail: raise ConnectionError("db down")
        return self.row


ROW = Row(id=uuid.uuid4(), name="n", key_prefix="gw-abc", owner_label=None, key_budget=D("5"), rate_limit_rpm=10,
          allowed_models=["gpt-4o"], expires_at=None, revoked=False, team_id=uuid.uuid4(), team="search",
          team_budget=None, project_id=None, project=None, project_budget=None)


async def test_keystore_caches_hits_and_misses_and_invalidates():
    clock = [0.0]; pool = FakePool(ROW); ks = KeyStore(pool, ttl_s=30, negative_ttl_s=10, clock=lambda: clock[0])
    got = await ks.lookup("gw-k1")
    assert got.team == "search" and got.project == "unassigned" and got.allowed_models == ("gpt-4o",) and got.rate_limit_rpm == 10
    await ks.lookup("gw-k1"); assert pool.calls == 1                       # cache hit
    clock[0] = 31; await ks.lookup("gw-k1"); assert pool.calls == 2        # ttl expired
    ks.invalidate(); await ks.lookup("gw-k1"); assert pool.calls == 3
    pool.row = None; ks.invalidate()
    assert await ks.lookup("gw-nope") is None and await ks.lookup("gw-nope") is None and pool.calls == 4   # negative cache


async def test_keystore_serves_stale_entry_when_database_is_down_but_fails_for_unknown_keys():
    clock = [0.0]; pool = FakePool(ROW); ks = KeyStore(pool, ttl_s=30, clock=lambda: clock[0])
    await ks.lookup("gw-k1"); clock[0] = 100; pool.fail = True
    assert (await ks.lookup("gw-k1")).team == "search"                     # stale-if-error
    with pytest.raises(ConnectionError):
        await ks.lookup("gw-never-seen")
