"""Stopping the worker's process is the SDK's job on ``mistralai-workflows`` 4, not the
entrypoint's. ``run_worker`` takes SIGTERM when nobody else owns it and leaves a handler the
caller installed. The entrypoint's side of that contract is under test here with a patched
``run_worker``; the real one draining a live activity across stop signals is covered by the
capability's own ``test_run_worker_drain``.
"""

import asyncio
import contextlib
import signal
import threading

import pytest
from mistralai_capabilities.workflows import client as workflows_client
from worker.entrypoints import worker as entrypoint


@pytest.fixture
def main_thread() -> None:
    # The SDK accepts SIGTERM only in the main thread, which is where ``asyncio.run`` runs the
    # loop in production; a stop signal ends the test process anywhere else.
    if threading.current_thread() is not threading.main_thread():
        pytest.fail("run this test from the main thread")


@pytest.fixture
def serving(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """A fake ``run_worker`` that runs until the test cancels the caller."""
    entered = asyncio.Event()

    async def _serve_forever(_classes: list[type]) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(workflows_client, "setup_worker_logging", lambda: None)
    monkeypatch.setattr(entrypoint.workflows, "discover_all_workflows_in_package", lambda _package: [])
    monkeypatch.setattr(workflows_client, "run_worker", _serve_forever)
    return entered


async def test_the_entrypoint_installs_no_sigterm_handler(serving: asyncio.Event, main_thread: None) -> None:
    previous = signal.getsignal(signal.SIGTERM)
    task = asyncio.create_task(entrypoint.main())
    try:
        await asyncio.wait_for(serving.wait(), timeout=10)
        # While main() serves, SIGTERM is still the test runner's: a handler main() installed, like
        # the one the template used to take, would show here and shadow the SDK's.
        assert signal.getsignal(signal.SIGTERM) is previous
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
