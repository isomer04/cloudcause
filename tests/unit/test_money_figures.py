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
        "On July 15 $126 was added.",
        "The gateway in us-east-1 USD 126.00 above baseline.",
        "since 2026-07-15\n$126 more",
        "$126.00 USD 7 days later",
        "between 126 USD and 547.20 USD",
        "4.5 cents per GB",
        "Volume vol-0b5cad and key 9aed3f grew.",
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
        ("from $126-$9999", "$9999"),
        ("from $126 $9,999", "$9,999"),
        ("USD 126 USD 9999", "USD 9999"),
        ("USD500 wasted", "USD500"),
        ("Cost in USD: 9999", "USD: 9999"),
        ("It cost 9999 US dollars.", "9999 US dollars"),
        ("It cost $1k.", "$1k"),
        ("wasted_500_usd", "500 usd"),
        ("It wasted 40 dollars and $126.", "40 dollars"),
    ],
)
def test_an_unmeasured_amount_is_named(text: str, amount: str) -> None:
    assert unsupported_money(text, MEASURED) == [amount]


def test_with_nothing_measured_every_amount_is_unsupported() -> None:
    assert unsupported_money("It cost $1.", []) == ["$1"]


@pytest.mark.parametrize("text", ["€126", "126 EUR", "126 euros", "£126"])
def test_a_measured_number_in_another_currency_is_unsupported(text: str) -> None:
    assert unsupported_money(text, MEASURED, "USD") == [text]
    assert unsupported_money("$126, 126 USD, 126 dollars", MEASURED, "USD") == []
    assert unsupported_money("126 USD", MEASURED, "EUR") == ["126 USD"]
