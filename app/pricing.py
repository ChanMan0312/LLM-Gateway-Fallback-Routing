"""Price book and cost calculation.

Costs are computed in Decimal (never float) from the versioned model_prices table.
Providers return dated model ids ("gpt-4o-mini-2024-07-18"), so lookups accept a
canonical name plus a *date-like* suffix only. Prefix matching on anything looser
would silently price "claude-sonnet-4-5" as "claude-sonnet-4": an unpriced row
(cost NULL) is better than a wrong cost, because it is visible and fixable.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Mapping

from .events import Usage

log = logging.getLogger("gateway.pricing")

_MTOK = Decimal(1_000_000)
_QUANT = Decimal("0.00000001")
_DATE_SUFFIX = re.compile(r"^(-\d{4}-\d{2}-\d{2}|-\d{8}|-\d{3}|-latest)$")   # gpt-4o-2024-08-06, claude-...-20241022, gemini-2.0-flash-001


@dataclass(frozen=True)
class Price:
    id: int
    input: Decimal
    output: Decimal
    cached_input: Decimal
    cache_write: Decimal


def compute_cost(usage: Usage, price: Price) -> Decimal:
    total = (
        Decimal(usage.input_tokens) * price.input
        + Decimal(usage.cached_tokens) * price.cached_input
        + Decimal(usage.cache_write_tokens) * price.cache_write
        + Decimal(usage.output_tokens) * price.output     # reasoning tokens are already inside output
    ) / _MTOK
    return total.quantize(_QUANT)


class PriceBook:
    def __init__(self) -> None:
        self._by_provider: dict[str, dict[str, Price]] = {}
        self._memo: dict[tuple[str, str], tuple[str, Price] | None] = {}

    def load(self, rows: Iterable[Mapping]) -> None:
        book: dict[str, dict[str, Price]] = {}
        for r in rows:
            inp = Decimal(r["input_per_mtok"])
            book.setdefault(r["provider"], {})[r["model"]] = Price(
                id=r["id"],
                input=inp,
                output=Decimal(r["output_per_mtok"]),
                cached_input=Decimal(r["cached_input_per_mtok"]) if r["cached_input_per_mtok"] is not None else inp,
                cache_write=Decimal(r["cache_write_per_mtok"]) if r["cache_write_per_mtok"] is not None else inp,
            )
        self._by_provider, self._memo = book, {}

    async def refresh(self, pool) -> None:
        rows = await pool.fetch(
            """
            SELECT DISTINCT ON (provider, model)
                   id, provider, model, input_per_mtok, output_per_mtok,
                   cached_input_per_mtok, cache_write_per_mtok
            FROM model_prices
            WHERE effective_from <= now()
            ORDER BY provider, model, effective_from DESC
            """
        )
        self.load(rows)
        log.info("price book loaded: %d prices", len(rows))

    def lookup(self, provider: str, model: str | None) -> tuple[str, Price] | None:
        """Returns (canonical_model_name, price) or None when the model is unpriced."""
        if not model:
            return None
        key = (provider, model)
        if key in self._memo:
            return self._memo[key]
        models = self._by_provider.get(provider, {})
        hit: tuple[str, Price] | None = None
        if model in models:
            hit = (model, models[model])
        else:
            # longest canonical name first, so "gpt-4o-mini-2024-07-18" never matches "gpt-4o"
            for name in sorted(models, key=len, reverse=True):
                if model.startswith(name) and _DATE_SUFFIX.match(model[len(name):]):
                    hit = (name, models[name])
                    break
        self._memo[key] = hit
        return hit