"""Periods of different lengths: every shown baseline is the one the change is measured from."""

from __future__ import annotations

from datetime import date, timedelta
from io import BytesIO

import pytest
from cloudcause_anomaly import compare_provider, group_changes
from cloudcause_api.rendering_pdf import render_report_pdf
from cloudcause_contracts import (
    AnalyticsConfig,
    CostRecord,
    DateRange,
    InvestigationReport,
    InvestigationRequest,
    Settings,
    report_to_markdown,
)
from cloudcause_orchestrator import Orchestrator
from cloudcause_orchestrator.orchestrator import _deterministic_summary
from pypdf import PdfReader

CURRENT = DateRange(start=date(2026, 7, 13), end=date(2026, 7, 19))
LONG_BASELINE = DateRange(start=date(2026, 6, 15), end=date(2026, 7, 12))


def _daily(resource: str, period: DateRange, cost: float) -> list[CostRecord]:
    return [
        CostRecord(
            provider="aws",
            billing_account_id="111122223333",
            usage_date=period.start + timedelta(days=offset),
            service_name="Amazon EC2",
            resource_id=resource,
            usage_quantity=1.0,
            billed_cost=cost,
            effective_cost=cost,
        )
        for offset in range(period.days)
    ]


def test_the_largest_increase_survives_the_candidate_limit() -> None:
    """Steady 100/day that doubles is +700, though its raw total went down."""

    records = [*_daily("steady", LONG_BASELINE, 100.0), *_daily("steady", CURRENT, 200.0)]
    for index in range(8):
        records.extend(_daily(f"small-{index}", CURRENT, 10.0))

    comparison = compare_provider(records, "aws", CURRENT, LONG_BASELINE, AnalyticsConfig())
    assert comparison.candidates[0].key == "steady"
    assert comparison.candidates[0].absolute_change == pytest.approx(700.0)
    assert group_changes(records, "resource", CURRENT, LONG_BASELINE, "aws")[0].key == "steady"


@pytest.fixture
async def report(settings: Settings) -> InvestigationReport:
    """Four current days against a seven day baseline, on the demo fixture."""

    return await Orchestrator(settings).run(
        InvestigationRequest(
            providers=["aws"],
            start_date=date(2026, 7, 16),
            end_date=date(2026, 7, 19),
            comparison_start_date=date(2026, 7, 6),
            comparison_end_date=date(2026, 7, 12),
        )
    )


async def test_the_shown_baseline_is_the_one_the_change_is_measured_from(
    report: InvestigationReport,
) -> None:
    shown = report.comparable_baseline_cost()
    assert shown == pytest.approx(report.total_baseline_cost * 4 / 7, abs=0.01)
    assert report.total_current_cost - shown == pytest.approx(report.total_absolute_change, abs=0.01)

    printed = f"{shown:,.2f} USD"
    raw = f"{report.total_baseline_cost:,.2f} USD"
    headline = next(line for line in report_to_markdown(report).splitlines() if "Total change" in line)
    assert printed in headline and raw not in headline
    assert f"{shown:,.2f}" in report.plan.deterministic_summary

    pages = PdfReader(BytesIO(render_report_pdf(report))).pages
    text = " ".join("".join(page.extract_text() for page in pages).split())
    assert printed in text and raw not in text


async def test_usage_evidence_quotes_quantities_that_match_its_percentage(
    report: InvestigationReport,
) -> None:
    candidates = {item.candidate_id: item for item in report.comparison.all_candidates()}
    checked = 0
    for finding in report.findings:
        candidate = candidates[finding.candidate_id]
        usage = [item for item in finding.evidence if item.source_type == "usage"]
        if not usage or candidate.quantity_percent_change is None:
            continue
        expected = candidate.baseline_quantity * 4 / 7
        assert f"moved from {expected:,.2f} to {candidate.current_quantity:,.2f}" in usage[0].statement
        assert usage[0].numeric_value == pytest.approx(candidate.current_quantity - expected, abs=0.001)
        checked += 1
    assert checked


async def test_a_net_decrease_is_not_reported_as_a_share(report: InvestigationReport) -> None:
    """Savings elsewhere can hide an increase; a ratio of the two is not a share."""

    small = report.model_copy(update={"total_absolute_change": 1.0, "total_percent_change": 0.5})
    fell = report.model_copy(update={"total_absolute_change": -40.0, "total_percent_change": -10.0})
    for variant in (small, fell):
        summary = _deterministic_summary(variant, 1.0)
        assert "% of the change" not in summary
        assert "offset by decreases elsewhere" in summary
        assert "n/a" in PdfReader(BytesIO(render_report_pdf(variant))).pages[0].extract_text() + "".join(
            page.extract_text() for page in PdfReader(BytesIO(render_report_pdf(variant))).pages[1:]
        )
