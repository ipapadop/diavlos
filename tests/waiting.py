# SPDX-License-Identifier: Apache-2.0
"""Waiting for a condition, shared by the unit and integration tests."""

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable

import pytest

from diavlos import Job, JobStatus


async def wait_until(
    predicate: Callable[[], bool | Awaitable[bool]], *, description: str, timeout: float = 5.0
) -> None:
    deadline = time.monotonic() + timeout
    last_exception: Exception | None = None
    while time.monotonic() < deadline:
        try:
            outcome = predicate()
            if await outcome if inspect.isawaitable(outcome) else outcome:
                return
        except Exception as exc:
            last_exception = exc
        await asyncio.sleep(0.05)
    message = f"timed out waiting for {description}"
    if last_exception is not None:
        message = f"{message}; last error: {last_exception}"
    pytest.fail(message)


async def wait_for_status(job: Job, status: JobStatus) -> None:
    async def reached() -> bool:
        return await job.status() is status

    await wait_until(reached, description=f"a {status} job")
