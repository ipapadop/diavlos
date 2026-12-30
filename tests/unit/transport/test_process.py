# SPDX-License-Identifier: Apache-2.0
"""Tests for running a child process on the event loop."""

import asyncio
import contextlib
import os
import pty
import shlex
import shutil
import signal
import subprocess
import sys
import termios
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from diavlos.transport.process import run_process
from tests.processes import OWN_GROUP, SETSID, end_session, is_running
from tests.waiting import wait_until


async def test_captures_streams_and_status() -> None:
    done = await run_process(
        ["sh", "-c", "printf out; printf err >&2; exit 3"], capture_output=True
    )

    assert (done.returncode, done.stdout, done.stderr) == (3, "out", "err")


async def test_string_runs_in_shell() -> None:
    done = await run_process("printf a; printf b | tr b c", capture_output=True)

    assert (done.returncode, done.stdout) == (0, "ac")


async def test_uncaptured_streams() -> None:
    done = await run_process(["true"])

    assert (done.returncode, done.stdout, done.stderr) == (0, None, None)


async def test_failed_check_has_output() -> None:
    with pytest.raises(subprocess.CalledProcessError) as caught:
        await run_process(["sh", "-c", "printf why >&2; exit 4"], capture_output=True, check=True)

    assert (caught.value.returncode, caught.value.stderr) == (4, "why")


async def test_decodes_as_text_mode() -> None:
    done = await run_process(["printf", r"a\377b\r\nc"], capture_output=True)

    assert done.stdout == "a\N{REPLACEMENT CHARACTER}b\nc"


async def test_closed_standard_input() -> None:
    done = await run_process(["cat"], capture_output=True, stdin=subprocess.DEVNULL)

    assert (done.returncode, done.stdout) == (0, "")


async def test_unstartable_program() -> None:
    """`run_process` reports a program that cannot be started."""
    with pytest.raises(OSError, match="diavlos-no-such-program"):
        await run_process(["diavlos-no-such-program"])


def _exited(pid_file: Path) -> bool:
    """Return whether the process that wrote its ID to a file is gone."""
    return not is_running(int(pid_file.read_text()))


def _sleeper(pid_file: Path) -> list[str]:
    """A command that records its process ID, then sleeps far longer than a test waits."""
    return ["sh", "-c", f'echo "$$" > {pid_file}; exec sleep 60']


async def test_timeout_kills_child(tmp_path: Path) -> None:
    """`run_process` kills a child that outlives its timeout."""
    pid_file = tmp_path / "pid"
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired) as caught:
        await run_process(_sleeper(pid_file), timeout=0.5)

    assert caught.value.timeout == 0.5
    assert time.monotonic() - started < 30
    assert _exited(pid_file)


async def test_cancellation_kills_child(tmp_path: Path) -> None:
    """A cancelled caller no longer waits for the child, so nothing else would end it."""
    pid_file = tmp_path / "pid"
    running = asyncio.create_task(run_process(_sleeper(pid_file), capture_output=True))
    await wait_until(
        lambda: pid_file.exists() and bool(pid_file.read_text()),
        description="the child to write its PID",
        timeout=10,
    )

    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
    assert _exited(pid_file)


async def test_open_pipe_does_not_block() -> None:
    """A process the child started holds the pipes, as an SSH master does for a remote command."""
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        await run_process(["sh", "-c", "sleep 5 & wait"], capture_output=True, timeout=0.3)

    assert time.monotonic() - started < 3


@pytest.mark.parametrize(
    "command",
    [
        'sleep 60 & echo "$!" > {}; wait',
        'sleep 60 & echo "$!" > {}; exit 0',
        OWN_GROUP + " sh -c 'echo $$ > {}; exec sleep 60'; true",
    ],
    ids=["running-shell", "exited-shell", "group-of-its-own"],
)
async def test_group_is_killed(tmp_path: Path, command: str) -> None:
    """Also if the shell is gone, or if the command moved to a process group of its own."""
    pid_file = tmp_path / "pid"

    with pytest.raises(subprocess.TimeoutExpired):
        await run_process(command.format(pid_file), capture_output=True, timeout=0.5, group=True)

    for _ in range(100):
        if _exited(pid_file):
            break
        await asyncio.sleep(0.02)
    assert _exited(pid_file)


