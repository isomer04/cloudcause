"""Worker clients.

``inprocess`` imports the sibling services directly, which is what the offline
default and the test suite use. ``http`` calls them over their versioned HTTP
contract, which is how Docker Compose and any real deployment run.
"""

from __future__ import annotations

import time
from typing import Protocol

import httpx
from cloudcause_contracts import Provider, Settings, WorkerRequest, WorkerResponse
from cloudcause_knowledge import KnowledgeStore
from cloudcause_rate_limit import AIRequestGovernor, build_rate_limiter
from cloudcause_worker_core import ProviderInvestigator


class WorkerClient(Protocol):
    provider: Provider

    async def investigate(self, request: WorkerRequest) -> WorkerResponse: ...

    async def health(self) -> dict[str, object]: ...


class InProcessWorkerClient:
    """Runs a provider specialist inside this process."""

    def __init__(self, investigator: ProviderInvestigator) -> None:
        self.investigator = investigator
        self.provider = investigator.provider

    async def investigate(self, request: WorkerRequest) -> WorkerResponse:
        return await self.investigator.investigate(request)

    async def health(self) -> dict[str, object]:
        return {"status": "ok", "transport": "inprocess", **self.investigator.capabilities()}


#: Added to the worker's own deadline, so its error envelope arrives before this
#: client gives up and reports a bare timeout instead.
_CLIENT_MARGIN_SECONDS = 5.0


class HttpWorkerClient:
    """Calls a provider specialist over its versioned HTTP contract."""

    def __init__(
        self, provider: Provider, base_url: str, timeout: float, live_timeout: float | None = None
    ) -> None:
        self.provider = provider
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.live_timeout = live_timeout if live_timeout is not None else timeout

    async def investigate(self, request: WorkerRequest) -> WorkerResponse:
        started = time.perf_counter()
        timeout = self.live_timeout if request.request.live_agents_requested else self.timeout
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(f"{self.base_url}/investigate", json=request.model_dump(mode="json"))
                if response.status_code >= 400:
                    detail = response.json().get("detail", response.text)
                    return WorkerResponse(
                        investigation_id=request.investigation_id,
                        provider=self.provider,
                        status="failed",
                        message=f"worker returned {response.status_code}: {detail}",
                        duration_seconds=round(time.perf_counter() - started, 3),
                    )
                return WorkerResponse.model_validate(response.json())
        except (httpx.HTTPError, ValueError) as error:
            return WorkerResponse(
                investigation_id=request.investigation_id,
                provider=self.provider,
                status="failed",
                message=f"{type(error).__name__}: {error}",
                duration_seconds=round(time.perf_counter() - started, 3),
            )

    async def health(self) -> dict[str, object]:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/health")
                return {"transport": "http", "url": self.base_url, **response.json()}
        except (httpx.HTTPError, ValueError) as error:
            return {"status": "unreachable", "transport": "http", "url": self.base_url, "error": str(error)}


def build_worker_clients(
    settings: Settings, knowledge: KnowledgeStore | None = None
) -> dict[Provider, WorkerClient]:
    """GCP always runs in-process (this service is the GCP specialist)."""

    from .gcp_investigator import GcpInvestigator

    # One governor shared by every in-process investigator this call builds,
    # so AWS and Azure draw from the same OpenAI concurrency/rate bucket
    # instead of each getting its own private allowance. HTTP-topology workers
    # are separate processes and build their own governor at their own entry
    # point; only a Redis backend lets those share state with each other.
    governor = AIRequestGovernor(build_rate_limiter(settings), settings)
    clients: dict[Provider, WorkerClient] = {
        "gcp": InProcessWorkerClient(GcpInvestigator(settings, knowledge, governor))
    }
    if settings.worker_mode == "http":
        timeout, live_timeout = (
            settings.worker_deadline_seconds(live=live) + _CLIENT_MARGIN_SECONDS for live in (False, True)
        )
        for provider, url in (("aws", settings.aws_worker_url), ("azure", settings.azure_worker_url)):
            clients[provider] = HttpWorkerClient(provider, url, timeout, live_timeout)
        return clients

    from cloudcause_aws import AwsInvestigator
    from cloudcause_azure import AzureInvestigator

    clients["aws"] = InProcessWorkerClient(AwsInvestigator(settings, knowledge, governor))
    clients["azure"] = InProcessWorkerClient(AzureInvestigator(settings, knowledge, governor))
    return clients
