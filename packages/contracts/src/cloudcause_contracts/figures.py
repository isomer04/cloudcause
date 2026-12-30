"""Money figures inside prose, checked against the deterministic layer.

A finding's cost fields are filled in by code, but its root cause and
recommendation are sentences a hosted model may write. ADR 0002 says no published
dollar figure comes from a model, so a sentence may only repeat money the
deterministic layer already measured. These are pure functions, shared by the tool
that accepts a finding and by the gate that publishes it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from decimal import Decimal

from .analytics import AnomalyCandidate
from .investigation import Evidence

DAYS_PER_MONTH = 30.4

_SYMBOLS = r"$€£¥₹₩₽₺₫฿₪"
_CODES = (
    "usd|eur|gbp|jpy|inr|cad|aud|nzd|chf|cny|brl|mxn|sek|nok|dkk|pln|czk|krw|sgd|hkd|zar|aed"
)
_WORDS = r"dollars?|bucks?|euros?|pounds?(?:\s+sterling)?|yen|rupees?|cents?"
_NUMBER = r"\d+(?:,\d{3})*(?:\.\d+)?|\.\d+"
_SCALE = r"k|m|mm|mn|b|bn|thousand|million|billion"
_SCALES = {
    "k": 1_000,
    "thousand": 1_000,
    "m": 1_000_000,
    "mm": 1_000_000,
    "mn": 1_000_000,
    "million": 1_000_000,
    "b": 1_000_000_000,
    "bn": 1_000_000_000,
    "billion": 1_000_000_000,
}

_BEFORE = re.compile(
    rf"(?:[{_SYMBOLS}]|\b(?:{_CODES})\b)\s*[-+]?\s*(?P<number>{_NUMBER})(?:\s?(?P<scale>{_SCALE})\b)?",
    re.IGNORECASE,
)
_AFTER = re.compile(
    rf"(?P<number>{_NUMBER})\s?(?:(?P<scale>{_SCALE})\b)?[\s-]?(?:[{_SYMBOLS}]|(?:{_CODES}|{_WORDS})\b)",
    re.IGNORECASE,
)
#: An amount spelled out in words carries no digits to check, so it cannot be traced.
_SPELLED = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|twenty|thirty|forty|fifty|sixty|"
    r"seventy|eighty|ninety|hundreds?|thousands?|millions?|billions?)\s+(?:of\s+)?"
    rf"(?:us\s+)?(?:{_CODES}|{_WORDS})\b",
    re.IGNORECASE,
)


def monthly_impact(absolute_change: float, period_days: int) -> float:
    """One period's measured change, projected over an average month."""

    return round(absolute_change / max(period_days, 1) * DAYS_PER_MONTH, 2)


def measured_figures(
    candidate: AnomalyCandidate, evidence: Iterable[Evidence], period_days: int
) -> list[float]:
    """Every amount of money the deterministic layer holds for one candidate.

    Structured fields only. Numbers inside an evidence *statement* do not count:
    an audit summary or a recommendation is text somebody else wrote, so accepting
    its figures would let billing data put money into the report.
    """

    figures = [
        candidate.baseline_cost,
        candidate.current_cost,
        candidate.expected_baseline_cost,
        candidate.absolute_change,
        candidate.baseline_daily_average,
        candidate.current_daily_average,
        candidate.absolute_change / max(period_days, 1),
        monthly_impact(candidate.absolute_change, period_days),
    ]
    figures.extend(
        value
        for value in (candidate.unit_cost_baseline, candidate.unit_cost_current)
        if value is not None
    )
    figures.extend(
        item.numeric_value
        for item in evidence
        if item.numeric_value is not None and item.numeric_unit == candidate.currency
    )
    return figures


def unsupported_money(text: str, measured: Iterable[float]) -> list[str]:
    """The money amounts in ``text`` that no measured figure rounds to.

    A figure is supported when some measured value, rounded to the precision the
    text used, equals it: ``$126`` and ``126.00 USD`` both match 126.0, ``$130``
    does not. Signs are ignored because prose says "fell by $5".
    """

    normalized = unicodedata.normalize("NFKC", text).replace("_", " ")
    amounts = [Decimal(str(abs(value))) for value in measured]
    after = list(_AFTER.finditer(normalized))
    # "126.00 USD 7 days later": the code belongs to the 126.00, not to the 7.
    before = [
        match
        for match in _BEFORE.finditer(normalized)
        if not any(other.start() < match.start() < other.end() for other in after)
    ]
    found: dict[int, str] = {}
    for match in [*before, *after]:
        if not _is_measured(match.group("number"), match.group("scale"), amounts):
            found.setdefault(match.start("number"), match.group(0).strip())
    for match in _SPELLED.finditer(normalized):
        # "2 million dollars" was already checked as a number with a scale.
        if not any(other.start() < match.start() < other.end() for other in after):
            found.setdefault(match.start(), match.group(0).strip())
    return [found[position] for position in sorted(found)]


def _is_measured(number: str, scale: str | None, amounts: list[Decimal]) -> bool:
    value = Decimal(number.replace(",", ""))
    multiplier = Decimal(_SCALES.get((scale or "").lower(), 1))
    # Half of the last digit written, so rounding in either direction is accepted.
    slack = Decimal(1).scaleb(value.as_tuple().exponent) * multiplier / 2
    return any(abs(value * multiplier - amount) <= slack for amount in amounts)
