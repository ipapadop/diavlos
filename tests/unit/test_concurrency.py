# SPDX-License-Identifier: Apache-2.0
"""Tests for overlapping independent calls on one event loop."""

import asyncio
import gc
import threading

import pytest

from diavlos.concurrency import call_in_thread, map_bounded, settled, was_abandoned, within


class Gate:
    """Coroutine function that records how many of its calls are running at once."""

    def __init__(self) -> None:
        self.running = 0
        self.peak = 0
        self.finished: list[int] = []

    async def __call__(self, item: int) -> int:
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            # Later items finish first, so results in order are not results as they came.
            await asyncio.sleep(0.01 * (5 - item))
            if item < 0:
                msg = f"item {item}"
                raise ValueError(msg)
            return item * 2
        finally:
            self.running -= 1
            self.finished.append(item)


async def test_map_bounded_order() -> None:
    gate = Gate()

    assert await map_bounded(4, gate, [1, 2, 3, 4]) == [2, 4, 6, 8]
    assert gate.finished == [4, 3, 2, 1]


@pytest.mark.parametrize("limit", [1, 2, 5])
async def test_map_bounded_limit(limit: int) -> None:
    """`map_bounded` runs as many calls at once as its limit."""
    gate = Gate()

    await map_bounded(limit, gate, [0, 1, 2, 3, 4])

    assert gate.peak == limit


async def test_map_bounded_no_items() -> None:
    assert await map_bounded(3, Gate(), []) == []


async def test_map_bounded_failure_waits_for_all() -> None:
    """`map_bounded` lets every call end before it raises the first failure."""
    gate = Gate()

    with pytest.raises(ValueError, match="item -1"):
        await map_bounded(4, gate, [1, -1, -2, 2])

    assert sorted(gate.finished) == [-2, -1, 1, 2]


async def test_map_bounded_returned_exception() -> None:
    """A call may report its failure as a value, so that it does not end the others."""
    failure = ValueError("reported")

    async def report(item: int) -> int | Exception:
        return failure if item == 1 else item

    assert await map_bounded(2, report, [0, 1, 2]) == [0, failure, 2]


async def test_map_bounded_cancellation() -> None:
    """Cancelling `map_bounded` cancels the calls it started."""
    started = asyncio.Event()
    cancelled: list[int] = []

    async def wait(item: int) -> None:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(item)
            raise

    sweep = asyncio.create_task(map_bounded(2, wait, [0, 1, 2]))
    await started.wait()
    await asyncio.sleep(0)

    sweep.cancel()

    with pytest.raises(asyncio.CancelledError):
        await sweep
    # The third call was still waiting for its turn, so it never started.
    assert sorted(cancelled) == [0, 1]


async def test_call_in_thread_result() -> None:
    """`call_in_thread` returns what the function returns off the loop."""
    caller = threading.get_ident()

    assert await call_in_thread(threading.get_ident) != caller


async def test_call_in_thread_failure() -> None:
    def fail() -> None:
        msg = "refused"
        raise ValueError(msg)

    with pytest.raises(ValueError, match="refused"):
        await call_in_thread(fail)


async def test_settled_outcome() -> None:
    """Settled returns the result and raises the failure of its work."""

    async def fail() -> None:
        msg = "refused"
        raise ValueError(msg)

    assert await settled(asyncio.sleep(0, "done")) == "done"
    with pytest.raises(ValueError, match="refused"):
        await settled(fail())


async def test_call_in_thread_discards_late_result() -> None:
    """`call_in_thread` discards a result that arrives after the wait ended."""
    release, discarded = threading.Event(), threading.Event()
    results: list[str] = []

    def acquire() -> str:
        release.wait(10)
        return "acquired"

    def discard(result: str) -> None:
        results.append(result)
        discarded.set()

    waiting = asyncio.create_task(call_in_thread(acquire, discard=discard))
    await asyncio.sleep(0.01)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert results == []

    release.set()

    assert await asyncio.to_thread(discarded.wait, 10)
    assert results == ["acquired"]


async def test_call_in_thread_keeps_result() -> None:
    """`call_in_thread` keeps a result that its caller received."""
    discarded: list[str] = []

    assert await call_in_thread(lambda: "acquired", discard=discarded.append) == "acquired"
    await asyncio.sleep(0.01)
    assert discarded == []


