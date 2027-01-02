# SPDX-License-Identifier: Apache-2.0
"""The base class of sessions whose shell reads its commands from spooled files."""

import logging
from abc import abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from pathlib import PurePosixPath
from typing import Any

from diavlos.command import CommandResult, validate_command_scope, validate_output_limit
from diavlos.concurrency import map_bounded
from diavlos.exceptions import SessionExecutionError, SessionTimeoutError, TransportError
from diavlos.runtime.runtime import RuntimeStatus
from diavlos.session.job import Job, JobHost, JobStatus
from diavlos.session.job_files import JobPaths, launch_line, sessions_command
from diavlos.session.spool import (
    drop_command,
    is_token,
    run_spooled,
    send_in_time,
    session_ended,
    unreported_commands,
)
from diavlos.session_root import JOBS_DIRECTORY, recorded_session_root
from diavlos.transport import Transport

from .session import Session

logger = logging.getLogger(__name__)

_JOB_WORKERS = 8
"""Jobs that an interrupt inspects or cancels at once."""


async def _is_pending(job: Job) -> bool:
    """Return whether a job hasn't started. One that was removed meanwhile, or is broken, has."""
    try:
        return await job.status() is JobStatus.PENDING
    except SessionExecutionError:
        return False


async def _cancel_pending(job: Job) -> None:
    """Cancel a job that has still not started, unless it is removed meanwhile."""
    if await _is_pending(job):
        try:
            await job.cancel()
        except SessionExecutionError:
            # Anything else than a removed job is an error.
            if await _is_pending(job):
                raise


async def find_job_sessions(
    transport: Transport, handle_id: str, session_root: PurePosixPath
) -> list[int]:
    """Return the POSIX sessions in which the jobs of a session root still run.

    Args:
        transport: The transport reaching the session host.
        handle_id: The handle of the session.
        session_root: The session root, which holds the jobs.

    Returns:
        The session IDs.

    Raises:
        TransportError: If the jobs can't be inspected.
    """
    output = await transport.run(sessions_command(session_root / JOBS_DIRECTORY))
    found = [line.partition(" ")[::2] for line in output.splitlines()]
    if unknown := [job for kind, job in found if kind == "unknown" and is_token(job)]:
        logger.warning(
            "Session %r: can't tell whether these jobs still run: %s",
            handle_id,
            ", ".join(unknown),
        )
    return list(dict.fromkeys(int(sid) for kind, sid in found if kind == "session"))


class _SessionRootJobHost(JobHost):
    """Jobs whose files are in the session root."""

    def __init__(self, transport: Transport, session_root: PurePosixPath) -> None:
        """Give access to the jobs of one session.

        Args:
            transport: The transport reaching the session host.
            session_root: The session root, which holds the jobs.
        """
        self.root = session_root
        self.parent = self.root / JOBS_DIRECTORY
        self._transport = transport

    async def run(self, command: str) -> str:
        """Run a command on the session host; see `JobHost.run()`."""
        return await self._transport.run(command)


class _EndedJobHost(_SessionRootJobHost):
    """The jobs that a session left when its shell ended."""

    async def launch(self, paths: JobPaths) -> None:
        """Refuse to start a job, because no shell is left; see `JobHost.launch()`."""
        msg = f"Session ended before it took job {paths.directory.name}"
        raise SessionExecutionError(msg)

    async def can_start(self, paths: JobPaths) -> bool:  # noqa: ARG002
        """Return `False`, because no shell is left; see `JobHost.can_start()`."""
        return False


