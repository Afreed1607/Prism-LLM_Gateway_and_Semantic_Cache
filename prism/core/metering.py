"""Cost metering.

Cost is always computed from **provider-reported** token usage and the price
table, never from anything the client declares. Amounts are integer
nano-dollars (1e-9 USD): the stored value, the ``x-prism-cost-usd`` header and
the usage API all derive from the same integer, so they reconcile exactly.

    cost_usd = prompt_tokens * input_per_1m / 1e6 + completion_tokens * output_per_1m / 1e6
    nanos    = round_half_even(cost_usd * 1e9)
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal

from prism.catalog import ModelPrice
from prism.providers.base import Usage

NANOS_PER_USD = 1_000_000_000
_NANOS_PER_TOKEN_AT_1_USD_PER_1M = Decimal(NANOS_PER_USD) / Decimal(1_000_000)  # = 1000


def cost_nanos(price: ModelPrice, usage: Usage) -> int:
    nanos = (
        Decimal(usage.prompt_tokens) * price.input_per_1m
        + Decimal(usage.completion_tokens) * price.output_per_1m
    ) * _NANOS_PER_TOKEN_AT_1_USD_PER_1M
    return int(nanos.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def nanos_to_usd(nanos: int) -> float:
    return nanos / NANOS_PER_USD


def format_usd(nanos: int) -> str:
    """Exact decimal string for headers, e.g. 16500 -> '0.0000165', 0 -> '0'."""
    if nanos == 0:
        return "0"
    text = f"{Decimal(nanos).scaleb(-9):.9f}".rstrip("0")
    return text.rstrip(".")


def estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 characters per token) used only when a provider
    omits usage. Requests metered this way are flagged in the request log."""
    return max(1, round(len(text) / 4))
