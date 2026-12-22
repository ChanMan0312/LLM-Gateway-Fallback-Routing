"""Rate limiting and budget tracking (step 5).

Both are deliberately small, in-process and dependency-free so they are easy to reason about
and test. The trade-off is that state lives in ONE gateway process: with N workers/replicas a
rate limit is effectively N x higher, and budgets lag by the refresh interval. A shared store
(Redis) is the next step if you need exact cross-process enforcement.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Hashable

log = logging.getLogger("gateway.limits")

Scope = tuple[str, uuid.UUID]          # ("key" | "project" | "team", id)
ALERT_THRESHOLDS = (Decimal("0.80"), Decimal("1.00"))


# ------------------------------------------------------------------------------ rate limiting
@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_s: float       # when blocked: seconds until a slot frees up
    reset_after_s: float       # seconds until the oldest counted request leaves the window


class RateLimiter:
    """Sliding-window log: at most `limit` requests in ANY 60-second window.

    More exact than a fixed per-minute counter (which allows 2x bursts at minute boundaries) and
    it yields an accurate Retry-After. Memory is O(limit) per active key.
    """
    WINDOW_S = 60.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._hits: dict[Hashable, deque[float]] = {}

    def hit(self, key: Hashable, limit: int) -> RateDecision:
        now = self._clock()
        dq = self._hits.setdefault(key, deque())
        cutoff = now - self.WINDOW_S
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            wait = dq[0] + self.WINDOW_S - now
            return RateDecision(False, limit, 0, max(wait, 0.0), max(wait, 0.0))
        dq.append(now)
        return RateDecision(True, limit, limit - len(dq), 0.0, dq[0] + self.WINDOW_S - now)

    def sweep(self) -> int:
        """Forget keys with no hits in the last window (called periodically)."""
        cutoff = self._clock() - self.WINDOW_S
        stale = [k for k, dq in self._hits.items() if not dq or dq[-1] <= cutoff]
        for k in stale:
            del self._hits[k]
        return len(stale)


# --------------------------------------------------------------------------------- budgets
@dataclass(frozen=True)
class BudgetLimit:
    scope: Scope
    label: str
    limit: Decimal


class Reservation:
    """Estimated cost of an in-flight request, held until it settles."""
    __slots__ = ("limits", "amount", "created", "settled")

    def __init__(self, limits: list[BudgetLimit], amount: Decimal, created: float) -> None:
        self.limits, self.amount, self.created, self.settled = limits, amount, created, False


Loader = Callable[[list[Scope], date], Awaitable[dict[Scope, Decimal]]]
AlertFn = Callable[[BudgetLimit, Decimal, Decimal], None]


class BudgetTracker:
    """Decides, in memory, whether a request may start.

        effective spend = spent this month (from DB, plus what we added locally) + reserved

    A request is refused when effective spend has REACHED the limit. Concurrent requests are
    counted through reservations (an estimate taken at admission, replaced by the real cost on
    completion), so a burst cannot all slip in just under the limit. The overshoot that remains
    is bounded by the real cost of the requests that were already in flight.
    """

    def __init__(self, loader: Loader, *, alert: AlertFn | None = None, fail_open: bool = True,
                 clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self._loader = loader
        self._alert = alert
        self._fail_open = fail_open
        self._clock = clock
        self._now = now
        self._spent: dict[tuple[Scope, date], Decimal] = {}
        self._reserved: dict[Scope, Decimal] = {}
        self._fired: set[tuple[Scope, date, Decimal]] = set()
        self._open: list[Reservation] = []

    def period(self) -> date:
        n = self._now().astimezone(timezone.utc)
        return date(n.year, n.month, 1)

    # -- admission -------------------------------------------------------------------------
    async def ensure_loaded(self, limits: list[BudgetLimit]) -> None:
        """First touch of a scope in a month reads its running total from the database."""
        period = self.period()
        missing = [lim.scope for lim in limits if (lim.scope, period) not in self._spent]
        if not missing:
            return
        try:
            values = await self._loader(missing, period)
        except Exception:                                   # noqa: BLE001
            if not self._fail_open:
                raise
            log.exception("budget store unreachable; allowing request (BUDGET_FAIL_OPEN=true)")
            return
        for scope in missing:
            self._spent[(scope, period)] = values.get(scope, Decimal(0))

    def effective_spend(self, scope: Scope) -> Decimal | None:
        spent = self._spent.get((scope, self.period()))
        return None if spent is None else spent + self._reserved.get(scope, Decimal(0))

    def check(self, limits: list[BudgetLimit]) -> BudgetLimit | None:
        """Returns the first limit that is already exhausted, or None."""
        for lim in limits:
            eff = self.effective_spend(lim.scope)
            if eff is not None and eff >= lim.limit:
                return lim
        return None

    def reserve(self, limits: list[BudgetLimit], amount: Decimal) -> Reservation:
        res = Reservation(limits, amount, self._clock())
        for lim in limits:
            self._reserved[lim.scope] = self._reserved.get(lim.scope, Decimal(0)) + amount
        self._open.append(res)
        return res

    # -- completion --------------------------------------------------------------------------
    def settle(self, res: Reservation | None, actual: Decimal) -> None:
        """Swap the estimate for the real cost. Idempotent and never raises."""
        if res is None or res.settled:
            return
        res.settled = True
        try:
            self._open.remove(res)
        except ValueError:
            pass
        period = self.period()
        for lim in res.limits:
            self._reserved[lim.scope] = max(self._reserved.get(lim.scope, Decimal(0)) - res.amount, Decimal(0))
            key = (lim.scope, period)
            if key in self._spent:
                self._spent[key] += actual
                self._maybe_alert(lim, period)

    def _maybe_alert(self, lim: BudgetLimit, period: date) -> None:
        spent = self._spent[(lim.scope, period)]
        for thr in ALERT_THRESHOLDS:
            marker = (lim.scope, period, thr)
            if lim.limit > 0 and spent >= lim.limit * thr and marker not in self._fired:
                self._fired.add(marker)
                if self._alert:
                    try:
                        self._alert(lim, thr, spent)
                    except Exception:                       # noqa: BLE001
                        log.exception("budget alert callback failed")

    # -- housekeeping --------------------------------------------------------------------------
    async def refresh(self) -> None:
        """Re-read totals from the DB (picks up spend from other gateway instances).

        Merged with max(): local counts may include events not yet flushed, and the database
        may include other instances' spend, so neither side may ever lower the other. Because of
        that, a downward correction (e.g. rebuild_budget_usage after a price fix) only shows up
        after a restart or at the next month.
        """
        period = self.period()
        for k in [k for k in self._spent if k[1] != period]:      # drop last month
            del self._spent[k]
        scopes = [scope for (scope, p) in self._spent if p == period]
        if not scopes:
            return
        values = await self._loader(scopes, period)
        for scope in scopes:
            key = (scope, period)
            self._spent[key] = max(self._spent[key], values.get(scope, Decimal(0)))

    def sweep(self, max_age_s: float = 1800.0) -> int:
        """Release reservations that never settled (e.g. a response generator that never ran)."""
        now, released = self._clock(), 0
        for res in list(self._open):
            if now - res.created > max_age_s:
                self.settle(res, Decimal(0))
                released += 1
        return released


def pg_loader(pool) -> Loader:
    async def load(scopes: list[Scope], period: date) -> dict[Scope, Decimal]:
        rows = await pool.fetch(
            "SELECT scope, scope_id, spent_usd FROM budget_usage WHERE period_start = $1 AND scope_id = ANY($2::uuid[])",
            period, [sid for _, sid in scopes])
        return {(r["scope"], r["scope_id"]): r["spent_usd"] for r in rows}
    return load


class BudgetAlertSink:
    """Persists each threshold crossing once, then logs it and optionally POSTs a webhook."""

    def __init__(self, pool, http=None, webhook_url: str | None = None) -> None:
        self._pool, self._http, self._url = pool, http, webhook_url
        self._tasks: set[asyncio.Task] = set()

    def __call__(self, lim: BudgetLimit, threshold: Decimal, spent: Decimal) -> None:
        task = asyncio.get_running_loop().create_task(self._emit(lim, threshold, spent))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _emit(self, lim: BudgetLimit, threshold: Decimal, spent: Decimal) -> None:
        scope, sid = lim.scope
        try:
            inserted = await self._pool.fetchval(
                """INSERT INTO budget_alerts (scope, scope_id, period_start, threshold, label, spent_usd, limit_usd)
                   VALUES ($1, $2, date_trunc('month', now() AT TIME ZONE 'UTC')::date, $3, $4, $5, $6)
                   ON CONFLICT DO NOTHING RETURNING 1""",
                scope, sid, threshold, lim.label, spent, lim.limit)
        except Exception:                                       # noqa: BLE001
            log.exception("could not persist budget alert")
            return
        if not inserted:                                        # already alerted (earlier run / other instance)
            return
        log.warning("BUDGET ALERT: %s %r reached %d%% of its $%s monthly budget (spent $%s)",
                    scope, lim.label, int(threshold * 100), lim.limit, spent)
        if self._url and self._http:
            try:
                await self._http.post(self._url, timeout=5, json={
                    "text": f"Budget alert: {scope} '{lim.label}' reached {int(threshold * 100)}% of its "
                            f"${lim.limit} monthly budget (spent ${spent:.4f})",
                    "scope": scope, "label": lim.label, "threshold": float(threshold),
                    "spent_usd": float(spent), "limit_usd": float(lim.limit)})
            except Exception:                                   # noqa: BLE001
                log.warning("alert webhook failed", exc_info=True)
