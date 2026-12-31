# SPDX-License-Identifier: Apache-2.0
"""The base class of transports."""

import asyncio
import os
from abc import ABC, abstractmethod
from functools import cached_property

from diavlos.command import Command
from diavlos.exceptions import TransportError

MOST_WAITS = 4
"""Calls of one transport that wait on the host at once.

Each one keeps a session of a shared SSH connection open, and sshd allows 10 by default. It refuses
more, and each refused call then makes a connection of its own, which sshd limits too.
"""


class Transport(ABC):
    """Abstract base class for command transports."""

    @cached_property
    def wait_slots(self) -> asyncio.Semaphore:
        """The calls that may wait on the host at once; a caller that gets no slot polls instead."""
        return asyncio.Semaphore(MOST_WAITS)

    @staticmethod
    def _resolve(command: str | Command) -> str:
        """Resolve a command to its string representation.

        Args:
            command: A string or a `Command` object.

        Returns:
            The string representation of the command.
        """
        if isinstance(command, Command):
            return command.render()
        return command

    @abstractmethod
    async def run(self, command: str | Command) -> str:
        """Run a command and return its output.

        Bytes that can't be decoded are replaced with U+FFFD, so output that isn't text
        never raises.

        Args:
            command: The command to run.

        Returns:
            The standard output of the command.

        Raises:
            TransportError: If the command fails.
        """

    @abstractmethod
    async def interactive(self, command: str | Command) -> None:
        """Run a command interactively.

        Args:
            command: The command to run.

        Raises:
            TransportError: If the command fails.
        """

    @abstractmethod
    async def push(self, local_path: str | os.PathLike[str], remote_path: str) -> None:
        """Push a file or directory to the remote destination.

        Args:
            local_path: The local source path.
            remote_path: The remote destination path, taken literally.

        Raises:
            TransportError: If the transfer fails.
        """

    @abstractmethod
    async def pull(self, remote_path: str, local_path: str | os.PathLike[str]) -> None:
        """Pull a file or directory from the remote source.

        Args:
            remote_path: The remote source path, taken literally.
            local_path: The local destination path.

        Raises:
            TransportError: If the transfer fails.
        """

    def call_time_limit(self) -> float | None:
        """Return the time limit that `run()` sets for a command started now.

        A wait on the host ends before this limit. A transport that limits its commands overrides
        this method.

        Returns:
            The limit in seconds, or `None` if there is none.
        """
        return None

    def may_recover(self, failure: TransportError) -> bool:
        """Return whether a call of `run()` that failed could succeed if it is made again soon.

        A transport that can tell more about its failures overrides this method.

        Args:
            failure: The failure.

        Returns:
            `False` if the command itself failed; `True` if the connection may have.
        """
        return failure.exit_code is None

    async def close(self) -> None:  # noqa: B027 - most transports hold nothing
        """Release what the transport keeps open between calls.

        The default does nothing. The transport stays usable, and a later call opens again what it
        needs. Sessions aren't affected.

        Raises:
            TransportError: If something may still be open.
        """