class _ShellJobHost(_SessionRootJobHost):
    """The jobs of a session that has a shell, which starts them."""

    def __init__(
        self,
        transport: Transport,
        session_root: PurePosixPath,
        send: Callable[[str], Awaitable[None]],
        is_alive: Callable[[], Awaitable[bool]],
    ) -> None:
        """Give access to the jobs of one session.

        Args:
            transport: The transport reaching the session host.
            session_root: The session root, which holds the jobs.
            send: A callback handing one line of shell to the session's shell.
            is_alive: A check for whether the session can still answer.
        """
        super().__init__(transport, session_root)
        self._send = send
        self._is_alive = is_alive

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

    `run()` collects the exit code and output through the spool in `spool.py`; a
    backend supplies only how one line reaches its shell.
    """

    @classmethod
    def record_job_host(cls, data: dict[str, Any], transport: Transport) -> JobHost | None:
        """Return access to the jobs that an ended session left; see `Session.record_job_host()`.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the session host.

        Returns:
            The access.

        Raises:
            SessionSetupError: If the record doesn't name a valid session root.
        """
        return _EndedJobHost(transport, recorded_session_root(data, data["handle_id"]))

    @classmethod
    async def _find_job_sessions(cls, data: dict[str, Any], transport: Transport) -> list[int]:
        """Return the POSIX sessions in which jobs still run; see `Session._find_job_sessions()`.

        The shell starts its jobs in its own POSIX session.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the session host.

        Returns:
            The session IDs.

        Raises:
            SessionSetupError: If the record doesn't name a valid session root.
            TransportError: If the jobs can't be inspected.
        """
        handle_id = data["handle_id"]
        root = recorded_session_root(data, handle_id)
        return await find_job_sessions(transport, handle_id, root)

    async def send_command(self, command: str) -> str:
        """Type a command into the session's shell, without waiting for it to finish.

        Args:
            command: The command string to send.

        Returns:
            A confirmation that the command was sent.

        Raises:
            SessionExecutionError: If the session ends before it takes the command.
            TransportError: If the command can't be sent.
        """
        logger.debug("Sending a command to session %r", self.handle_id)
        await self._deliver(command)
        return f"Command sent to {self.session_type} session {self.handle_id!r}"

    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        max_output_bytes: int | None = None,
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
            max_output_bytes: The most bytes of each output stream to return, or `None` for all. Of
                a longer one, the result has the end, and its full size.

        Returns:
            The command's exit code and captured output.

        Raises:
            ValueError: If `cwd` isn't absolute, `env` has an invalid variable name, or
                `max_output_bytes` is negative.
            SessionTimeoutError: If the command doesn't finish before `timeout` elapses. The command
                keeps running, unless the message says that it wasn't started because other work
                held the session, or that the session didn't take it.
            SessionExecutionError: If the session ends before reporting, or if the recorded exit
                code can't be read.
            SessionStateError: If the session isn't active, for example because it was terminated.
            TransportError: If the command can't be sent, or its result can't be read in full.
        """
        validate_command_scope(cwd, env)
        validate_output_limit(max_output_bytes, "max_output_bytes")
        logger.debug("Running a command in session %r", self.handle_id)

        return await run_spooled(
            self.transport,
            self._send_command_line,
            session_root=self.session_root,
            command=command,
            cwd=cwd,
            env=env,
            timeout=timeout,
            max_output_bytes=max_output_bytes,
            is_alive=self._is_alive,
            setup_guard=self._while_active(timeout),
            line_command=self._line_command,
        )

    async def interrupt(self, *, timeout: float = Session.DEFAULT_INTERRUPT_TIMEOUT) -> None:
        """Stop the command that keeps the shell busy; see `Session.interrupt()`.

        A terminal also drops the lines that wait for the shell. Their `run()` calls then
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
            unreported = await unreported_commands(self.transport, self.session_root)
            jobs = await self.list_jobs()
            waiting = await map_bounded(_JOB_WORKERS, _is_pending, jobs)
        pending = [job for job, waits in zip(jobs, waiting, strict=True) if waits]
        try:
            await self._send_interrupt()
        except TransportError as exc:
            if await session_ended(exc, self._is_alive):
                msg = "Session ended before its shell was interrupted"
                raise SessionExecutionError(msg) from exc
            raise
        try:
            # The shell takes its lines in order, and this one only once it is free. What hasn't
            # reported by then never will. The shell itself marks it, so that a lost connection
            # can't leave the waits for it without an end.
            drop = drop_command(self.session_root, unreported)
            (await self.run(drop, timeout=timeout)).check()
        except SessionTimeoutError:
            msg = f"The session's shell is still busy {timeout} seconds after the interrupt"
            raise SessionTimeoutError(msg) from None
        await map_bounded(_JOB_WORKERS, _cancel_pending, pending)
        logger.info("Session %r: interrupted its shell", self.handle_id)

    def _job_host(self) -> JobHost:
        """Return the jobs in the session root, which the session's shell starts.

        Returns:
            The access to the jobs.
        """
        return _ShellJobHost(self.transport, self.session_root, self._send_line, self._is_alive)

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

    def _line_command(self, line: str) -> str | None:  # noqa: ARG002
        """Render the host command that hands one line to the shell, if that never blocks.

        `run()` then sends the line in the call that writes the command, and doesn't call
        `_send_command_line()` or `_send_line()`.

        Args:
            line: The shell line to send.

        Returns:
            The command, or `None` if the line must be sent on its own.
        """
        return None

    async def _send_command_line(self, line: str) -> None:
        """Hand the shell the line that runs one `run()` command.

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
