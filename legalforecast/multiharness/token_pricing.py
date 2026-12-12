"""Cache-aware settlement in microdollars for protected model requests."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal

from legalforecast.evals.model_registry import LongContextSurcharge, ModelRegistryEntry

# https://platform.claude.com/docs/en/manage-claude/data-residency
ANTHROPIC_US_MULTIPLIER = 1.1
# Older first-party IDs either put the version first (Claude 3 and
# earlier) or name a 4.x snapshot before the 4.6 routing change.
_PRE_GEO_CLAUDE = re.compile(
    r"claude-(?:(?:instant-)?[1-3](?:[.-].*)?|"
    r"(?:haiku|sonnet|opus)-4(?:-[0-5])?(?:-\d{8})?)"
)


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


def us_inference_multiplier(entry: TokenPriceSource) -> float | None:
    """Reserve for workspace defaults unless the model predates US routing."""
    if isinstance(entry, TokenRates):
        return entry.us_inference_multiplier
    if entry.provider.strip().lower() != "anthropic" or _PRE_GEO_CLAUDE.fullmatch(
        entry.model_id
    ):
        return None
    return ANTHROPIC_US_MULTIPLIER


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
    multiplier = us_inference_multiplier(entry)
    if multiplier is not None:
        # LAB rejects evidence outside its fixed model contract. In the
        # forecast gateway, report any observed overage to the authority
        # so it can settle the actual amount or stop a breached budget.
        if isinstance(entry, TokenRates) and (
            input_tokens > entry.context_limit
            or output_tokens > entry.max_output_tokens
        ):
            raise ValueError("usage exceeds the reserved model limits")
        if inference_geo == "us":
            cost *= Decimal(str(multiplier))
        elif inference_geo != "global":
            raise ValueError("missing or unpriced inference geography")
    elif inference_geo not in (None, "global", "not_available"):
        raise ValueError("unexpected inference geography for model")
    return math.ceil(cost)
