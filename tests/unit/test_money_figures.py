"""Money inside prose has to trace back to a measured figure."""

from __future__ import annotations

import pytest
from cloudcause_contracts import unsupported_money

MEASURED = [126.0, 547.2, 0.045]


@pytest.mark.parametrize(
    "text",
    [
        "Spend rose by $126 in seven days.",
        "Spend rose by 126.00 USD in seven days.",
        "USD 126.00 of extra processing",
        "about $547.20 a month, or roughly $547",
        "The rate held at $0.045 per GB.",
        "126.00 USD 7 days after the route change",
        "It fell by -$126.00.",
        "No amount at all, on 2026-07-15 at 14:00, up 1,272.7% across 3 instances in us-east-1.",
    ],
)
def test_measured_or_moneyless_text_is_supported(text: str) -> None:
    assert unsupported_money(text, MEASURED) == []


@pytest.mark.parametrize(
    ("text", "amount"),
    [
        ("It cost $127.", "$127"),
        ("It cost 9,999.00 USD.", "9,999.00 USD"),
        ("It saves $1.2k a month.", "$1.2k"),
        ("It saves 2 million dollars.", "2 million dollars"),
        ("It cost EUR 126.40.", "EUR 126.40"),
        ("It cost \uff04\uff19\uff19\uff19.", "$999"),
        ("It saves hundreds of dollars.", "hundreds of dollars"),
        ("wasted_500_usd", "500 usd"),
        ("It wasted 40 dollars and $126.", "40 dollars"),
    ],
)
def test_an_unmeasured_amount_is_named(text: str, amount: str) -> None:
    assert unsupported_money(text, MEASURED) == [amount]


def test_with_nothing_measured_every_amount_is_unsupported() -> None:
    assert unsupported_money("It cost $1.", []) == ["$1"]
