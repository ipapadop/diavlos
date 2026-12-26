# SPDX-License-Identifier: Apache-2.0
"""Reporting Docker SDK failures as Diavlos exceptions."""

from collections.abc import Generator
from contextlib import contextmanager

from diavlos.exceptions import DiavlosError


@contextmanager
def daemon_errors(error: type[DiavlosError], message: str) -> Generator[None]:
    """Report any failure of the Docker SDK calls in the block as a Diavlos exception.

    The SDK doesn't wrap a lost connection, which `requests` or paramiko raises, so
    catching its own exception types isn't enough.

    Args:
        error: The exception type to raise.
        message: The message of the exception.

    Raises:
        DiavlosError: If the block raises; an instance of `error`.
    """
    try:
        yield
    except Exception as exc:
        raise error(message) from exc
