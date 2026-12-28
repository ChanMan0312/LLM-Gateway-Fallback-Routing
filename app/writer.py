"""Off-the-hot-path event pipeline: queue -> batcher -> COPY into Postgres.

Design rules:
  * enqueue() is synchronous and NEVER blocks or raises: the request path must not
    wait for the database.
  * If the queue is full or Postgres keeps failing, events are spilled to a JSONL
    file instead of being dropped, so they can be replayed later.
  * On shutdown the queue is drained before the pool closes.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
from collections import defaultdict
from datetime import date, timezone
from decimal import Decimal
from typing import Optional

from .events import COLUMNS, UsageEvent

log = logging.getLogger("gateway.writer")

_BUDGET_UPSERT = """
INSERT INTO budget_usage (scope, scope_id, period_start, spent_usd) VALUES ($1, $2, $3, $4)
ON CONFLICT (scope, scope_id, period_start)
DO UPDATE SET spent_usd = budget_usage.spent_usd + EXCLUDED.spent_usd, updated_at = now()
"""


def budget_rows(batch: list[UsageEvent]) -> list[tuple]:
    """Sum cost per (scope, id, month). Rows are sorted so that concurrent writers always lock
    them in the same order (no deadlocks). Events without a cost or identity add nothing."""
    agg: dict[tuple, Decimal] = defaultdict(Decimal)
    for e in batch:
        if not e.cost_usd:
            continue
        ts = e.ts.astimezone(timezone.utc)
        period = date(ts.year, ts.month, 1)
        for scope, sid in (("key", e.virtual_key_id), ("project", e.project_id), ("team", e.team_id)):
            if sid is not None:
                agg[(scope, sid, period)] += e.cost_usd
    return [(*k, amount) for k, amount in sorted(agg.items(), key=lambda kv: (kv[0][0], str(kv[0][1]), kv[0][2]))]


class EventWriter:
    def __init__(self, pool, *, queue_size: int, batch_size: int, flush_interval_s: float, spill_path: str) -> None:
        self._pool = pool
        self._q: asyncio.Queue[Optional[UsageEvent]] = asyncio.Queue(maxsize=queue_size)
        self._batch_size = batch_size
        self._flush_interval = flush_interval_s
        self._spill_path = spill_path
        self._task: asyncio.Task | None = None
        self.written = 0
        self.spilled = 0

    # -- producer side (called from request handlers) -----------------------
    def enqueue(self, event: UsageEvent) -> None:
        try:
            self._q.put_nowait(event)
        except asyncio.QueueFull:
            log.error("event queue full, spilling to disk")
            self._spill([event])

    @property
    def queue_size(self) -> int:
        return self._q.qsize()

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="event-writer")

    async def stop(self) -> None:
        if self._task is None:
            return
        await self._q.put(None)          # sentinel: finish what is queued, then exit
        await self._task

    # -- consumer side ---------------------------------------------------------
    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        stopping = False
        while not stopping:
            item = await self._q.get()
            if item is None:
                break
            batch = [item]
            deadline = loop.time() + self._flush_interval
            while len(batch) < self._batch_size:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    async with asyncio.timeout(remaining):
                        nxt = await self._q.get()
                except TimeoutError:
                    break
                if nxt is None:
                    stopping = True
                    break
                batch.append(nxt)
            await self._flush(batch)

        leftovers: list[UsageEvent] = []
        while not self._q.empty():
            item = self._q.get_nowait()
            if item is not None:
                leftovers.append(item)
        for i in range(0, len(leftovers), self._batch_size):
            await self._flush(leftovers[i:i + self._batch_size])

    async def _flush(self, batch: list[UsageEvent]) -> None:
        records = [e.as_record() for e in batch]
        rows = budget_rows(batch)
        for attempt in range(1, 4):
            try:
                async with self._pool.acquire() as conn:
                    # Events and budget counters commit together or not at all, so the running totals
                    # can never drift from the events they summarize.
                    async with conn.transaction():
                        # COPY is the fastest way to bulk-insert, and works on partitioned tables
                        await conn.copy_records_to_table("llm_requests", records=records, columns=COLUMNS)
                        if rows:
                            await conn.executemany(_BUDGET_UPSERT, rows)
                self.written += len(records)
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("batch insert failed (attempt %d/3): %s", attempt, exc)
                await asyncio.sleep(0.5 * 2 ** attempt)
        self._spill(batch)

    def _spill(self, events: list[UsageEvent]) -> None:
        try:
            os.makedirs(os.path.dirname(self._spill_path) or ".", exist_ok=True)
            with open(self._spill_path, "a", encoding="utf-8") as fh:
                for e in events:
                    fh.write(json.dumps(dataclasses.asdict(e), default=str) + "\n")
            self.spilled += len(events)
        except OSError:
            log.exception("could not spill %d events; they are lost", len(events))
