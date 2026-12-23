"""The purge startup wait must not spin the event loop while the lease is pending."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from integrations.telephony import runtime as runtime_module
from integrations.telephony.runtime import TelephonyRuntime


class _CountingWorker:
    """Expose ``_runtime_token`` like the real worker and count every check."""

    def __init__(self) -> None:
        self.token: str | None = None
        self.token_reads = 0

    @property
    def _runtime_token(self) -> str | None:
        self.token_reads += 1
        return self.token


@pytest.mark.asyncio
async def test_purge_lease_wait_polls_instead_of_spinning() -> None:
    worker = _CountingWorker()

    async def acquire_lease_later() -> None:
        await asyncio.sleep(0.05)
        worker.token = "purge-runtime-lease"
        await asyncio.Event().wait()

    task = asyncio.create_task(acquire_lease_later())
    try:
        await asyncio.wait_for(
            TelephonyRuntime._wait_for_purge_lease(worker, task), timeout=5
        )
        # The wait leaves the running worker task untouched.
        assert not task.done()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    # A 50 ms acquisition takes a handful of short polls; yielding with
    # asyncio.sleep(0) re-checked the token thousands of times.
    assert worker.token_reads < 100


@pytest.mark.asyncio
async def test_purge_lease_wait_wakes_at_once_when_the_worker_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A poll interval far beyond the test timeout proves the failure wakes
    # the wait instead of waiting out the interval.
    monkeypatch.setattr(runtime_module, "_PURGE_LEASE_POLL_SECONDS", 60.0)
    worker = _CountingWorker()

    async def fail_during_startup() -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("purge lease acquisition failed")

    task = asyncio.create_task(fail_during_startup())
    with pytest.raises(RuntimeError, match="purge lease acquisition failed"):
        await asyncio.wait_for(
            TelephonyRuntime._wait_for_purge_lease(worker, task), timeout=5
        )


@pytest.mark.asyncio
async def test_purge_lease_wait_reports_a_worker_that_exits_without_a_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_module, "_PURGE_LEASE_POLL_SECONDS", 60.0)
    worker = _CountingWorker()

    async def exit_without_lease() -> None:
        await asyncio.sleep(0.01)

    task = asyncio.create_task(exit_without_lease())
    with pytest.raises(
        RuntimeError, match="phone data purge worker stopped during startup"
    ):
        await asyncio.wait_for(
            TelephonyRuntime._wait_for_purge_lease(worker, task), timeout=5
        )
