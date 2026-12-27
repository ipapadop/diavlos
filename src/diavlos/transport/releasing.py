# SPDX-License-Identifier: Apache-2.0
"""Telling a transport that its commands release something, so that it limits their time.

A command that a caller asked for may take as long as it needs, and only the caller can tell
how long that is. A release runs short commands, also while a cancelled or failed call waits
for it, so on a host that stopped answering it must fail and keep its record for a retry.
"""

from collections.abc import Awaitable
from contextvars import ContextVar
from typing import TypeVar

_T = TypeVar("_T")

_extra_seconds: ContextVar[float | None] = ContextVar("diavlos_releasing", default=None)


async def releasing(release: Awaitable[_T], extra: float = 0) -> _T:
    """Await a release whose commands a transport is to limit.

    The tasks that it starts are part of it.

    Args:
        release: The awaitable to wait for.
        extra: The number of seconds that one of its commands may wait on purpose, such as a stop
            timeout.

    Returns:
        The result of the awaitable.
    """
    token = _extra_seconds.set(max(extra, _extra_seconds.get() or 0))
    try:
        return await release
    finally:
        _extra_seconds.reset(token)


def release_time_limit(seconds: float | None) -> float | None:
    """Return the time limit for a command that is run now.

    Args:
        seconds: The limit of a command that releases something, or `None` for no limit.

    Returns:
        The limit in seconds, longer by what the release may wait on purpose; `None` if there is no
        limit or nothing is being released.
    """
    extra = _extra_seconds.get()
    return None if extra is None or seconds is None else seconds + extra
