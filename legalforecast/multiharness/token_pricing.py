"""Cache-aware settlement in microdollars for protected model requests."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

from legalforecast.evals.model_registry import LongContextSurcharge, ModelRegistryEntry


@dataclass(frozen=True, slots=True)
class TokenRates:
    """Standard dollars per million tokens for a model outside a forecast registry."""

    provider: str
    model_id: str
    context_limit: int
    max_output_tokens: int
    pricing_source: str
    pricing_as_of: str
    us_inference_multiplier: float
    input_token_price: float
    output_token_price: float
    cache_read_token_price: float
    cache_write_token_price: float
    long_context_surcharge: LongContextSurcharge | None = None


type TokenPriceSource = ModelRegistryEntry | TokenRates


def registry_cost_microusd(
    entry: TokenPriceSource,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    inference_geo: str | None = None,
) -> int:
    """Round once, in microdollars. Total input already includes both cache counts."""
    uncached = input_tokens - cache_read_tokens - cache_write_tokens
    if min(uncached, cache_read_tokens, cache_write_tokens, output_tokens) < 0:
        raise ValueError("invalid usage for token pricing")
    input_cost = uncached * Decimal(str(entry.input_token_price))
    for count, price in (
        (cache_read_tokens, entry.cache_read_token_price),
        (cache_write_tokens, entry.cache_write_token_price),
    ):
        if count:
            if price is None:
                raise ValueError("cache usage requires a frozen price")
            input_cost += count * Decimal(str(price))
    output_cost = output_tokens * Decimal(str(entry.output_token_price))
    surcharge = entry.long_context_surcharge
    if surcharge is not None and input_tokens > surcharge.threshold_input_tokens:
        input_cost *= Decimal(str(surcharge.input_price_multiplier))
        output_cost *= Decimal(str(surcharge.output_price_multiplier))
    # One dollar per million tokens is one microdollar per token. Passing
    # through float dollars can turn an exact 123 into 123.00000000000001.
    cost = input_cost + output_cost
    if isinstance(entry, TokenRates):
        if (
            input_tokens > entry.context_limit
            or output_tokens > entry.max_output_tokens
        ):
            raise ValueError("usage exceeds the reserved model limits")
        if inference_geo == "us":
            cost *= Decimal(str(entry.us_inference_multiplier))
        elif inference_geo != "global":
            raise ValueError("missing or unpriced inference geography")
    return math.ceil(cost)
