import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from dstack._internal.server.background.pipeline_tasks.runs import RunFetcher, RunWorker


@pytest.fixture
def fetcher() -> RunFetcher:
    return RunFetcher(
        queue=asyncio.Queue(),
        queue_desired_minsize=1,
        min_processing_interval=timedelta(seconds=5),
        lock_timeout=timedelta(seconds=30),
        heartbeater=Mock(),
    )


@pytest.fixture
def worker() -> RunWorker:
    return RunWorker(queue=Mock(), heartbeater=Mock(), pipeline_hinter=Mock())


@pytest.fixture(autouse=True)
def gateway_stats(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """
    Stubs gateway traffic stats, which come over SSH. Service runs get no stats by default;
    set `return_value` to process a run with stats.
    """
    get_stats = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "dstack._internal.server.background.pipeline_tasks.runs.get_combined_gateway_stats",
        get_stats,
    )
    return get_stats
