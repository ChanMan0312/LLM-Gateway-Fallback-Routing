"""Background housekeeping: rollups, partition creation, price-book refresh."""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger("gateway.maintenance")


async def maintenance_loop(pool, pricebook, settings) -> None:
    last_partitions = 0.0
    last_prices = time.monotonic()
    while True:
        await asyncio.sleep(settings.rollup_interval_s)
        now = time.monotonic()
        try:
            await pool.execute("SELECT refresh_usage_hourly(make_interval(hours => 3))")
            if now - last_partitions >= 3600:
                await pool.execute("SELECT ensure_llm_requests_partitions($1)", settings.partition_months_ahead)
                last_partitions = now
            if now - last_prices >= settings.price_refresh_interval_s:
                await pricebook.refresh(pool)
                last_prices = now
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("maintenance cycle failed; will retry")
