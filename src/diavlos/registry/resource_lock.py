# SPDX-License-Identifier: Apache-2.0
"""The lock that serializes changes to one session's owned resources."""

import asyncio
from types import TracebackType
from typing import Any

from diavlos.concurrency import responsible_task


class ResourceLock:
    """A lock that the task holding it can take again.

    A session and its mount and forward managers all take the lock of their session, and a
    session calls its managers while it holds the lock, so the lock is re-entrant. The task
    that took it owns it: a task that the owner starts, as `asyncio.gather` does, is another
    task and waits for the owner, so work started that way must not take the lock. Only a
    step of `concurrency.settled` shares the hold of the task that waits for it.

    The lock serializes the tasks of one event loop. It isn't safe to use from several
    threads.
    """

    def __init__(self) -> None:
        """Initialize an unheld lock."""
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None
        self._depth = 0

    async def __aenter__(self) -> None:
        """Take the lock."""
        await self.acquire()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Give up the hold taken on entry.

        Args:
            exc_type: The type of any exception raised in the context.
            exc: Any exception raised in the context.
            traceback: The traceback of any exception raised in the context.
        """
        self.release()

    async def acquire(self, timeout: float | None = None) -> None:
        """Take the lock, waiting while another task holds it.

        Args:
            timeout: The number of seconds to wait for the other task, or `None` to wait
                indefinitely.

        Raises:
            TimeoutError: If the other task still holds the lock when `timeout` elapses.
        """
        task = responsible_task()
        if self._owner is not task:
            if timeout is None:
                await self._lock.acquire()
            else:
                await self._acquire_within(timeout)
            self._owner = task
        self._depth += 1

    def release(self) -> None:
        """Give up one hold on the lock, freeing it with the last one.

        Raises:
            RuntimeError: If the current task doesn't hold the lock.
        """
        if self._owner is not responsible_task():
            msg = "The resource lock is not held by the current task"
            raise RuntimeError(msg)
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()

    async def _acquire_within(self, timeout: float) -> None:
        """Take the inner lock, or give up after a time.

        Not `asyncio.timeout`, which before Python 3.11.3 reports no timeout in a task that
        is being cancelled. The inner lock has no owner, so another task can take it here.

        Args:
            timeout: The number of seconds to wait.

        Raises:
            TimeoutError: If the lock is still held when `timeout` elapses.
        """
        taking = asyncio.ensure_future(self._lock.acquire())
        try:
            done, _ = await asyncio.wait([taking], timeout=timeout)
        except asyncio.CancelledError:
            self._give_back(taking)
            raise
        if not done:
            self._give_back(taking)
            raise TimeoutError

    def _give_back(self, taking: asyncio.Future[Any]) -> None:
        """Stop taking the inner lock, releasing it if it was taken after all.

        Args:
            taking: The task that takes the inner lock.
        """

        def release_if_taken(taken: asyncio.Future[Any]) -> None:
            if not taken.cancelled() and taken.exception() is None:
                self._lock.release()

        taking.cancel()
        taking.add_done_callback(release_if_taken)
