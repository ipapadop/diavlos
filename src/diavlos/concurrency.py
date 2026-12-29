# SPDX-License-Identifier: Apache-2.0
"""Overlapping independent remote work on one event loop."""

import asyncio
import threading
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from typing import Any, TypeVar
from weakref import WeakKeyDictionary

SETTLE_SECONDS = 10.0

_ABANDONED = "a step was abandoned before it ended"

_callers: WeakKeyDictionary[asyncio.Future[Any], asyncio.Task[Any] | None] = WeakKeyDictionary()
"""The task that waits in `settled` for each step."""

_A = TypeVar("_A")
_T = TypeVar("_T")


async def map_bounded(
    limit: int, function: Callable[[_A], Awaitable[_T]], items: Iterable[_A]
) -> list[_T]:
    """Call a coroutine function on every item, at most `limit` calls at a time.

    Every call runs to its end even if another fails, so none is left running when this
    returns. Cancelling this call cancels the calls still running.

    Args:
        limit: The maximum number of calls to run at once.
        function: A coroutine function to call on each item.
        items: The items.

    Returns:
        The result of each call, in the order of the items.

    Raises:
        BaseException: The failure of the first item, in order, whose call raised.
    """
    semaphore = asyncio.Semaphore(limit)

    async def bounded(item: _A) -> _T:
        async with semaphore:
            return await function(item)

    tasks = [asyncio.create_task(bounded(item)) for item in items]
    await asyncio.gather(*tasks, return_exceptions=True)
    # Read each task itself: a call may return an exception as its result.
    return [task.result() for task in tasks]


async def call_in_thread(
    function: Callable[[], _T], *, discard: Callable[[_T], object] | None = None
) -> _T:
    """Call a blocking function in a daemon thread of its own.

    For a call that can block for long, such as a command in a container. Unlike
    `asyncio.to_thread`, it takes no worker of the pool that short calls share, and a call that
    a timeout or a cancellation stops waiting for doesn't keep the process from exiting. That
    call can't be stopped: it runs on, and its outcome is dropped.

    Args:
        function: The function to call.
        discard: A function called in a thread with a result that nothing waits for any more, to
            release what the function acquired. What it raises is lost.

    Returns:
        The return value of the function.

    Raises:
        BaseException: Whatever the function raises.
    """
    loop = asyncio.get_running_loop()
    outcome: asyncio.Future[_T] = loop.create_future()

    def fail(exc: BaseException) -> None:
        if not outcome.done():
            outcome.set_exception(exc)

    def deliver(result: _T) -> None:
        if not outcome.done():
            outcome.set_result(result)
        elif discard is not None:
            # A timeout or a cancellation has ended the wait.
            threading.Thread(target=discard, args=(result,), daemon=True).start()

    def call() -> None:
        try:
            result = function()
        except BaseException as exc:
            # The loop may have closed while the function ran.
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(fail, exc)
            return
        try:
            loop.call_soon_threadsafe(deliver, result)
        except RuntimeError:
            if discard is not None:
                discard(result)

    threading.Thread(target=call, name="diavlos-call", daemon=True).start()
    try:
        return await outcome
    except asyncio.CancelledError:
        # A result can be delivered just before the cancellation reaches the caller.
        if discard is not None and not outcome.cancelled() and outcome.exception() is None:
            threading.Thread(target=discard, args=(outcome.result(),), daemon=True).start()
        raise


async def settled(awaitable: Awaitable[_T], *, grace: float | None = SETTLE_SECONDS) -> _T:
    """Await something to its end, for a while even after this call is cancelled.

    For a step whose command could still take effect on a host after a cancellation stopped
    waiting for it, and after a cleanup looked for what it makes. The caller is cancelled
    once the step has ended, so that what it made can be found and released. A step that
    doesn't end within `grace` seconds of the cancellation, or before a second one, is
    cancelled itself, so that a host that stopped answering can't hold its caller.

    A step inside another one is cancelled only once the outer one has been given up, so its
    own grace isn't added.

    Args:
        awaitable: The awaitable to wait for.
        grace: The number of seconds a cancelled call still waits for the awaitable, or `None` to
            wait for its end however long it takes and however often the call is cancelled, for work
            that nothing can stop.

    Returns:
        The result of the awaitable.

    Raises:
        asyncio.CancelledError: If this call was cancelled; the outcome of the awaitable is
            dropped. `was_abandoned` tells whether the awaitable may still take effect.
        BaseException: Whatever the awaitable raises.
    """
    caller = asyncio.current_task()
    if caller in _callers and grace is not None:
        grace = 0

    async def step() -> _T:
        # Here, not after the task is made: an eager task runs before its maker has it.
        if (current := asyncio.current_task()) is not None:
            _callers[current] = caller
        return await awaitable

    task = asyncio.create_task(step())
    try:
        # Not `asyncio.shield`: since Python 3.14 it has the loop log, with its traceback,
        # the failure of a step whose caller was cancelled.
        await asyncio.wait([task])
    except asyncio.CancelledError:
        while grace is None and not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait([task])
        with suppress(asyncio.CancelledError):
            await asyncio.wait([task], timeout=grace)
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.wait([task])
        # A failure proves no more than giving up does: Ctrl-C at a terminal also ends an
        # `ssh` that shares it, while the command on the host runs on. But if nothing can stop
        # the step, its failure is its own. Asking for the failure also keeps the loop from
        # reporting it as lost.
        if task.done() and not task.cancelled() and (task.exception() is None or grace is None):
            raise
        # Marked by its argument, not its type: before Python 3.13 `asyncio.timeout` turns
        # only `CancelledError` itself into a timeout.
        raise asyncio.CancelledError(_ABANDONED) from None
    return task.result()


def responsible_task() -> asyncio.Task[Any] | None:
    """Return the current task, or for a step of `settled` the task that waits for it.

    A step acts for its caller, which does nothing until the step ends.
    """
    task = asyncio.current_task()
    while task is not None and (caller := _callers.get(task)) is not None:
        task = caller
    return task


def was_abandoned(error: BaseException) -> bool:
    """Return whether `settled` was cancelled in a step that may still take effect.

    That is a step that it gave up, or one with a grace that failed after the cancellation.

    Looking for what such a step makes proves nothing yet, so its record must be kept.

    Args:
        error: The exception that `settled` raised in this task.
    """
    return isinstance(error, asyncio.CancelledError) and _ABANDONED in error.args


async def within(awaitable: Awaitable[_T], timeout: float | None) -> _T:
    """Await something for a limited time.

    Unlike `asyncio.timeout`, it reports the timeout in a task that is being cancelled on
    Python before 3.11.3 too, as a rollback after a cancellation is.

    Args:
        awaitable: The awaitable to wait for. If it doesn't end in time, or this call is
            cancelled, it is cancelled, and this call waits for its end.
        timeout: The number of seconds to wait, or `None` to wait indefinitely.

    Returns:
        The result of the awaitable.

    Raises:
        TimeoutError: If the awaitable doesn't end before `timeout` elapses.
        BaseException: Whatever the awaitable raises.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait([task], timeout=timeout)
    except asyncio.CancelledError:
        await _end(task)
        raise
    if not done:
        await _end(task)
        raise TimeoutError
    return task.result()


async def _end(task: asyncio.Future[Any]) -> None:
    """Cancel a task and wait for its end, so that nothing it runs outlives its caller.

    Args:
        task: The task.
    """
    task.cancel()
    await asyncio.wait([task])
    if not task.cancelled():
        # Asked for, so that the loop doesn't report a failure as lost, with its traceback.
        task.exception()
