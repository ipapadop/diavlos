# SPDX-License-Identifier: Apache-2.0
import logging
from abc import abstractmethod
from collections.abc import Awaitable, Callable, Mapping

from diavlos.command import CommandResult, validate_command_scope
from diavlos.exceptions import SessionExecutionError, SessionTimeoutError
from diavlos.runtime.runtime import RuntimeStatus
from diavlos.session.job import JobHost, JobStatus
from diavlos.session.job_files import JobPaths, launch_line
from diavlos.session.spool import (
    drop_command,
    is_spool_token,
    run_spooled,
    send_in_time,
    unreported_command,
)
from diavlos.session_root import JOBS_DIRECTORY, session_root_path
from diavlos.transport import Transport

from .session import INTERRUPT_TIMEOUT_SECONDS, Session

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
            self._send_command_line,
            handle_id=self.handle_id,
            command=command,
            cwd=cwd,
            env=env,
            timeout=timeout,
            is_alive=self._is_alive,
            setup_guard=self._while_active(timeout),
        )

    async def interrupt(self, *, timeout: float = INTERRUPT_TIMEOUT_SECONDS) -> None:
        """Stop the command that keeps the shell busy; see `Session.interrupt()`.

        A terminal also drops the lines that wait for the shell. Their `exec_cmd()` calls then
        raise `SessionExecutionError`, and their jobs are cancelled. A command that another task or
        process starts at the same moment can be dropped too, and its call then waits in vain.

        Args:
            timeout: The number of seconds to wait for the shell to become free.

        Raises:
            SessionTimeoutError: If the shell is still busy when `timeout` elapses.
            SessionExecutionError: If the backend can't interrupt its shell, or the session ended.
            SessionStateError: If the session isn't active.
            TransportError: If the session host can't be reached.
        """
        async with self._while_active(timeout):
            names = (await self.transport.run(unreported_command(self.handle_id))).split()
            pending = [
                job for job in await self.list_jobs() if await job.status() is JobStatus.PENDING
            ]
        await self._send_interrupt()
        try:
            # The shell takes this line only once it is free.
            await self.exec_cmd(":", timeout=timeout)
        except SessionTimeoutError:
            msg = f"The session's shell is still busy {timeout} seconds after the interrupt"
            raise SessionTimeoutError(msg) from None
        # The shell takes its lines in order, so what has not reported by now never will.
        if tokens := [name for name in names if is_spool_token(name)]:
            await self.transport.run(drop_command(self.handle_id, tokens))
        for job in pending:
            if await job.status() is JobStatus.PENDING:
                await job.cancel()
        logger.info("Session %r: interrupted its shell", self.handle_id)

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

    async def _send_command_line(self, line: str) -> None:
        """Hand the shell the line that runs one `exec_cmd()` command.

        Args:
            line: The shell line to send.
        """
        await self._send_line(line)

    async def _send_interrupt(self) -> None:
        """Interrupt the foreground command of the shell, and leave the shell running.

        Raises:
            SessionExecutionError: If the backend doesn't override this method.
        """
        msg = f"{type(self).__name__} can't interrupt its shell"
        raise SessionExecutionError(msg)

    @abstractmethod
    async def _send_line(self, line: str) -> None:
        """Hand one line of shell to the session's shell.

        Args:
            line: The shell line to send.
        """
