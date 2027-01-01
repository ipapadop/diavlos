# SPDX-License-Identifier: Apache-2.0
"""A command that runs in the background of a session and outlives its caller."""

import asyncio
import base64
import codecs
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Literal

from diavlos.command import (
    CommandResult,
    limited_result,
    skip_cut_character,
    validate_output_limit,
)
from diavlos.concurrency import map_bounded, settled, within
from diavlos.exceptions import (
    SessionExecutionError,
    SessionStateError,
    SessionTimeoutError,
    TransportError,
)
from diavlos.session.job_files import (
    ABSENT,
    REFUSED,
    JobPaths,
    cancel_command,
    find_command,
    list_command,
    probe_command,
    read_command,
    remove_command,
    validate_job_id,
)
from diavlos.session.spool import call_limit, is_token
from diavlos.transport.releasing import releasing

logger = logging.getLogger(__name__)

READ_LIMIT_BYTES = 1024 * 1024
"""Largest part of an output file that one command reads.

Module scope because the tests patch it to split a character.
"""

CANCEL_GRACE_SECONDS = 2
"""Seconds that the processes of a cancelled job have to exit on `SIGTERM`."""

_MIN_POLL_SECONDS = 0.05
_MAX_POLL_SECONDS = 1.0

StreamName = Literal["stdout", "stderr"]


class JobStatus(StrEnum):
    """What is known about a job.

    Attributes:
        PENDING: The session's shell hasn't started it, because it runs a foreground command.
        RUNNING: Its process exists.
        FINISHED: It recorded an exit code.
        CANCELLED: It was cancelled, and recorded no exit code.
        LOST: It ended and recorded no exit code, for example because something killed it, or it
            can no longer start.
    """

    PENDING = "pending"
    RUNNING = "running"
    FINISHED = "finished"
    CANCELLED = "cancelled"
    LOST = "lost"


@dataclass(frozen=True, slots=True)
class JobOutput:
    """A part of what a job wrote.

    Attributes:
        stream: The stream that the job wrote it to: `stdout` or `stderr`.
        text: The text.
    """

    stream: StreamName
    text: str


class JobHost(ABC):
    """Where the jobs of one session keep their files, and how the session starts one.

    Attributes:
        parent: The directory that holds the directory of each job.
        root: The fixed root that must be private before a job is written.
    """

    parent: PurePosixPath
    root: PurePosixPath

    @abstractmethod
    async def run(self, command: str) -> str:
        """Run a command where the files of the jobs are.

        Args:
            command: The shell command.

        Returns:
            The standard output of the command.

        Raises:
            SessionExecutionError: If a backend that runs the command in the session can't, or the
                command fails.
            TransportError: If the command fails on the session host.
        """

    @abstractmethod
    async def launch(self, paths: JobPaths) -> None:
        """Start a job whose files are written, without waiting for it.

        Args:
            paths: The files of the job.

        Raises:
            SessionExecutionError: If the backend can't start the job, or the session ended before
                it took the job.
            TransportError: If the job can't be handed to the shell of the session.
        """

    @abstractmethod
    async def can_start(self, paths: JobPaths) -> bool:
        """Return whether a job that hasn't started can still do so.

        Args:
            paths: The files of the job.

        Returns:
            `False` if the job is lost, for example because the session ended.
        """


@dataclass(frozen=True, slots=True)
class _Probe:
    """One look at a job.

    Attributes:
        status: The status of the job.
        exit_code: The exit code as recorded, or `-`.
        sizes: The number of bytes in each output file.
    """

    status: JobStatus
    exit_code: str
    sizes: dict[StreamName, int]

    @property
    def ended(self) -> bool:
        """Whether the job can't run or write any more."""
        return self.status not in {JobStatus.PENDING, JobStatus.RUNNING}


