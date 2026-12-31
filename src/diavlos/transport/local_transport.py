# SPDX-License-Identifier: Apache-2.0
"""The transport that runs commands on the local machine."""

import asyncio
import os
import shutil
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from functools import partial
from pathlib import Path

from diavlos.command import Command
from diavlos.concurrency import call_in_thread, settled
from diavlos.exceptions import TransportError
from diavlos.symlinks import refuse_links_out

from .process import exit_code_of, run_process
from .transport import Transport


class _CopyStoppedError(Exception):
    """A copy was stopped between two files because its caller was cancelled."""


class LocalTransport(Transport):
    """Transport for executing commands locally."""

    async def run(self, command: str | Command) -> str:
        """Run a command locally and return its output.

        Args:
            command: The command to run.

        Returns:
            The standard output of the command.

        Raises:
            TransportError: If the command exits with a nonzero status, or can't be started.
        """
        try:
            result = await run_process(
                self._resolve(command),
                capture_output=True,
                check=True,
                # The shell isn't the command: killing it alone would leave the command.
                group=True,
            )
        except (subprocess.CalledProcessError, OSError) as e:
            reason = e.stderr if isinstance(e, subprocess.CalledProcessError) else e
            msg = f"Local command failed: {reason}"
            raise TransportError(msg, exit_code=exit_code_of(e)) from e
        else:
            return result.stdout

    async def interactive(self, command: str | Command) -> None:
        """Run a command interactively on the local machine.

        The command shares the terminal with its caller. A cancelled call therefore kills
        only the shell that runs it: a program that the shell started keeps the terminal
        until it ends. Start the last program of a compound command with `exec`, so that it
        takes the place of the shell.

        Args:
            command: The command to run.

        Raises:
            TransportError: If the command exits with a nonzero status, or can't be started.
        """
        try:
            # Not in a process group of its own, which wouldn't be in the foreground.
            await run_process(self._resolve(command), check=True)
        except (subprocess.CalledProcessError, OSError) as e:
            msg = f"Local interactive session failed: {e}"
            raise TransportError(msg, exit_code=exit_code_of(e)) from e

    async def push(self, local_path: str | os.PathLike[str], remote_path: str) -> None:
        """Push (copy) a file or directory locally.

        Args:
            local_path: The source path.
            remote_path: The destination path.

        Raises:
            TransportError: If the copy fails, or a symlink in the directory leads out of it.
        """
        await self._copy_in_thread(local_path, remote_path, "push")

    async def pull(self, remote_path: str, local_path: str | os.PathLike[str]) -> None:
        """Pull (copy) a file or directory locally.

        Args:
            remote_path: The source path.
            local_path: The destination path.

        Raises:
            TransportError: If the copy fails.
        """
        await self._copy_in_thread(remote_path, local_path, "pull")

    @classmethod
    async def _copy_in_thread(
        cls,
        source_path: str | os.PathLike[str],
        destination_path: str | os.PathLike[str],
        operation: str,
    ) -> None:
        """Copy without blocking the event loop.

        A cancelled copy stops after the file in progress, and the call waits for that file,
        so the copy never writes on after its caller has left.

        Args:
            source_path: The source path.
            destination_path: The destination path.
            operation: The operation name used in error messages.

        Raises:
            TransportError: If the copy fails.
        """
        stopped: list[bool] = []
        copying = asyncio.ensure_future(
            call_in_thread(partial(cls._copy, source_path, destination_path, operation, stopped))
        )
        try:
            await asyncio.wait([copying])
        except asyncio.CancelledError:
            stopped.append(True)
            with suppress(Exception):
                await settled(copying, grace=None)
            raise
        copying.result()

    @staticmethod
    def _copy(
        source_path: str | os.PathLike[str],
        destination_path: str | os.PathLike[str],
        operation: str,
        stopped: Sequence[bool] = (),
    ) -> None:
        """Copy a local file or directory and translate filesystem errors.

        Args:
            source_path: The source path.
            destination_path: The destination path.
            operation: The operation name used in error messages.
            stopped: A sequence that becomes non-empty when the copy should stop before its next
                file.

        Raises:
            TransportError: If the copy fails.
            _CopyStoppedError: If the copy was stopped.
        """

        def copy_file(source: str, destination: str) -> object:
            if stopped:
                # Not an OSError that `copytree` would collect before going on.
                raise _CopyStoppedError
            return shutil.copy2(source, destination)

        try:
            if operation == "push":
                refuse_links_out(source_path)
            if Path(source_path).is_dir():
                # Not `Path.resolve`, which raises a `RuntimeError` for a symlink loop.
                source = Path(os.path.realpath(source_path))
                if source in Path(os.path.realpath(destination_path)).parents:
                    # `copytree` would copy its own output without end.
                    msg = f"Local {operation} failed: {destination_path} is inside {source_path}"
                    raise TransportError(msg)
                shutil.copytree(
                    source_path, destination_path, dirs_exist_ok=True, copy_function=copy_file
                )
            else:
                shutil.copy2(source_path, destination_path)
        except OSError as exc:
            msg = f"Local {operation} failed: {exc}"
            raise TransportError(msg) from exc
