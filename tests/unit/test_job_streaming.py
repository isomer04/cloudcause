"""Every open progress stream sees every event once, and closes when the run ends."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest
from cloudcause_contracts import InvestigationRequest
from cloudcause_worker_core import InvestigationJob


@pytest.fixture
def job() -> InvestigationJob:
    request = InvestigationRequest(
        providers=["aws"],
        start_date=date(2026, 7, 13),
        end_date=date(2026, 7, 19),
        comparison_start_date=date(2026, 7, 6),
        comparison_end_date=date(2026, 7, 12),
    )
    job = InvestigationJob("inv-stream-0001", request)
    job.mark_running()
    return job


async def _read(job: InvestigationJob) -> list[int]:
    return [event.sequence async for event in job.stream()]


async def test_a_late_reader_gets_earlier_events_once(job: InvestigationJob) -> None:
    job.emit("normalize")
    job.emit("analyze")
    reader = asyncio.create_task(_read(job))
    await asyncio.sleep(0)
    job.emit("report")
    job.finish()
    assert await asyncio.wait_for(reader, timeout=1) == [1, 2, 3]


async def test_two_readers_both_see_the_whole_run_and_close(job: InvestigationJob) -> None:
    job.emit("normalize")
    readers = [asyncio.create_task(_read(job)) for _ in range(2)]
    await asyncio.sleep(0)
    for stage in ("analyze", "plan", "report"):
        job.emit(stage)
        await asyncio.sleep(0)
    job.finish()
    assert await asyncio.wait_for(asyncio.gather(*readers), timeout=1) == [[1, 2, 3, 4]] * 2


async def test_a_reader_that_leaves_is_forgotten(job: InvestigationJob) -> None:
    job.emit("normalize")
    stream = job.stream()
    await anext(stream)
    assert len(job._subscribers) == 1
    await stream.aclose()
    assert job._subscribers == set()
