# SPDX-License-Identifier: MIT
"""Tests for running a child process on the event loop."""

import asyncio
import os
import pty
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


async def test_run_process_captures_both_streams_and_the_status() -> None:
    done = await run_process(
        ["sh", "-c", "printf out; printf err >&2; exit 3"], capture_output=True
    )

    assert (done.returncode, done.stdout, done.stderr) == (3, "out", "err")


async def test_run_process_gives_a_string_to_the_shell() -> None:
    done = await run_process("printf a; printf b | tr b c", capture_output=True)

    assert (done.returncode, done.stdout) == (0, "ac")


async def test_run_process_leaves_uncaptured_streams_unset() -> None:
    done = await run_process(["true"])

    assert (done.returncode, done.stdout, done.stderr) == (0, None, None)


async def test_run_process_reports_a_failed_check_with_the_output() -> None:
    with pytest.raises(subprocess.CalledProcessError) as caught:
        await run_process(["sh", "-c", "printf why >&2; exit 4"], capture_output=True, check=True)

    assert (caught.value.returncode, caught.value.stderr) == (4, "why")


async def test_run_process_decodes_output_as_text_mode_does() -> None:
    done = await run_process(["printf", r"a\377b\r\nc"], capture_output=True)

    assert done.stdout == "a\N{REPLACEMENT CHARACTER}b\nc"


async def test_run_process_closes_standard_input_when_told_to() -> None:
    done = await run_process(["cat"], capture_output=True, stdin=subprocess.DEVNULL)

    assert (done.returncode, done.stdout) == (0, "")


async def test_run_process_reports_a_program_that_cannot_be_started() -> None:
    with pytest.raises(OSError, match="diavlos-no-such-program"):
        await run_process(["diavlos-no-such-program"])


def _exited(pid_file: Path) -> bool:
    """Return whether the process that wrote its ID to a file is gone."""
    try:
        os.kill(int(pid_file.read_text()), 0)
    except ProcessLookupError:
        return True
    return False


def _sleeper(pid_file: Path) -> list[str]:
    """A command that records its process ID, then sleeps far longer than a test waits."""
    return ["sh", "-c", f'echo "$$" > {pid_file}; exec sleep 60']


async def test_run_process_kills_a_child_that_outlives_its_timeout(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired) as caught:
        await run_process(_sleeper(pid_file), timeout=0.5)

    assert caught.value.timeout == 0.5
    assert time.monotonic() - started < 30
    assert _exited(pid_file)


async def test_run_process_kills_its_child_when_cancelled(tmp_path: Path) -> None:
    """A cancelled caller no longer waits for the child, so nothing else would end it."""
    pid_file = tmp_path / "pid"
    running = asyncio.create_task(run_process(_sleeper(pid_file), capture_output=True))
    # The child, not this loop, writes the file, so there is no event to wait for.
    while not pid_file.exists() or not pid_file.read_text():  # noqa: ASYNC110
        await asyncio.sleep(0.01)

    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
    assert _exited(pid_file)


async def test_run_process_does_not_wait_for_a_pipe_its_killed_child_left_open() -> None:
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
        "timeout 60 sh -c 'echo $$ > {}; exec sleep 60'; true",
    ],
    ids=["running-shell", "exited-shell", "group-of-its-own"],
)
async def test_run_process_kills_what_a_grouped_child_started(tmp_path: Path, command: str) -> None:
    """Also if the shell is gone, or if the command moved to a process group of its own."""
    pid_file = tmp_path / "pid"

    with pytest.raises(subprocess.TimeoutExpired):
        await run_process(command.format(pid_file), capture_output=True, timeout=0.5, group=True)

    for _ in range(100):
        if _exited(pid_file):
            break
        await asyncio.sleep(0.02)
    assert _exited(pid_file)


async def test_run_process_reports_the_timeout_of_a_child_it_may_not_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that changed its user cannot be signalled, which must not hide the timeout."""
    monkeypatch.setattr(os, "killpg", MagicMock(side_effect=PermissionError))
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        await run_process(["sleep", "1"], timeout=0.2, group=True)

    assert time.monotonic() - started < 1


async def test_run_process_reports_a_timeout_in_a_task_that_is_being_cancelled() -> None:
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


async def test_a_grouped_child_reads_an_empty_standard_input() -> None:
    """It is not in the foreground, so a read from the terminal would stop it for good."""
    result = await run_process("cat; tty", capture_output=True, timeout=10, group=True)

    assert result.stdout.strip() == "not a tty"


async def test_a_detached_child_leads_a_session_of_its_own() -> None:
    result = await run_process("ps -o sid= -p $$; echo $$", capture_output=True, detach=True)

    session, shell = result.stdout.split()
    assert session == shell


async def test_only_a_detached_child_itself_is_killed(tmp_path: Path) -> None:
    """What it started stays, as the proxy command of a shared SSH connection must."""
    pid_file = tmp_path / "pid"
    command = f'sleep 5 & echo "$!" > {pid_file}; wait'

    with pytest.raises(subprocess.TimeoutExpired):
        await run_process(command, capture_output=True, timeout=0.5, detach=True)

    assert not _exited(pid_file)
    os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_run_process_spares_a_group_that_took_the_id_of_its_exited_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child is reaped and its group empty, but a process outside it holds the pipe."""
    pid_file = tmp_path / "pid"
    command = f"setsid sh -c 'echo $$ > {pid_file}; exec sleep 5' & exit 0"
    killpg = MagicMock()
    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr("diavlos.transport.process._in_use", lambda _pid: True)

    with pytest.raises(subprocess.TimeoutExpired):
        await run_process(command, capture_output=True, timeout=0.5, group=True)

    killpg.assert_not_called()
    os.kill(int(pid_file.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("turns", range(10))
async def test_a_command_cancelled_while_it_starts_is_killed_with_its_group(
    tmp_path: Path, turns: int
) -> None:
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


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash to turn echo off")
@pytest.mark.parametrize("command", ["exec bash -c 'read -s -p ready: x'", "exec bash --norc -i"])
def test_a_cancelled_child_restores_the_terminal(command: str) -> None:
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
asyncio.run(main())
"""
    master, slave = pty.openpty()
    try:
        caller = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        echo_was_off = False
        while caller.poll() is None:
            echo_was_off |= not termios.tcgetattr(slave)[3] & termios.ECHO
            time.sleep(0.01)
        assert echo_was_off
        assert termios.tcgetattr(slave)[3] & termios.ECHO
        assert caller.returncode == 0
    finally:
        os.close(master)
        os.close(slave)


async def test_a_cancellation_while_a_late_child_is_hung_up_is_not_lost() -> None:
    """The caller would see only a timeout and carry on."""
    command = "trap '' HUP; while :; do sleep 0.05; done"
    running = asyncio.create_task(run_process(command, timeout=0.2))
    await asyncio.sleep(0.5)

    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