class Job:
    """A command that runs in the background of a session.

    The state is in files inside the session, so any process that rebuilds the session can use the
    job. Reading a job changes nothing: its output stays until `remove()` or the end of the
    session.

    Attributes:
        id: The ID to pass to `Session.get_job()`.
        command: The command.
        paths: The files of the job.
    """

    def __init__(self, host: JobHost, job_id: str, command: str) -> None:
        """Name a job; use `Session.start_job()` to start one.

        Args:
            host: The access to the session of the job.
            job_id: The ID of the job.
            command: The command.

        Raises:
            ValueError: If the ID isn't valid.
        """
        self.id = validate_job_id(job_id)
        self.command = command
        self.paths = JobPaths(host.parent / job_id, host.root)
        self._host = host

    async def status(self) -> JobStatus:
        """Return the status of the job.

        Returns:
            The status.

        Raises:
            SessionExecutionError: If the files of the job no longer exist.
            TransportError: If the session host can't be reached.
        """
        return (await self._probe()).status

    async def stream(
        self, *, follow: bool = True, tail_bytes: int | None = None
    ) -> AsyncGenerator[JobOutput]:
        """Yield what the job wrote.

        The order of the two streams relative to each other isn't kept.

        Args:
            follow: If `True`, also yields what the job writes from now on, and ends with the job.
                If `False`, ends once the present output was read.
            tail_bytes: The most bytes of the present output of each stream to yield, from its end,
                or `None` to start at the beginning. It doesn't limit what the job writes later.

        Yields:
            Each part of the output. Bytes that aren't UTF-8 are replaced.

        Raises:
            ValueError: If `tail_bytes` is negative.
            SessionExecutionError: If the files of the job no longer exist.
            TransportError: If the session host can't be reached.
        """
        validate_output_limit(tail_bytes, "tail_bytes")
        probe = await self._probe()
        readers = self._readers(probe.sizes, tail_bytes)
        interval = _MIN_POLL_SECONDS
        while True:
            last = probe.ended or not follow
            wrote = False
            for reader in readers:
                while reader.offset < probe.sizes[reader.name]:
                    wrote = True
                    if text := reader.decode(await self._read(reader, probe.sizes[reader.name])):
                        yield JobOutput(reader.name, text)
                if last and (text := reader.finish()):
                    yield JobOutput(reader.name, text)
            if last:
                return
            interval = _MIN_POLL_SECONDS if wrote else min(interval * 2, _MAX_POLL_SECONDS)
            await asyncio.sleep(interval)
            probe = await self._probe()

    async def wait(
        self, timeout: float | None = None, *, max_output_bytes: int | None = None
    ) -> CommandResult:
        """Wait for the job to end and return its result, as often as it is called.

        Args:
            timeout: The number of seconds to wait for the job to end, or `None` to wait
                indefinitely. Reading the output of a job that has ended isn't limited.
            max_output_bytes: The most bytes of each output stream to read and return, or `None` for
                all. Of a longer one, the result has the end, and its full size. The job keeps all.

        Returns:
            The exit code and the output of the command.

        Raises:
            ValueError: If `max_output_bytes` is negative.
            SessionTimeoutError: If the job doesn't end before `timeout` elapses. It keeps running.
            SessionExecutionError: If the job was cancelled or lost, if its files no longer exist,
                or if its exit code can't be read. For a cancelled or lost job, `stream()` still
                yields the output.
            TransportError: If the session host can't be reached.
        """
        validate_output_limit(max_output_bytes, "max_output_bytes")
        deadline = None if timeout is None else time.monotonic() + timeout
        interval = _MIN_POLL_SECONDS
        late = SessionTimeoutError(f"Job {self.id} did not end within {timeout} seconds")
        while True:
            try:
                probe = await within(self._probe(), call_limit(deadline))
            except TimeoutError:
                raise late from None
            if probe.ended:
                break
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise late
            await asyncio.sleep(interval if remaining is None else min(interval, remaining))
            interval = min(interval * 2, _MAX_POLL_SECONDS)
        if probe.status is JobStatus.CANCELLED:
            msg = f"Job {self.id} was cancelled"
            raise SessionExecutionError(msg)
        if probe.status is JobStatus.LOST:
            msg = f"Job {self.id} ended without an exit code; whether it completed is unknown"
            raise SessionExecutionError(msg)
        try:
            exit_code = int(probe.exit_code)
        except ValueError as exc:
            msg = f"Job {self.id} recorded an unreadable exit code {probe.exit_code!r}"
            raise SessionExecutionError(msg) from exc
        sizes = probe.sizes

        async def read_all(reader: _Reader) -> str:
            parts: list[str] = []
            while reader.offset < (end := sizes[reader.name]):
                parts.append(reader.decode(await self._read(reader, end)))
            return "".join([*parts, reader.finish()])

        stdout, stderr = await map_bounded(2, read_all, self._readers(sizes, max_output_bytes))
        return limited_result(
            self.command,
            exit_code,
            stdout,
            stderr,
            sizes=(sizes["stdout"], sizes["stderr"]),
            limit=max_output_bytes,
        )

    async def cancel(self) -> None:
        """End the processes of the job, or keep it from starting.

        The processes get `SIGTERM`, then `SIGKILL` after at least two seconds. A job that has
        ended keeps its result. A process that left both the process group of the job and its
        parent, as a daemon does, keeps running.

        Raises:
            SessionExecutionError: If the files of the job no longer exist, or if the session's
                shell gave the job no process group of its own. Nothing is signalled then.
            TransportError: If a process survives, or the session host can't be reached.
        """
        cancel = self._host.run(cancel_command(self.paths, CANCEL_GRACE_SECONDS))
        # A cancelled call would otherwise leave the processes without their `SIGKILL`.
        output = await settled(releasing(cancel, CANCEL_GRACE_SECONDS))
        if output.strip() == ABSENT:
            raise self._files_are_gone()
        if output.strip() == REFUSED:
            msg = (
                f"Job {self.id} can't be cancelled: it shares the process group of the session's "
                "shell, so a signal would end the session"
            )
            raise SessionExecutionError(msg)
        logger.info("Cancelled job %s", self.id)

    async def remove(self) -> None:
        """Delete the files of the job, with its output and exit code.

        Raises:
            SessionStateError: If the job is pending or running.
            SessionExecutionError: If the files of the job no longer exist.
            TransportError: If the files can't be deleted.
        """
        probe = await self._probe()
        if not probe.ended:
            msg = f"Job {self.id} is {probe.status}; cancel it before you remove it"
            raise SessionStateError(msg)
        await self._host.run(remove_command(self.paths))

    async def _probe(self) -> _Probe:
        """Look at the job once.

        Returns:
            The status, the exit code, and the output sizes of the job.

        Raises:
            SessionExecutionError: If the files of the job no longer exist, or if the file of the
                exit code holds more than one word.
        """
        output = await self._host.run(probe_command(self.paths))
        if output.strip() == ABSENT:
            raise self._files_are_gone()
        try:
            state, cancelled, exit_code, stdout, stderr = output.split()
        except ValueError:
            # Code in the session can write the file.
            msg = f"Job {self.id} recorded an unreadable state"
            raise SessionExecutionError(msg) from None
        if exit_code != "-":
            status = JobStatus.FINISHED
        elif state == "alive":
            status = JobStatus.RUNNING
        elif cancelled == "1":
            status = JobStatus.CANCELLED
        elif state == "pending" and await self._host.can_start(self.paths):
            status = JobStatus.PENDING
        else:
            status = JobStatus.LOST
        return _Probe(status, exit_code, {"stdout": int(stdout), "stderr": int(stderr)})

    def _files_are_gone(self) -> SessionExecutionError:
        """Return the error for a job whose files are gone or were changed."""
        return SessionExecutionError(f"The files of job {self.id} no longer exist or can't be used")

    def _readers(self, sizes: dict[StreamName, int], tail: int | None) -> list["_Reader"]:
        """Return a reader of each output file.

        Args:
            sizes: The number of bytes in each file.
            tail: The number of bytes before the end to start at, or `None` for the start of the
                file.

        Returns:
            The readers.
        """
        files: list[tuple[StreamName, str]] = [
            ("stdout", self.paths.stdout),
            ("stderr", self.paths.stderr),
        ]
        return [
            _Reader(name, path, 0 if tail is None else max(sizes[name] - tail, 0))
            for name, path in files
        ]

    async def _read(self, reader: "_Reader", end: int) -> bytes:
        """Read the next part of an output file.

        Args:
            reader: The position in the file.
            end: The offset to stop at, because a process that the job left behind can still write.

        Returns:
            The bytes, at least one.

        Raises:
            SessionExecutionError: If the file no longer exists or became shorter.
        """
        limit = min(READ_LIMIT_BYTES, end - reader.offset)
        try:
            output = await self._host.run(read_command(reader.path, reader.offset, limit))
        except (SessionExecutionError, TransportError):
            await self._probe()  # says so if the files are gone
            raise
        data = base64.b64decode(output)
        if not data:
            msg = f"The output of job {self.id} became shorter while it was read"
            raise SessionExecutionError(msg)
        return data


