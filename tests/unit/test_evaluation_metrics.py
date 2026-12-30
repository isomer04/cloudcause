"""The published evaluation rates have to go down when a cause is missed."""

from __future__ import annotations

from harness import EvaluationSummary, ScenarioResult


def _result(rank: int | None, *, expects: bool = True, error: float | None = 0.0) -> ScenarioResult:
    return ScenarioResult(
        scenario_id="s",
        provider="aws",
        passed=rank is not None or not expects,
        expects_finding=expects,
        root_cause_rank=rank,
        cost_error=error if rank is not None else None,
    )


def test_a_missed_cause_lowers_both_rates() -> None:
    summary = EvaluationSummary(results=[_result(1), _result(None)])
    assert summary.top_k_rate == 0.5
    assert summary.attribution_accuracy == 0.5


def test_a_scenario_with_no_planted_cause_is_not_counted() -> None:
    summary = EvaluationSummary(results=[_result(1), _result(None, expects=False)])
    assert summary.top_k_rate == 1.0
    assert summary.attribution_accuracy == 1.0
