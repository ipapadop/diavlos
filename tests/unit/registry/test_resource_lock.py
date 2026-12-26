# SPDX-License-Identifier: MIT
"""Tests for the lock that serializes changes to one session's resources."""

import asyncio

import pytest

from diavlos.concurrency import settled
from diavlos.registry import SessionRegistry
from diavlos.registry.resource_lock import ResourceLock


async def test_another_task_waits_until_the_last_hold_is_given_up() -> None:
    """Also one that the holder started, which does not share its hold."""
    lock = ResourceLock()
    events: list[str] = []

    async def other() -> None:
        async with lock:
            events.append("other")

    async with lock:
        async with lock:
            waiting = asyncio.create_task(other())
            await asyncio.sleep(0.01)
        # One hold is left, so the other task still waits.
        await asyncio.sleep(0.01)
        events.append("owner")

    await waiting
    assert events == ["owner", "other"]


@pytest.mark.parametrize("eager", [False, True])
async def test_a_settled_step_uses_the_hold_of_its_caller(*, eager: bool) -> None:
    """Its caller waits for it, so it would wait for itself. A task that it starts may not."""
    if eager:
        factory = getattr(asyncio, "eager_task_factory", None)
        if factory is None:
            pytest.skip("eager tasks need Python 3.12")
        asyncio.get_running_loop().set_task_factory(factory)
    lock = ResourceLock()

    async def step() -> None:
        await lock.acquire(0.05)
        lock.release()
        with pytest.raises(TimeoutError):
            await asyncio.create_task(lock.acquire(0.05))

    async with lock:
        await settled(settled(step()))


async def test_the_lock_is_freed_when_its_holder_fails() -> None:
    lock = ResourceLock()

    async def fail() -> None:
        async with lock:
            msg = "failed"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="failed"):
        await fail()

    # Not `asyncio.wait_for`, which takes the lock in a task of its own before Python 3.12.
    async with asyncio.timeout(1):
        await lock.acquire()
    lock.release()


async def test_a_task_cannot_release_a_lock_it_does_not_hold() -> None:
    lock = ResourceLock()

    with pytest.raises(RuntimeError, match="not held"):
        lock.release()

    async def take() -> None:
        await lock.acquire()

    await asyncio.create_task(take())
    with pytest.raises(RuntimeError, match="not held"):
        lock.release()


async def test_a_waiter_that_is_cancelled_does_not_take_the_lock() -> None:
    lock = ResourceLock()

    async with lock:
        waiting = asyncio.create_task(lock.acquire())
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

    # Not `asyncio.wait_for`, which takes the lock in a task of its own before Python 3.12.
    async with asyncio.timeout(1):
        await lock.acquire()
    lock.release()


def test_every_object_of_one_session_shares_its_lock() -> None:
    registry = SessionRegistry()

    assert registry.resource_lock("a") is registry.resource_lock("a")
    assert registry.resource_lock("a") is not registry.resource_lock("b")


async def test_a_wait_for_the_lock_can_be_limited() -> None:
    lock = ResourceLock()
    held, release = asyncio.Event(), asyncio.Event()

    async def holder() -> None:
        async with lock:
            held.set()
            await release.wait()

    holding = asyncio.create_task(holder())
    await held.wait()

    with pytest.raises(TimeoutError):
        await lock.acquire(0.01)

    release.set()
    await holding
    await lock.acquire(0)
    lock.release()


@pytest.mark.parametrize("steps", range(5))
@pytest.mark.parametrize("timeout", [None, 5])
async def test_a_task_cancelled_while_it_takes_the_lock_leaves_it_free(
    steps: int, timeout: float | None
) -> None:
    """Whichever step of taking it the cancellation meets."""
    lock = ResourceLock()

    async def take() -> None:
        await lock.acquire(timeout)
        try:
            await asyncio.sleep(10)
        finally:
            lock.release()

    taking = asyncio.create_task(take())
    for _ in range(steps):
        await asyncio.sleep(0)
    taking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await taking

    await lock.acquire(1)
    lock.release()
