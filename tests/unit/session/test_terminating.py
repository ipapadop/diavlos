# SPDX-License-Identifier: Apache-2.0
"""Tests for `terminating()`."""

import asyncio
from unittest.mock import create_autospec

import pytest

from diavlos import Session, SessionCleanupError, terminating


def _session() -> Session:
    return create_autospec(Session, instance=True)


async def test_it_ends_the_session_after_the_block() -> None:
    session = _session()

    async with terminating(session) as same:
        assert same is session
        session.terminate.assert_not_awaited()

    session.terminate.assert_awaited_once_with()


async def test_it_ends_the_session_after_an_error() -> None:
    session = _session()
    error = ValueError("of the block")

    with pytest.raises(ValueError, match="of the block"):
        async with terminating(session):
            raise error

    session.terminate.assert_awaited_once_with()


async def test_it_ends_the_session_after_a_cancellation() -> None:
    session = _session()
    entered = asyncio.Event()

    async def work() -> None:
        async with terminating(session):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(work())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    session.terminate.assert_awaited_once_with()


async def test_a_failed_release_keeps_the_error_of_the_block() -> None:
    session = _session()
    session.terminate.side_effect = SessionCleanupError("handle", [])
    error = ValueError("of the block")

    with pytest.raises(SessionCleanupError) as caught:
        async with terminating(session):
            raise error

    assert caught.value.__context__ is error