async def test_timeout_of_unkillable_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that changed its user cannot be signalled, which must not hide the timeout."""
    monkeypatch.setattr(os, "killpg", MagicMock(side_effect=PermissionError))
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        await run_process(["sleep", "1"], timeout=0.2, group=True)

    assert time.monotonic() - started < 1


def test_ended_leader_is_no_error() -> None:
    with subprocess.Popen(["true"], start_new_session=True, stdout=subprocess.PIPE) as leader:
        assert leader.stdout is not None
        leader.stdout.read()
        time.sleep(0.5)  # it has ended, and nothing has reaped it
        if sys.platform == "darwin":
            with pytest.raises(PermissionError):
                os.killpg(leader.pid, signal.SIGKILL)

        end_session(leader.pid)


async def test_timeout_during_cancellation() -> None:
    """As a rollback after a cancellation runs; `asyncio.timeout` fails this before 3.11.3."""

    async def roll_back() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            with pytest.raises(subprocess.TimeoutExpired):
                await run_process(["sleep", "5"], timeout=0.2)
            raise

    task = asyncio.create_task(roll_back())
    await asyncio.sleep(0.01)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_grouped_child_has_empty_input() -> None:
    """It is not in the foreground, so a read from the terminal would stop it for good."""
    result = await run_process("cat; tty", capture_output=True, timeout=10, group=True)

    assert result.stdout.strip() == "not a tty"


async def test_detached_child_leads_session() -> None:
    script = "import os; print(os.getsid(0), os.getpid())"
    result = await run_process([sys.executable, "-c", script], capture_output=True, detach=True)

    session, child = result.stdout.split()
    assert session == child


async def test_only_detached_child_is_killed(tmp_path: Path) -> None:
    """What it started stays, as the proxy command of a shared SSH connection must."""
    pid_file = tmp_path / "pid"
    command = f'sleep 5 & echo "$!" > {pid_file}; wait'

    with pytest.raises(subprocess.TimeoutExpired):
        await run_process(command, capture_output=True, timeout=0.5, detach=True)

    assert not _exited(pid_file)
    os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_reused_group_is_spared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The child is reaped and its group empty, but a process outside it holds the pipe."""
    pid_file = tmp_path / "pid"
    command = f"{SETSID} sh -c 'echo $$ > {pid_file}; exec sleep 5' & exit 0"
    killpg = MagicMock()
    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr("diavlos.transport.process._in_use", lambda _pid: True)

    with pytest.raises(subprocess.TimeoutExpired):
        await run_process(command, capture_output=True, timeout=0.5, group=True)

    killpg.assert_not_called()
    os.kill(int(pid_file.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("turns", range(10))
async def test_cancelled_start_kills_group(tmp_path: Path, turns: int) -> None:
    """Whichever step of starting it the cancellation meets."""
    pid_file = tmp_path / "pid"
    command = f'sleep 60 & echo "$!" > {pid_file}; wait'
    running = asyncio.create_task(run_process(command, capture_output=True, group=True))
    for _ in range(turns):
        await asyncio.sleep(0)

    running.cancel()
    time.sleep(0.05)  # noqa: ASYNC251 - the command gets ahead of the cancellation
    await asyncio.wait([running], timeout=5)
    assert running.done()
    with pytest.raises(asyncio.CancelledError):
        await running

    for _ in range(100):
        if not pid_file.exists() or not pid_file.read_text() or _exited(pid_file):
            break
        await asyncio.sleep(0.02)
    assert not pid_file.exists() or not pid_file.read_text() or _exited(pid_file)


_ECHO_OFF = """
import signal, sys, termios, time
before, without = termios.tcgetattr(0), termios.tcgetattr(0)
without[3] &= ~termios.ECHO
def restore(*_):
    termios.tcsetattr(0, termios.TCSANOW, before)
    sys.exit()
signal.signal(signal.SIGHUP, restore)
termios.tcsetattr(0, termios.TCSANOW, without)
time.sleep(60)
"""

_needs_bash = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "darwin",
    reason="needs a bash that restores the terminal on SIGHUP, unlike version 3.2 of macOS",
)


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(shlex.join(["exec", sys.executable, "-c", _ECHO_OFF]), id="python"),
        pytest.param("exec bash -c 'read -s -p ready: x'", marks=_needs_bash, id="read"),
        pytest.param("exec bash --norc -i", marks=_needs_bash, id="interactive"),
    ],
)
def test_cancelled_child_restores_terminal(command: str) -> None:
    """It would leave the terminal of its caller without echo if it were killed at once."""
    script = f"""
import asyncio, fcntl, sys, termios
from diavlos.transport.process import run_process
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
async def main():
    task = asyncio.create_task(run_process({command!r}))
    await asyncio.sleep(1)
    task.cancel()
    await asyncio.wait([task])
    if sys.platform == "darwin":  # it takes the terminal away once its session leader has ended
        await asyncio.sleep(0.5)
asyncio.run(main())
"""
    master, slave = pty.openpty()
    os.set_blocking(master, False)
    try:
        caller = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        echo_was_off, echo = False, True
        while caller.poll() is None:
            with contextlib.suppress(BlockingIOError):
                os.read(master, 65536)  # a process on macOS ends only once its output is read
            with contextlib.suppress(termios.error):
                echo = bool(termios.tcgetattr(slave)[3] & termios.ECHO)
            echo_was_off |= not echo
            time.sleep(0.01)
        with contextlib.suppress(termios.error):
            echo = bool(termios.tcgetattr(slave)[3] & termios.ECHO)
        assert echo_was_off
        assert echo
        assert caller.returncode == 0
    finally:
        os.close(master)
        os.close(slave)


async def test_cancellation_during_hangup() -> None:
    """The caller would see only a timeout and carry on."""
    command = "trap '' HUP; while :; do sleep 0.05; done"
    running = asyncio.create_task(run_process(command, timeout=0.2))
    await asyncio.sleep(0.5)

    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
