"""How the gateway reaches the ADK orchestrator.

Same contract either way, so the gateway (and therefore both UIs) never care
whether the orchestrator is in-process or a separate service.
"""

from __future__ import annotations

from typing import Any, Protocol

import httpx
from cloudcause_contracts import InvestigationReport, InvestigationRequest, Settings

#: Room for loading, comparing, and validating around the specialists.
_LIVE_MARGIN_SECONDS = 60.0


class OrchestratorLink(Protocol):
    async def run(
        self, request: InvestigationRequest, investigation_id: str, emit: Any
    ) -> InvestigationReport: ...

    async def health(self) -> dict[str, Any]: ...


class InProcessOrchestrator:
    """Offline default: one process, full progress streaming."""

    transport = "inprocess"

    def __init__(self, settings: Settings) -> None:
        from cloudcause_orchestrator import Orchestrator

        self.orchestrator = Orchestrator(settings)

    async def run(
        self, request: InvestigationRequest, investigation_id: str, emit: Any
    ) -> InvestigationReport:
        return await self.orchestrator.run(request, investigation_id=investigation_id, emit=emit)

    async def health(self) -> dict[str, Any]:
        return {"transport": self.transport, **await self.orchestrator.health()}


class OrchestratorServiceError(RuntimeError):
    """The orchestrator service answered, and said why it could not finish."""


class HttpOrchestrator:
    """Calls the ADK orchestrator service over HTTP."""

    transport = "http"

    def __init__(self, settings: Settings) -> None:
        self.base_url = settings.orchestrator_url.rstrip("/")
        self.timeout = max(settings.worker_timeout_seconds * 3, 120.0)
        # The specialists run side by side, so one live deadline covers them all.
        self.live_timeout = max(
            self.timeout, settings.worker_deadline_seconds(live=True) + _LIVE_MARGIN_SECONDS
        )

    async def run(
        self, request: InvestigationRequest, investigation_id: str, emit: Any
    ) -> InvestigationReport:
        emit("investigate", f"Delegating to the ADK orchestrator at {self.base_url}")
        timeout = self.live_timeout if request.live_agents_requested else self.timeout
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{self.base_url}/investigate",
                params={"investigation_id": investigation_id},
                json=request.model_dump(mode="json"),
            )
        if response.status_code >= 400:
            raise OrchestratorServiceError(_service_detail(response))
        report = InvestigationReport.model_validate(response.json())
        for status in report.provider_statuses:
            emit(
                "investigate",
                f"{status.provider}: {status.status}, {status.finding_count} finding(s)",
                provider=status.provider,
                status="completed",
            )
        emit("report", "Investigation complete", status="completed", findings=len(report.findings))
        return report

    async def health(self) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/health")
                return {"transport": self.transport, "url": self.base_url, **response.json()}
        except (httpx.HTTPError, ValueError) as error:
            return {
                "transport": self.transport,
                "url": self.base_url,
                "status": "unreachable",
                "error": str(error),
            }


def _service_detail(response: httpx.Response) -> str:
    """The reason in the service's error envelope, as the in-process path would give it."""

    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return detail if isinstance(detail, str) else f"orchestrator returned HTTP {response.status_code}"


def build_orchestrator_link(settings: Settings) -> OrchestratorLink:
    if settings.orchestrator_mode == "http":
        return HttpOrchestrator(settings)
    return InProcessOrchestrator(settings)
