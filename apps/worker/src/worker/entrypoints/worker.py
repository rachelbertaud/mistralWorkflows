"""Discover every workflow class in the `worker.workflows` package and serve them.

Registers no schedules: those are declared in the ``schedules`` command and applied by that
deployment init step, so a cadence change needs no worker restart and replicas cannot register
conflicting copies.

Since ``mistralai-workflows`` 4.0.0 ``run_worker`` owns SIGTERM: it drains running activities
before returning. SIGINT is not drained on SDK 4, so ``worker.entrypoints.dev`` stops this
process with SIGTERM. This module installs no handler of its own: one would win over the
SDK's, and the process would be killed mid-activity instead.
"""

import asyncio

import mistralai.workflows as workflows
import structlog
from mistralai_capabilities.workflows import client as workflows_client

logger = structlog.get_logger("workflows")


async def main() -> None:
    workflows_client.setup_worker_logging()
    workflow_classes = workflows.discover_all_workflows_in_package("worker.workflows")
    names = [workflows.get_workflow_definition(wf).name for wf in workflow_classes]
    logger.info("workflow discovery complete", total=len(names), workflows=names)
    await workflows_client.run_worker(workflow_classes)


if __name__ == "__main__":
    asyncio.run(main())
