# SPDX-License-Identifier: Apache-2.0
import logging
from abc import abstractmethod
from collections.abc import Awaitable, Callable, Mapping

from diavlos.command import CommandResult, validate_command_scope
from diavlos.runtime.runtime import RuntimeStatus
from diavlos.session.job import JobHost
from diavlos.session.job_files import JobPaths, launch_line
from diavlos.session.spool import run_spooled, send_in_time
from diavlos.session_root import JOBS_DIRECTORY, session_root_path
from diavlos.transport import Transport

from .session import Session

logger = logging.getLogger(__name__)


class _ShellJobHost(JobHost):
    """The jobs of a session that has a shell: in its session root, started by that shell."""

    def __init__(
        self,
        transport: Transport,
        handle_id: str,
        send: Callable[[str], Awaitable[None]],
        is_alive: Callable[[], Awaitable[bool]],
    ) -> None:
        """Give access to the jobs of one session.

        Args:
            transport: The transport reaching the session host.
            handle_id: The unique handle identifier for the session.
            send: A callback handing one line of shell to the session's shell.
            is_alive: A check for whether the session can still answer.
        """
        self.root = session_root_path(handle_id)
        self.parent = self.root / JOBS_DIRECTORY
        self._transport = transport
        self._send = send
        self._is_alive = is_alive

    async def run(self, command: str) -> str:
        """Run a command on the session host; see `JobHost.run()`."""
        return await self._transport.run(command)

    async def launch(self, paths: JobPaths) -> None:
        """Have the session's shell start a job; see `JobHost.launch()`."""
        await send_in_time(
            self._send(launch_line(paths)), f"job {paths.directory.name}", self._is_alive
        )

    async def can_start(self, paths: JobPaths) -> bool:  # noqa: ARG002
        """Return whether the session's runtime exists; see `JobHost.can_start()`.

        A line can wait in the shell for as long as the command before it runs, so the age of the
        job doesn't matter.
        """
        return await self._is_alive()


class SpooledSession(Session):
    """A session whose shell takes a line of text and reports nothing back.

    `exec_cmd()` collects the exit code and output through the spool in `spool.py`; a
    backend supplies only how one line reaches its shell.
    """

    async def exec_cmd(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        """Run a command in the session's shell and wait for its exit code.

        The command's standard input is empty, because what the terminal receives next is the
        next command.

        Args:
            command: The command string to run.
            cwd: The absolute path of the directory to run the command in, in a subshell.
            env: The environment variables to set for the command, in a subshell.
            timeout: The number of seconds to wait for the command to finish, or `None` to wait
                indefinitely.

        Returns:
            The command's exit code and captured output.

        Raises:
            ValueError: If `cwd` isn't absolute, or `env` has an invalid variable name.
            SessionTimeoutError: If the command doesn't finish before `timeout` elapses. The command
                keeps running, unless the message says that it wasn't started because other work
                held the session, or that the session didn't take it.
            SessionExecutionError: If the session ends before reporting, or if the recorded exit
                code can't be read.
            SessionStateError: If the session isn't active, for example because it was terminated.
            TransportError: If the command can't be sent, or its result can't be read in full.
        """
        validate_command_scope(cwd, env)
        logger.debug("Running a command in session %r", self.handle_id)

        return await run_spooled(
            self.transport,
            self._send_line,
            handle_id=self.handle_id,
            command=command,
            cwd=cwd,
            env=env,
            timeout=timeout,
            is_alive=self._is_alive,
            setup_guard=self._while_active(timeout),
        )

    def _job_host(self) -> JobHost:
        """Return the jobs in the session root, which the session's shell starts.

        Returns:
            The access to the jobs.
        """
        return _ShellJobHost(self.transport, self.handle_id, self._send_line, self._is_alive)

    async def _deliver(self, command: str) -> None:
        """Hand a command to the session's shell, unless the session has ended.

        Args:
            command: The command to send.

        Raises:
            SessionExecutionError: If the session ends before it takes the command.
        """
        await send_in_time(self._send_line(command), f"the command: {command}", self._is_alive)

    async def _is_alive(self) -> bool:
        """Return whether the session's runtime can still answer."""
        return await self.runtime_status() is RuntimeStatus.PRESENT

    @abstractmethod
    async def _send_line(self, line: str) -> None:
        """Hand one line of shell to the session's shell.

        Args:
            line: The shell line to send.
        """
