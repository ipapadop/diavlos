# SPDX-License-Identifier: Apache-2.0
"""Ends a session together with a block of code."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TypeVar

from .session import Session

SessionT = TypeVar("SessionT", bound=Session)


@asynccontextmanager
async def terminating(session: SessionT) -> AsyncGenerator[SessionT]:
    """Terminate a session at the end of an `async with` block.

    It is terminated after an error or a cancellation too.

    `with session:` is different: it closes only the connections of the object, and the session
    keeps running.

    Args:
        session: The session, which already exists.

    Yields:
        The same session.

    Raises:
        SessionCleanupError: If a resource of the session can't be released. See
            `Session.terminate()`. An error of the block is then its `__context__`.
    """
    try:
        yield session
    finally:
        await session.terminate()
