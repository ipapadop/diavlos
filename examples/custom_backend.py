# SPDX-License-Identifier: Apache-2.0
"""A custom backend: a shell that reads its commands from a FIFO.

`docs/custom-backends.md` explains each part. The backend needs only POSIX tools and
`pgrep`, and `timeout` and `/proc` on Linux, so this example runs on the local machine.
"""

import asyncio
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Any, Self

from diavlos import (
    Diavlos,
    DiavlosError,
    ResourceState,
    SessionExecutionError,
    SessionFactory,
    SessionRegistry,
    SessionSetupError,
    register_session,
)
from diavlos.command import enter_directory
from diavlos.host_fallbacks import timeout_fallback
from diavlos.mount import ResolvedMount
from diavlos.private_directory import owned_root_command, private_directory_command
from diavlos.registry import OwnedResource, SessionResourceData
from diavlos.runtime import Runtime, RuntimeStatus
from diavlos.session import SpooledSession, create_session
from diavlos.session_root import session_root_path
from diavlos.transport import LocalTransport, Transport

SESSION_TYPE = "fifo-shell"


class FifoShellData(SessionResourceData, total=True):
    """Registry data for a FIFO shell session."""

    handle_id: str
    host: str | None


class FifoShellRuntime(Runtime):
    """Runtime that starts, inspects, and releases the shell of one session.

    The shell runs `tail -f <fifo> | sh`. The `tail` process is the runtime: the FIFO path
    holds the handle, so no other process of this user has that command line.
    """

    session_type = SESSION_TYPE
    locator_key = "fifo"
    label = "FIFO shell runtime"
    executable = "sh"
    tail_executable = "tail"
    _stop_polls = 50
    send_seconds = 5
    """Seconds that a write to the FIFO can take before it fails."""

    def __init__(
        self,
        transport: Transport,
        registry: SessionRegistry,
        *,
        host: str | None = None,
        workspace: str = ".",
    ) -> None:
        """Initialize the runtime for one session.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            host: The host string, such as `user@address`, or `None` for the local machine.
            workspace: The directory the shell starts in. It isn't recorded, because only the
                creation needs it.
        """
        super().__init__(transport, registry)
        self.host = host
        self.workspace = workspace
        self._fifo = ""

    @classmethod
    def fifo_path(cls, handle_id: str) -> PurePosixPath:
        """Return the FIFO of a session, which is derived from its handle alone.

        Args:
            handle_id: The unique handle identifier for the session.

        Returns:
            `<session root>/fifo-shell/fifo`.
        """
        return session_root_path(handle_id) / SESSION_TYPE / "fifo"

    @property
    def locator(self) -> str:
        """The FIFO this creation intends to own, once `plan` has named the handle.

        Returns:
            The FIFO path.
        """
        return self._fifo

    def plan(self, handle_id: str) -> dict[str, Any]:
        """Return the provisional record for a new session.

        Args:
            handle_id: The preallocated session handle.

        Returns:
            The session data matching `FifoShellData`, with the runtime planned.
        """
        self._fifo = str(self.fifo_path(handle_id))
        return {
            "handle_id": handle_id,
            "host": self.host,
            "runtime": OwnedResource(self._fifo, ResourceState.PLANNED).to_dict(self.locator_key),
        }

    async def acquire(
        self,
        handle_id: str,
        mounts: Sequence[ResolvedMount],
    ) -> str:
        """Create the FIFO in the session root, then start the shell.

        Args:
            handle_id: The owning session handle, already recorded as acquiring.
            mounts: The mounts already made at their targets; the shell binds nothing.

        Returns:
            The FIFO path.
        """
        fifo = shlex.quote(self._fifo)
        tail = shlex.quote(self.tail_executable)
        shell = shlex.quote(self.executable)
        pipeline = shlex.quote(f"{tail} -f {fifo} | {shell}")
        # The directory is made only in a session root that is private to this user, so no
        # other user can make the FIFO first.
        directory = private_directory_command(PurePosixPath(self._fifo).parent)
        await self.transport.run(f"{directory} && mkfifo -m 600 -- {fifo}")
        # A second command, because the first one sets a umask that the shell must not get.
        await self.transport.run(
            f"{enter_directory(self.workspace)} || exit 1; "
            f"nohup {shell} -c {pipeline} </dev/null >/dev/null 2>&1 & "
            # Return only once `probe` finds the runtime.
            f"polls=0; until {self._pgrep(self._fifo)}; do "
            f'if [ "$polls" -ge {self._stop_polls} ]; then exit 1; fi; '
            "polls=$((polls + 1)); sleep 0.1; done"
        )
        return self._fifo

    @classmethod
    def recorded_locator(cls, data: dict[str, Any]) -> str:
        """Return the FIFO derived from the handle, whatever the record says.

        Args:
            data: The session data from the registry record.

        Returns:
            The FIFO path.
        """
        return str(cls.fifo_path(data["handle_id"]))

    @classmethod
    async def probe(cls, connection: Transport, locator: str) -> RuntimeStatus:
        """Report whether the `tail` process of one FIFO runs.

        Args:
            connection: The transport reaching the destination host.
            locator: The FIFO path.

        Returns:
            The observed runtime status.
        """
        # The lookup exits with 0 for a match and 1 for none; any other status is a failure.
        found = await connection.run(
            f"{cls._pgrep(locator)}; rc=$?; "
            'if [ "$rc" -gt 1 ]; then exit "$rc"; fi; printf %s "$rc"'
        )
        return RuntimeStatus.PRESENT if found.strip() == "0" else RuntimeStatus.ABSENT

    @classmethod
    async def kill(
        cls,
        connection: Transport,
        locator: str,
        *,
        stop_timeout: int | None = None,
    ) -> None:
        """Stop the `tail` process of one FIFO, and wait until it has exited.

        The shell then reads the end of its input and exits after the command it runs.

        Args:
            connection: The transport reaching the destination host.
            locator: The FIFO path.
            stop_timeout: Not used; the process gets about five seconds.
        """
        pattern = cls._pattern(locator)
        await connection.run(
            f"{cls.signal_command(pattern, 'TERM')}; polls=0; "
            f"while :; do {cls._pgrep(locator)}; rc=$?; "
            # Only status 1 means that the process is gone.
            'if [ "$rc" -eq 1 ]; then exit 0; elif [ "$rc" -ne 0 ]; then exit "$rc"; fi; '
            f'if [ "$polls" -ge {cls._stop_polls} ]; then exit 1; fi; '
            f'if [ "$polls" -eq {cls._stop_polls // 2} ]; then '
            f"{cls.signal_command(pattern, 'KILL')}; fi; "
            "polls=$((polls + 1)); sleep 0.1; done"
        )

    @classmethod
    async def release(
        cls, transport: Transport, registry: SessionRegistry, handle_id: str, data: dict[str, Any]
    ) -> None:
        """Stop the shell, then remove the FIFO and its directory.

        The base class stops the runtime that the record names, and only if the record says
        that the session may own it. A record that names another FIFO is refused first, so
        that it can't stop the shell of another session. The files are removed on every
        call, because removing absent files does nothing. A session root that isn't a
        directory of this user holds nothing of the session, so it is left alone.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            handle_id: The owning session handle.
            data: The session data from the registry record.

        Raises:
            SessionSetupError: If the record names a FIFO other than the one derived from
                the handle.
        """
        fifo = cls.fifo_path(handle_id)
        runtime = data.get("runtime")
        if runtime is not None and runtime.get(cls.locator_key) != str(fifo):
            msg = f"The record of session {handle_id!r} does not name its own FIFO, {str(fifo)!r}"
            raise SessionSetupError(msg)
        await super().release(transport, registry, handle_id, data)
        directory = shlex.quote(str(fifo.parent))
        await transport.run(
            owned_root_command(
                session_root_path(handle_id),
                f"rm -f -- {shlex.quote(str(fifo))} && "
                f"{{ [ ! -d {directory} ] || rmdir -- {directory}; }}",
            )
        )

    @classmethod
    def _pattern(cls, fifo: str) -> str:
        """Build the pattern that matches the `tail` process of one FIFO.

        Args:
            fifo: The FIFO path.

        Returns:
            An extended regular expression. Its first character is in brackets, so that it doesn't
            match the shell that carries the pattern in its own command line.
        """
        name = PurePosixPath(cls.tail_executable).name
        return rf"[{re.escape(name[:1])}]{re.escape(name[1:])} -f {re.escape(fifo)}$"

    @classmethod
    def _pgrep(cls, fifo: str) -> str:
        """Build the command that looks for the `tail` process of one FIFO.

        Args:
            fifo: The FIFO path.

        Returns:
            A command that exits with 0 if the process runs, 1 if it doesn't, and any other status
            if the lookup failed.
        """
        return f"{cls.own_processes_command(cls._pattern(fifo))} >/dev/null"


