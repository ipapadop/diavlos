# SPDX-License-Identifier: Apache-2.0
"""Running a child process without blocking the event loop."""

import asyncio
import io
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

from diavlos.concurrency import settled

if sys.platform == "darwin":
    import ctypes

    def macos_process_ids() -> list[int]:
        """Return the ID of every process, or none if the system can't list them."""
        library = ctypes.CDLL(None)
        # Room for processes that start between the two calls.
        pids = (ctypes.c_int * (library.proc_listallpids(None, 0) + 256))()
        library.proc_listallpids(pids, ctypes.sizeof(pids))
        return [pid for pid in pids if pid > 0]  # zero where unused, also if the call failed


HANGUP_SECONDS = 1.0


async def run_process(  # noqa: PLR0913
    args: Sequence[str] | str,
    *,
    capture_output: bool = False,
    check: bool = False,
    stdin: int | None = None,
    timeout: float | None = None,
    detach: bool = False,
    group: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a child process to completion, as `subprocess.run` does in text mode.

    Output is decoded as `subprocess.run(text=True, errors="replace")` decodes it. The failures
    are the ones `subprocess.run` raises, so a caller handles both the same way.

    A child that is still running when the call times out or is cancelled is killed and
    reaped first, so it never outlives the call. A process that the child itself started is
    killed with it only if `group` is set and it hasn't started a session of its own. A
    child that this process may not signal, such as one that changed its user, is left
    running. A child that may use the terminal of this process is first sent `SIGHUP`, so that
    it can restore the settings of the terminal.

    Args:
        args: The program and its arguments, or a string for the shell to run.
        capture_output: If `True`, captures standard output and standard error. If `False`, the
            child writes to those of this process.
        check: `True` if a nonzero exit status is an error; `False` otherwise.
        stdin: The standard input of the child, such as `subprocess.DEVNULL`, or `None` to inherit
            that of this process.
        timeout: The number of seconds to wait for the child to exit, or `None` to wait
            indefinitely.
        detach: If `True`, starts the child in a session of its own, so that an interrupt typed at
            the terminal reaches it only as the cancellation of this call. Such a child has no
            terminal, and an empty standard input unless `stdin` is given.
        group: If `True`, detaches the child and kills its whole session with it, as for a shell
            whose command is another process. Not for a child that starts a process meant to outlive
            it in the same group, as `ssh` does with a proxy command of a shared connection.

    Returns:
        The exit status of the child, with its output if captured.

    Raises:
        OSError: If the child can't be started.
        subprocess.TimeoutExpired: If the child doesn't exit before `timeout` elapses.
        subprocess.CalledProcessError: If `check` is set and the child exits with a nonzero
            status.
    """
    loop = asyncio.get_running_loop()
    pipe = subprocess.PIPE if capture_output else None
    child = _Child(loop)
    options: dict[str, Any] = {"stdin": stdin, "stdout": pipe, "stderr": pipe}
    if detach or group:
        # A session of its own, and no terminal: in a process group that isn't in the
        # foreground, a read from the terminal would stop the child for good.
        options["start_new_session"] = True
        if stdin is None:
            options["stdin"] = subprocess.DEVNULL
    if isinstance(args, str):
        starting = loop.subprocess_shell(lambda: child, args, **options)
    else:
        starting = loop.subprocess_exec(lambda: child, *args, **options)
    hang_up = not (detach or group)
    try:
        # Settled, because a start that is cancelled kills the child without its group.
        # Not `asyncio.timeout`: before Python 3.11.3 it reports no timeout in a task that is
        # being cancelled, as a rollback after a cancellation is.
        try:
            transport, _ = await settled(starting, grace=None)
            done, _ = await asyncio.wait([child.finished], timeout=timeout)
        except asyncio.CancelledError:
            if child.transport is not None:
                await _kill(child.transport, child, group=group, hang_up=hang_up)
            raise
        if timeout is not None and not done:
            await _kill(transport, child, group=group, hang_up=hang_up)
            raise subprocess.TimeoutExpired(args, timeout)
    finally:
        # Closing kills a child that still runs, which fails as `_kill` can.
        if child.transport is not None:
            with suppress(ProcessLookupError, PermissionError):
                child.transport.close()
    stdout = _text(child.output[1]) if capture_output else None
    stderr = _text(child.output[2]) if capture_output else None
    returncode = transport.get_returncode() or 0
    if check and returncode != 0:
        raise subprocess.CalledProcessError(returncode, args, stdout, stderr)
    return subprocess.CompletedProcess(args, returncode, stdout, stderr)


def exit_code_of(error: Exception, *, maximum: int = 255) -> int | None:
    """Return the exit code of the command that a failed `run_process` ran.

    Args:
        error: The exception that it raised.
        maximum: The highest exit code that comes from the command itself.

    Returns:
        The exit code, or `None` if the child didn't start or exit by itself, or if its exit code is
        above `maximum`.
    """
    if isinstance(error, subprocess.CalledProcessError) and 0 < error.returncode <= maximum:
        return error.returncode
    return None


async def _kill(
    transport: asyncio.SubprocessTransport, child: "_Child", *, group: bool, hang_up: bool
) -> None:
    """Kill a child that still runs and wait until it has exited.

    Not until its pipes close: a process the child started can hold them open long after.

    Args:
        transport: The transport of the child.
        child: The protocol that reports its exit.
        group: If `True`, kills the session that the child leads. If `False`, kills only the child.
        hang_up: If `True`, sends `SIGHUP` first and gives the child `HANGUP_SECONDS` to exit.
    """
    cancellation: asyncio.CancelledError | None = None
    try:
        if hang_up and transport.get_returncode() is None:
            transport.send_signal(signal.SIGHUP)
            try:
                await asyncio.wait([child.exited], timeout=HANGUP_SECONDS)
            except asyncio.CancelledError as exc:
                # It ends only this wait: the child is still killed first.
                cancellation = exc
        if group:
            # Even after the child has exited: what it started may run on and hold the pipes.
            if transport.get_returncode() is None or not _in_use(transport.get_pid()):
                _kill_session(transport.get_pid())
        elif transport.get_returncode() is None:
            transport.kill()
    except ProcessLookupError:
        await child.exited
    except PermissionError:
        # It can't be signalled, so waiting for its exit could last as long as it does.
        pass
    else:
        await child.exited
    if cancellation is not None:
        raise cancellation


def _kill_session(leader: int) -> None:
    """Kill every process in a session, also those that moved to a group of their own.

    `timeout` does that with the command it runs, and so does a shell with job control.
    On a system other than Linux and macOS, only the group of the leader is killed.

    Args:
        leader: The process ID of the child that leads the session.

    Raises:
        PermissionError: If no process in the group of the leader may be signalled.
    """
    killed: set[int] = set()
    refused: set[int] = set()
    # Again until none is new, because a process can start another one before it is killed.
    while found := _session_members(leader) - killed:
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                refused.add(pid)
        killed |= found
    try:
        os.killpg(leader, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS reports this too for a group in which every process has ended but isn't reaped.
        if sys.platform != "darwin" or leader in refused:
            raise


def _session_members(leader: int) -> set[int]:
    """Return the IDs of the processes in a session, or none if the system can't list them.

    Args:
        leader: The process ID of the child that leads the session.
    """
    members: set[int] = set()
    if sys.platform == "darwin":
        for pid in macos_process_ids():
            with suppress(OSError):
                if os.getsid(pid) == leader:
                    members.add(pid)
        return members
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with suppress(OSError):
            # The session is the fourth field after the name, which can hold parentheses.
            if int(stat.read_bytes().rpartition(b")")[2].split()[3]) == leader:
                members.add(int(stat.parent.name))
    return members


def _in_use(pid: int) -> bool:
    """Return whether a process has the ID of a child that was already reaped.

    The system doesn't give the ID to a new process while the session of the child has
    members. So if a process has it, that session is gone, and one with its ID is another's.

    Args:
        pid: The process ID of the reaped child.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class _Child(asyncio.SubprocessProtocol):
    """Collects the output of a child process and reports when it ends.

    Attributes:
        output: The bytes read from standard output and standard error, by file descriptor.
        transport: The transport of the child, or `None` until it has started.
        exited: A future that is done once the child has exited.
        finished: A future that is done once the child has exited and its pipes have reached their
            end.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start with no output.

        Args:
            loop: The event loop the child runs on.
        """
        self.output = {1: bytearray(), 2: bytearray()}
        self.transport: asyncio.SubprocessTransport | None = None
        self.exited: asyncio.Future[None] = loop.create_future()
        self.finished: asyncio.Future[None] = loop.create_future()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Keep the transport, which a cancelled start doesn't return.

        Args:
            transport: The transport of the child.
        """
        self.transport = cast("asyncio.SubprocessTransport", transport)

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        """Keep output of the child.

        Args:
            fd: The file descriptor of the child that wrote.
            data: The bytes that it wrote.
        """
        self.output[fd] += data

    def process_exited(self) -> None:
        """Record that the child has exited."""
        if not self.exited.done():
            self.exited.set_result(None)

    def connection_lost(self, exc: Exception | None) -> None:  # noqa: ARG002
        """Record that the child has exited and its pipes are closed.

        Args:
            exc: The reason, which changes nothing here.
        """
        self.process_exited()
        if not self.finished.done():
            self.finished.set_result(None)


def _text(data: bytes | bytearray) -> str:
    """Decode captured output as a text-mode pipe of `subprocess` does.

    Args:
        data: The captured bytes.

    Returns:
        The text, with undecodable bytes replaced and newlines translated.
    """
    return io.TextIOWrapper(io.BytesIO(data), errors="replace").read()