class _Reader:
    """The position in one output file, and the bytes of a character that a read cut.

    Attributes:
        name: The stream that the file holds.
        path: The file.
        offset: The position of the next byte to read.
    """

    def __init__(self, name: StreamName, path: str, offset: int) -> None:
        """Start at any byte of a file.

        Args:
            name: The stream that the file holds.
            path: The file.
            offset: The number of bytes to skip.
        """
        self.name: StreamName = name
        self.path = path
        self.offset = offset
        self._cut = 3 if offset else 0  # the most bytes left of a character that the start cuts
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def decode(self, data: bytes) -> str:
        """Advance over some bytes and return the characters that they complete.

        Args:
            data: The bytes at the current position.

        Returns:
            The text, which can be empty.
        """
        self.offset += len(data)
        if self._cut:
            skip = min(skip_cut_character(data), self._cut)
            # A short read can hold only a part of the character.
            self._cut = self._cut - skip if skip == len(data) else 0
            data = data[skip:]
        return self._decoder.decode(data)

    def finish(self) -> str:
        """Return a replacement for a character that the file doesn't complete.

        Returns:
            The text; empty if the file ends with a whole character.
        """
        return self._decoder.decode(b"", final=True)


async def find_job(host: JobHost, job_id: str) -> Job | None:
    """Find one job in a session.

    Args:
        host: The access to the session.
        job_id: The ID of the job.

    Returns:
        The job, or `None` if the session has no such job.

    Raises:
        ValueError: If the ID isn't valid.
    """
    paths = JobPaths(host.parent / validate_job_id(job_id), host.root)
    output = await host.run(find_command(paths))
    return None if output.strip() == ABSENT else Job(host, job_id, _decode_command(output))


async def find_jobs(host: JobHost) -> list[Job]:
    """Find the jobs in a session with one command, oldest first.

    Args:
        host: The access to the session.

    Returns:
        The jobs.
    """
    jobs: list[Job] = []
    for line in (await host.run(list_command(host.parent))).splitlines():
        job_id, _, encoded = line.partition(" ")
        if is_token(job_id):  # Code in the session can make any other directory there.
            jobs.append(Job(host, job_id, _decode_command(encoded)))
    return jobs


def _decode_command(encoded: str) -> str:
    """Return the command text of a job.

    Args:
        encoded: The file that holds it, as base64.

    Returns:
        The text, without the newline that the heredoc that wrote the file added.
    """
    return base64.b64decode(encoded).decode(errors="replace").removesuffix("\n")
