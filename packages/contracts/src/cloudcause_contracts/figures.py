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

#: Currencies written with a plain dollar sign, or called dollars.
_DOLLARS = frozenset({"USD", "CAD", "AUD", "NZD", "SGD", "HKD", "MXN", "BRL"})
_SYMBOLS: dict[str, frozenset[str]] = {
    "$": _DOLLARS,
    "€": frozenset({"EUR"}),
    "£": frozenset({"GBP"}),
    "¥": frozenset({"JPY", "CNY"}),
    "₹": frozenset({"INR"}),
    "₩": frozenset({"KRW"}),
    "₽": frozenset({"RUB"}),
    "₺": frozenset({"TRY"}),
    "₫": frozenset({"VND"}),
    "฿": frozenset({"THB"}),
    "₪": frozenset({"ILS"}),
}
_CODES = (
    "usd|eur|gbp|jpy|inr|cad|aud|nzd|chf|cny|brl|mxn|sek|nok|dkk|pln|czk|krw|sgd|hkd|zar|aed"
)
_WORDS = (
    r"(?:(?:us|u\.s\.|american|canadian|australian)\s+)?"
    r"(?:dollars?|bucks?|euros?|pounds?(?:\s+sterling)?|yen|rupees?|cents?)"
)
#: Currency codes that are also hexadecimal, so "0b5cad" in a resource id is not money.
_HEX_CODES = ("cad", "aed")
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
#: How far a scaled amount may be from the measurement. "$1k" is not a fair way to
#: write 547, although 547 does round to one thousand.
_SCALED_TOLERANCE = Decimal("0.1")

_CURRENCY = re.compile(
    rf"(?P<symbol>[{''.join(_SYMBOLS)}¢])"
    rf"|(?<![A-Za-z])(?P<code>{_CODES})(?![A-Za-z])"
    rf"|(?<![A-Za-z])(?P<word>{_WORDS})\b",
    re.IGNORECASE,
)
#: No separator crosses a line break: the callers join separate fields with one.
_GAP = r"[^\S\n]"
_LEFT = re.compile(
    rf"(?P<number>{_NUMBER}){_GAP}?(?:(?P<scale>{_SCALE})\b)?(?:{_GAP}|-)?\(?$", re.IGNORECASE
)
_RIGHT = re.compile(
    rf"{_GAP}*(?:[:=~≈]{_GAP}*)?(?:[-+]{_GAP}*)?(?P<number>{_NUMBER})(?:{_GAP}?(?P<scale>{_SCALE})\b)?",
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


def unsupported_money(
    text: str, measured: Iterable[float], currency: str | None = None
) -> list[str]:
    """The money amounts in ``text`` that no measured figure rounds to.

    A figure is supported when some measured value, rounded to the precision the
    text used, equals it: ``$126`` and ``126.00 USD`` both match 126.0, ``$130``
    does not. Signs are ignored because prose says "fell by $5". With ``currency``
    given, an amount written in another currency is unsupported whatever its value.

    Each currency sign, code, or word is tied to the number beside it. A sign that
    touches the number after it ("on July 15 $126") belongs to that number. With a
    number on both sides and no other hint ("126.00 USD 7 days later", "us-east-1
    USD 126.00"), one of the two has to be measured.
    """

    normalized = unicodedata.normalize("NFKC", text).replace("_", " ")
    amounts = [Decimal(str(abs(value))) for value in measured]
    found: dict[int, str] = {}
    checked: list[tuple[int, int]] = []
    #: Start of each number already tied to a currency, and whether by a sign.
    claimed: dict[int, bool] = {}

    for marker in _CURRENCY.finditer(normalized):
        label = marker.group(0).lower()
        left = _LEFT.search(normalized[: marker.start()])
        right = _RIGHT.match(normalized, marker.end()) if not marker.group("word") else None
        touches_right = right is not None and right.start("number") == marker.end()
        touches_left = left is not None and left.end("number") == marker.start()
        if marker.group(0) in _HEX_CODES and (touches_left or touches_right):
            continue
        if touches_right:
            left = None
        elif left is not None and left.start("number") in claimed:
            if claimed[left.start("number")] and not marker.group("symbol"):
                continue  # "$126 USD": the code repeats what the sign already said.
            left = None

        sides = [side for side in (left, right) if side is not None]
        if not sides:
            continue
        unit = Decimal("0.01") if label == "¢" or label.startswith("cent") else Decimal(1)
        chosen = next(
            (
                side
                for side in sides
                if _is_measured(side.group("number"), side.group("scale"), unit, amounts)
            ),
            None,
        )
        start = min(marker.start(), *(side.start("number") for side in sides))
        end = max(marker.end(), *(side.end() for side in sides))
        checked.append((start, end))
        claimed[(chosen or sides[0]).start("number")] = marker.group("symbol") is not None
        if chosen is None or not _names_currency(label, currency):
            found[start] = normalized[start:end].strip()

    for match in _SPELLED.finditer(normalized):
        # "2 million dollars" was already checked as a number with a scale.
        if not any(start < match.start() < end for start, end in checked):
            found.setdefault(match.start(), match.group(0).strip())
    return [found[position] for position in sorted(found)]


def _names_currency(label: str, currency: str | None) -> bool:
    """Whether a sign, code, or word can stand for ``currency``."""

    if currency is None:
        return True
    expected = currency.upper()
    if label in _SYMBOLS:
        return expected in _SYMBOLS[label]
    if re.fullmatch(_CODES, label):
        return label.upper() == expected
    if "dollar" in label or "buck" in label:
        return expected in _DOLLARS
    for word, code in (("euro", "EUR"), ("yen", "JPY"), ("rupee", "INR")):
        if word in label:
            return expected == code
    return True  # Pounds and cents are used by several currencies.


def _is_measured(number: str, scale: str | None, unit: Decimal, amounts: list[Decimal]) -> bool:
    value = Decimal(number.replace(",", ""))
    multiplier = Decimal(_SCALES.get((scale or "").lower(), 1)) * unit
    # Half of the last digit written, so rounding in either direction is accepted.
    slack = Decimal(1).scaleb(value.as_tuple().exponent) * multiplier / 2
    if scale:
        slack = min(slack, value * multiplier * _SCALED_TOLERANCE)
    return any(abs(value * multiplier - amount) <= slack for amount in amounts)
