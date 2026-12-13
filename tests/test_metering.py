from decimal import Decimal

from prism.catalog import ModelPrice
from prism.core.metering import cost_nanos, format_usd, nanos_to_usd
from prism.providers.base import Usage

ALPHA_SMALL = ModelPrice("alpha-small", Decimal("0.15"), Decimal("0.60"))
ALPHA_LARGE = ModelPrice("alpha-large", Decimal("3.00"), Decimal("15.00"))


def test_cost_uses_separate_input_and_output_prices():
    # 10 * 0.15/1M + 20 * 0.60/1M = 0.0000015 + 0.000012 = 0.0000135 USD
    assert cost_nanos(ALPHA_SMALL, Usage(10, 20)) == 13_500


def test_large_model_cost():
    # 1000 * 3/1M + 500 * 15/1M = 0.003 + 0.0075
    assert nanos_to_usd(cost_nanos(ALPHA_LARGE, Usage(1000, 500))) == 0.0105


def test_zero_usage_costs_nothing():
    assert cost_nanos(ALPHA_SMALL, Usage(0, 0)) == 0


def test_integer_nanos_sum_exactly():
    # Floats would drift here; integer nano-dollars do not.
    total = sum(cost_nanos(ALPHA_SMALL, Usage(7, 13)) for _ in range(1000))
    assert total == 1000 * cost_nanos(ALPHA_SMALL, Usage(7, 13))


def test_format_usd_is_exact_and_trimmed():
    assert format_usd(0) == "0"
    assert format_usd(13_500) == "0.0000135"
    assert format_usd(1_000_000_000) == "1"
    assert format_usd(10_000) == "0.00001"


def test_budget_demo_key_is_exhausted_by_one_request():
    # The seed budget-demo key has $0.00001; one small request costs more than that.
    one_request = cost_nanos(ALPHA_SMALL, Usage(2, 19))
    assert one_request > 10_000
