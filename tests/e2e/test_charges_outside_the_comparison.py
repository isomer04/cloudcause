"""Money the comparison leaves out, or cannot add up, is stated in the report."""

from __future__ import annotations

from datetime import date

import pytest
from cloudcause_contracts import CostRecord, InvestigationRequest, Settings
from cloudcause_orchestrator import Orchestrator, orchestrator
from cloudcause_providers import get_data_provider


def _record(provider: str, day: int, cost: float, **changes: object) -> CostRecord:
    return CostRecord(
        provider=provider,  # type: ignore[arg-type]
        billing_account_id="account",
        usage_date=date(2026, 7, day),
        service_name="Compute",
        usage_quantity=1.0,
        billed_cost=cost,
        effective_cost=cost,
        **changes,  # type: ignore[arg-type]
    )


def _request(*providers: str) -> InvestigationRequest:
    return InvestigationRequest(
        providers=list(providers),  # type: ignore[arg-type]
        start_date=date(2026, 7, 13),
        end_date=date(2026, 7, 19),
        comparison_start_date=date(2026, 7, 6),
        comparison_end_date=date(2026, 7, 12),
    )


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch):
    """Replace each provider's cost rows, keeping the real adapter around them."""

    def install(records: dict[str, list[CostRecord]]) -> None:
        def provider_for(provider, *args):
            adapter = get_data_provider(provider, *args)
            original = adapter.get_costs

            async def get_costs(periods):
                return (await original(periods)).model_copy(update={"items": records[provider]})

            adapter.get_costs = get_costs
            return adapter

        monkeypatch.setattr(orchestrator, "get_data_provider", provider_for)

    return install


async def test_excluded_tax_and_credits_are_named_with_their_amounts(serve, settings: Settings) -> None:
    serve(
        {
            "aws": [
                _record("aws", 7, 100.0),
                _record("aws", 14, 100.0),
                _record("aws", 14, 42.5, charge_category="tax"),
                _record("aws", 8, -10.0, charge_category="credit"),
            ]
        }
    )
    report = await Orchestrator(settings).run(_request("aws"))
    assert report.total_current_cost == 100.0
    [note] = [warning for warning in report.warnings if "not in the totals" in warning]
    assert "credit, tax" in note
    assert "+42.50 USD in the investigated period and -10.00 in the baseline" in note


async def test_two_currencies_are_never_added_together(serve, settings: Settings) -> None:
    serve(
        {
            "aws": [_record("aws", 14, 100.0)],
            "azure": [_record("azure", 14, 100.0, currency="EUR")],
        }
    )
    with pytest.raises(orchestrator.MixedCurrencyError, match="azure in EUR; aws in USD"):
        await Orchestrator(settings).run(_request("aws", "azure"))


async def test_the_demo_has_nothing_to_disclose(settings: Settings) -> None:
    report = await Orchestrator(settings).run(_request("aws", "azure", "gcp"))
    assert not [warning for warning in report.warnings if "not in the totals" in warning]