@register_session(SESSION_TYPE)
class FifoShellSession(SpooledSession):
    """A Diavlos session backed by a shell that reads its commands from a FIFO."""

    registry_schema = FifoShellData
    runtime_class = FifoShellRuntime

    @classmethod
    async def from_registry_data(
        cls, data: dict[str, Any], transport: Transport, registry: SessionRegistry
    ) -> Self:
        """Reconstruct a session from its registry record.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.
            registry: The registry holding the record.

        Returns:
            The session.
        """
        session = cls(
            transport, handle_id=data["handle_id"], host=data.get("host"), registry=registry
        )
        await session._reconcile_resources()
        return session

    @classmethod
    async def create(
        cls,
        transport: Transport,
        registry: SessionRegistry,
        *,
        host: str | None = None,
        workspace: str = ".",
    ) -> Self:
        """Create a session and start its shell.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry that stores the session record.
            host: The host string, such as `user@address`, or `None` for the local machine.
            workspace: The directory the shell starts in.

        Returns:
            The new session.
        """
        runtime = cls.runtime_class(transport, registry, host=host, workspace=workspace)
        handle_id = await create_session(runtime)
        return cls(transport, handle_id=handle_id, host=host, registry=registry)

    def runtime_data(self) -> dict[str, Any]:
        """Return what locates the runtime when the record is gone.

        Returns:
            The handle, which the FIFO path is derived from.
        """
        return {"handle_id": self.handle_id}

    async def run_cmd(self, command: str) -> str:
        """Send a command to the shell without waiting for it to finish.

        Args:
            command: The command to send.

        Returns:
            A confirmation message.
        """
        await self._send_line(command)
        return "Command sent to the FIFO shell"

    async def capture_output(
        self,
        *,
        lines: int = SpooledSession.DEFAULT_CAPTURE_LINES,
    ) -> str:
        """Refuse, because the shell keeps no output.

        Args:
            lines: The maximum number of trailing lines to return.

        Raises:
            SessionExecutionError: Always.
        """
        msg = "A FIFO shell keeps no output; use exec_cmd() to read the output of a command"
        raise SessionExecutionError(msg)

    async def interactive_shell(self) -> None:
        """Refuse, because the shell has no terminal.

        Raises:
            SessionExecutionError: Always.
        """
        msg = "A FIFO shell has no terminal to attach to"
        raise SessionExecutionError(msg)

    async def _send_line(self, line: str) -> None:
        """Write one line of shell into the FIFO.

        A write to a FIFO waits until a process reads from it. If the shell is gone, nothing
        reads, so the write gets a time limit.

        Args:
            line: The shell line to send.

        Raises:
            TransportError: If the line can't be written in `send_seconds`.
        """
        runtime = FifoShellRuntime
        fifo = shlex.quote(str(runtime.fifo_path(self.handle_id)))
        write = shlex.quote(f"printf '%s\\n' {shlex.quote(line)} >> {fifo}")
        await self.transport.run(
            f"{timeout_fallback(runtime.timeout_executable)}"
            f"{shlex.quote(runtime.timeout_executable)} {runtime.send_seconds} "
            f"{shlex.quote(runtime.executable)} -c {write}"
        )


async def main() -> None:
    """Run a FIFO shell session on the local machine."""
    transport = LocalTransport()
    factory = SessionFactory()
    diavlos = Diavlos(transport, factory)

    try:
        print("--- Step 1: Creating a session of the custom type ---")
        session = await diavlos.create_session(SESSION_TYPE)
        try:
            print(f"Session ready. Handle: {session.handle_id}")

            print("\n--- Step 2: Running a command and reading its result ---")
            result = await session.exec_cmd('greeting=hello; echo "$greeting from $$"', timeout=30)
            print(f"Exit code {result.exit_code}: {result.stdout.strip()}")

            print("\n--- Step 3: Reconnecting from the registry record ---")
            reconnected = await Diavlos(transport, factory, registry=diavlos.registry).get_session(
                session.handle_id
            )
            if reconnected is not None:
                # The shell keeps its state between commands and between entry points.
                kept = await reconnected.exec_cmd('echo "$greeting again"', timeout=30)
                print(f"Reconnected to a {type(reconnected).__name__}: {kept.stdout.strip()}")
        finally:
            await session.terminate()
            print("\n--- Step 4: Terminated the session ---")
    except DiavlosError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
