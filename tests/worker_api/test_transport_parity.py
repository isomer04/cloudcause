"""The HTTP topology gives the same answers as the in-process one, not poorer ones."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import httpx
import pytest
from cloudcause_anomaly import compare_periods
from cloudcause_api.orchestration import HttpOrchestrator, OrchestratorServiceError
from cloudcause_aws import AwsInvestigator
from cloudcause_azure import AzureInvestigator
from cloudcause_contracts import (
    CostRecord,
    InvestigationRequest,
    ProviderTask,
    Settings,
    WorkerRequest,
)
from cloudcause_orchestrator import Orchestrator, build_worker_clients
from cloudcause_orchestrator.app import app as orchestrator_app
from cloudcause_orchestrator.planner import build_plan
from cloudcause_worker_core import create_worker_app
from fastapi.testclient import TestClient


def _request(**changes: object) -> InvestigationRequest:
    payload: dict[str, object] = {
        "providers": ["aws"],
        "start_date": date(2026, 7, 13),
        "end_date": date(2026, 7, 19),
        "comparison_start_date": date(2026, 7, 6),
        "comparison_end_date": date(2026, 7, 12),
        **changes,
    }
    return InvestigationRequest(**payload)  # type: ignore[arg-type]


@pytest.fixture
def link(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> HttpOrchestrator:
    """The gateway's HTTP link, wired straight into the orchestrator service."""

    monkeypatch.setattr(orchestrator_app.state, "orchestrator", Orchestrator(settings))
    real_client = httpx.AsyncClient

    def client(**kwargs: object) -> httpx.AsyncClient:
        return real_client(transport=httpx.ASGITransport(app=orchestrator_app), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("cloudcause_api.orchestration.httpx.AsyncClient", client)
    return HttpOrchestrator(settings.with_overrides(orchestrator_mode="http"))


async def test_the_report_carries_the_gateways_investigation_id(link: HttpOrchestrator) -> None:
    """The page builds its export links from the id in the report."""

    report = await link.run(_request(), "inv-gateway-0001", lambda *args, **kwargs: None)
    assert report.investigation_id == "inv-gateway-0001"
    assert report.plan is not None and report.plan.investigation_id == "inv-gateway-0001"


@pytest.mark.parametrize("scenario_id", ["default", "aws-cost-only-unexplained"])
async def test_every_hop_over_http_gives_the_same_report(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, scenario_id: str
) -> None:
    """Gateway to orchestrator to workers, all over HTTP, against one process."""

    request = _request(providers=["aws", "azure", "gcp"] if scenario_id == "default" else ["aws"], scenario_id=scenario_id)
    local = await Orchestrator(settings).run(request, investigation_id="inv-parity-0001")

    http = settings.with_overrides(worker_mode="http", orchestrator_mode="http")
    monkeypatch.setattr(orchestrator_app.state, "orchestrator", Orchestrator(http))
    apps = {
        http.orchestrator_url: orchestrator_app,
        http.aws_worker_url: create_worker_app(AwsInvestigator(http), "aws"),
        http.azure_worker_url: create_worker_app(AzureInvestigator(http), "azure"),
    }
    real_client = httpx.AsyncClient

    def client(**kwargs: object) -> httpx.AsyncClient:
        mounts = {url.rstrip("/"): httpx.ASGITransport(app=app) for url, app in apps.items()}
        return real_client(mounts=mounts, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", client)
    remote = await HttpOrchestrator(http).run(request, "inv-parity-0001", lambda *a, **k: None)

    assert local.findings, "an empty report would prove nothing"
    assert _stable(remote.model_dump(mode="json")) == _stable(local.model_dump(mode="json"))


def _stable(value: object) -> object:
    """A report without the clock readings, which differ between any two runs."""

    clocks = {"generated_at", "created_at", "retrieved_at", "duration_seconds"}
    if isinstance(value, dict):
        return {key: _stable(item) for key, item in value.items() if key not in clocks}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


async def test_a_failed_run_says_why(link: HttpOrchestrator) -> None:
    with pytest.raises(OrchestratorServiceError, match="no cost data for any selected provider"):
        await link.run(
            _request(scenario_id="does-not-exist"), "inv-gateway-0002", lambda *args, **kwargs: None
        )


async def test_a_slow_live_agent_falls_back_over_http_too(settings: Settings) -> None:
    """The worker deadline used to end before the agent's, so the fallback never ran."""

    slow = settings.with_overrides(
        worker_timeout_seconds=0.05, max_agent_seconds=0.2, ai_retry_attempts=1
    )
    investigator = AwsInvestigator(slow)

    async def hang(_ctx: object) -> list:
        await asyncio.sleep(30)
        return []

    investigator.run_live = hang  # type: ignore[method-assign]
    request = _request(agent_mode="live")
    context = await investigator.build_context(
        WorkerRequest(
            investigation_id="inv-slow-0001",
            provider="aws",
            request=request,
            task=ProviderTask(provider="aws", question="Explain the increase"),
        )
    )
    comparison = compare_periods(
        context.bundle.costs.items, ["aws"], request.current_period, request.baseline_period
    )
    payload = WorkerRequest(
        investigation_id="inv-slow-0001",
        provider="aws",
        request=request,
        task=build_plan("inv-slow-0001", request, comparison).tasks[0],
        candidates=comparison.candidates_for("aws"),
    ).model_dump(mode="json")
    with TestClient(create_worker_app(investigator, "slow")) as client:
        response = client.post("/investigate", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "partial"
    assert response.json()["findings"]


def test_each_hop_waits_longer_than_the_one_behind_it(settings: Settings) -> None:
    http = settings.with_overrides(worker_mode="http", orchestrator_mode="http")
    worker = http.worker_deadline_seconds(live=True)
    client = build_worker_clients(http)["aws"]
    assert http.max_agent_seconds < worker < client.live_timeout < HttpOrchestrator(http).live_timeout


def test_long_resource_ids_do_not_stop_the_plan() -> None:
    """Three long Azure ids used to push the task question past its own limit."""

    request = _request(providers=["azure"])
    ids = [
        f"/subscriptions/{'0' * 36}/resourceGroups/{'g' * 90}/providers/Microsoft.Compute/"
        f"virtualMachineScaleSets/{'v' * 60}{index}/extensions/{'e' * 60}"
        for index in range(3)
    ]
    records = [
        CostRecord(
            provider="azure",
            billing_account_id="subscription",
            usage_date=request.start_date + timedelta(days=1),
            service_name="Virtual Machines",
            resource_id=resource_id,
            usage_quantity=1.0,
            billed_cost=100.0,
            effective_cost=100.0,
        )
        for resource_id in ids
    ]
    comparison = compare_periods(records, ["azure"], request.current_period, request.baseline_period)
    [task] = build_plan("inv-long-0001", request, comparison).tasks
    assert len(task.question) <= 1000
    assert sorted(task.must_explain) == sorted(ids), "the specialist still gets the full ids"