@pytest.mark.parametrize(("grace", "cancellations"), [(0.05, 1), (10, 2)])
async def test_settled_gives_up(grace: float, cancellations: int) -> None:
    """A host that stopped answering must not hold a cancelled caller."""
    cancelled = False

    async def work() -> None:
        nonlocal cancelled
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled = True
            raise

    waiting = asyncio.create_task(settled(work(), grace=grace))
    for _ in range(cancellations):
        await asyncio.sleep(0.01)
        assert not waiting.done()
        waiting.cancel()

    await asyncio.wait([waiting], timeout=5)
    assert waiting.done()
    with pytest.raises(asyncio.CancelledError) as caught:
        await waiting
    assert cancelled
    assert was_abandoned(caught.value)


async def test_within() -> None:
    cancelled = False

    async def late() -> None:
        nonlocal cancelled
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled = True
            raise

    assert await within(asyncio.sleep(0, "done"), 1) == "done"
    assert await within(asyncio.sleep(0, "done"), None) == "done"
    with pytest.raises(TimeoutError):
        await within(late(), 0.01)
    assert cancelled


async def test_within_step_fails_late(caplog: pytest.LogCaptureFixture) -> None:
    """The loop would log the failure with its traceback, which can hold a command."""

    async def fail_when_cancelled() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            msg = "secret"
            raise OSError(msg) from None

    with pytest.raises(TimeoutError):
        await within(fail_when_cancelled(), 0.01)
    gc.collect()

    assert caplog.text == ""


async def test_within_during_cancellation() -> None:
    """Within reports a timeout in a task that is being cancelled."""

    async def roll_back() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            with pytest.raises(TimeoutError):
                await within(asyncio.sleep(10), 0.01)
            raise

    task = asyncio.create_task(roll_back())
    await asyncio.sleep(0.01)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_nested_settled_adds_no_grace() -> None:
    """The caller would wait twice, and a second cancellation would not end the wait."""
    waiting = asyncio.create_task(settled(settled(asyncio.sleep(60), grace=30), grace=0.05))
    await asyncio.sleep(0.01)
    waiting.cancel()

    await asyncio.wait([waiting], timeout=5)
    assert waiting.done()
    with pytest.raises(asyncio.CancelledError) as caught:
        await waiting
    assert was_abandoned(caught.value)


@pytest.mark.parametrize("fails", [False, True])
async def test_settled_without_grace(*, fails: bool) -> None:
    """Nothing can stop such a step, so its failure is its own and nothing is abandoned."""
    release = asyncio.Event()

    async def step() -> None:
        await release.wait()
        if fails:
            msg = "refused"
            raise ValueError(msg)

    waiting = asyncio.create_task(settled(step(), grace=None))
    await asyncio.sleep(0.01)
    for _ in range(3):
        waiting.cancel()
        await asyncio.sleep(0.01)
    assert not waiting.done()

    release.set()

    with pytest.raises(asyncio.CancelledError) as caught:
        await waiting
    assert not was_abandoned(caught.value)


async def test_call_in_thread_discard_race() -> None:
    """The result is set, but the cancellation reaches the caller before it resumes."""
    discarded = threading.Event()
    results: list[str] = []
    loop = asyncio.get_running_loop()
    waiting: asyncio.Task[str]

    def acquire() -> str:
        # Queued before the delivery, and run in the same turn of the loop as it.
        loop.call_soon_threadsafe(lambda: loop.call_soon(waiting.cancel))
        return "acquired"

    def discard(result: str) -> None:
        results.append(result)
        discarded.set()

    waiting = asyncio.create_task(call_in_thread(acquire, discard=discard))

    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert await asyncio.to_thread(discarded.wait, 10)
    assert results == ["acquired"]


@pytest.mark.parametrize("fails", [False, True])
async def test_settled_cancels_caller_last(
    caplog: pytest.LogCaptureFixture, *, fails: bool
) -> None:
    """A failure counts as abandoned: Ctrl-C can kill the client of a command that runs on.

    The loop must not log it, because its traceback can hold command text.
    """
    release = asyncio.Event()

    async def step() -> None:
        await release.wait()
        if fails:
            msg = "s3cret"
            raise ValueError(msg)

    errors: list[BaseException] = []

    async def caller() -> None:
        try:
            await settled(step())
        except asyncio.CancelledError as exc:
            errors.append(exc)

    calling = asyncio.create_task(caller())
    await asyncio.sleep(0.01)
    calling.cancel()
    await asyncio.sleep(0.01)
    assert not calling.done()

    release.set()
    await calling
    await asyncio.sleep(0.01)

    assert [was_abandoned(error) for error in errors] == [fails]
    assert caplog.records == []


async def test_within_ends_what_is_cancelled() -> None:
    """A cancelled call must not return while what it waited for still runs, such as a process."""
    ended = False

    async def step() -> None:
        nonlocal ended
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            ended = True

    running = asyncio.create_task(within(step(), 5))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert ended
