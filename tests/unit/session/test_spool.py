# SPDX-License-Identifier: Apache-2.0
"""Tests for collecting command results from a line-oriented session."""

import asyncio
import base64
import errno
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import AsyncMock

import pytest

from diavlos.command import Command, CommandResult
from diavlos.exceptions import (
    SessionExecutionError,
    SessionTimeoutError,
    TransportError,
)
from diavlos.private_directory import private_directory_command
from diavlos.session.spool import (
    _decoded,
    _read_command,
    _wait_command,
    drop_command,
    run_spooled,
    send_in_time,
    unreported_commands,
)
from diavlos.session_root import session_root_path
from diavlos.transport import LocalTransport, Transport
from tests.unit.fakes import SHELLS

SENTINEL_PATTERN = re.compile(r"__DIAVLOS_EXEC_[0-9a-f]{32}__")


def _root() -> PurePosixPath:
    """The session root, which the `local_session_root` fixture moves."""
    return session_root_path("handle")


class FakeSpoolTransport(Transport):
    """Transport that answers polls the way a session shell eventually would."""

    def __init__(
        self,
        *,
        exit_code: str = "0",
        stdout: str = "",
        stderr: str = "",
        pending_polls: int = 0,
    ) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.pending_polls = pending_polls
        self.commands: list[str] = []
        self.lines: list[str] = []
        self.polls = 0

    async def send(self, line: str) -> None:
        self.lines.append(line)

    async def run(self, command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        self.commands.append(rendered)
        match = SENTINEL_PATTERN.search(rendered)
        if match is None or rendered.startswith("{ tail "):
            return ""
        self.polls += 1
        if self.polls <= self.pending_polls:
            return ""
        sentinel = match.group()
        stdout, stderr = (
            base64.b64encode(text.encode()).decode() for text in (self.stdout, self.stderr)
        )
        return f"{sentinel}{self.exit_code}{sentinel}{stdout}{sentinel}{stderr}"

    async def interactive(self, command: str | Command) -> None:
        raise NotImplementedError

    async def push(self, local_path: str | os.PathLike[str], remote_path: str) -> None:
        raise NotImplementedError

    async def pull(self, remote_path: str, local_path: str | os.PathLike[str]) -> None:
        raise NotImplementedError


async def test_result_fields() -> None:
    transport = FakeSpoolTransport(exit_code="3", stdout="out\n", stderr="err\n")

    result = await run_spooled(
        transport, transport.send, session_root=_root(), command="do-something"
    )

    assert result.command == "do-something"
    assert result.exit_code == 3
    assert result.stdout == "out\n"
    assert result.stderr == "err\n"
    assert result.ok is False


async def test_script_is_verbatim(monkeypatch) -> None:
    """`run_spooled` writes the command to a script verbatim."""
    monkeypatch.setattr("uuid.uuid4", lambda: uuid.UUID(int=0))
    transport = FakeSpoolTransport()
    command = "printf '%s\\n' \"$HOME\" | grep -c . # a $tricky 'line'"

    await run_spooled(transport, transport.send, session_root=_root(), command=command)

    heredoc = transport.commands[0]
    assert f"\n{command}\n" in heredoc
    root = PurePosixPath("/tmp/diavlos-session-handle")
    directory = root / "exec" / ("0" * 32)
    assert heredoc.startswith(private_directory_command(directory, root=root))


async def test_sends_one_line() -> None:
    transport = FakeSpoolTransport()

    await run_spooled(transport, transport.send, session_root=_root(), command="true")

    assert len(transport.lines) == 1
    line = transport.lines[0]
    assert "\n" not in line
    assert line.startswith(" . /tmp/diavlos-session-handle/exec/")
    directory = line.removeprefix(" . ").split("/scope", 1)[0]
    assert line == (
        f" . {directory}/scope < /dev/null >| {directory}/out 2>| {directory}/err; "
        f"printf '%s' $? >| {directory}/rc.part; "
        f"mv -- {directory}/rc.part {directory}/rc; : "
    )


async def test_exit_code_is_atomic() -> None:
    """`run_spooled` moves the exit code into place atomically."""
    transport = FakeSpoolTransport()

    await run_spooled(transport, transport.send, session_root=_root(), command="true")

    line = transport.lines[0]
    assert "printf '%s' $? >| " in line
    assert "; mv -- " in line
    assert line.index("rc.part") < line.rindex("/rc")


async def test_polls_until_done() -> None:
    transport = FakeSpoolTransport(pending_polls=2)

    result = await run_spooled(transport, transport.send, session_root=_root(), command="slow")

    assert transport.polls == 3
    assert result.exit_code == 0


async def test_collected_spool_is_removed_later(local_session_root) -> None:
    """A result that was read stays for a while, without the text of its command."""
    spool = Path(f"{local_session_root}handle/exec")

    async def run() -> set[Path]:
        before = set(spool.iterdir()) if spool.exists() else set()
        await run_spooled(LocalTransport(), _shell_line, session_root=_root(), command="true")
        return set(spool.iterdir()) - before

    (old,), (recent,), (unread,) = await run(), await run(), await run()
    assert {path.name for path in old.iterdir()} == {"started", "out", "err", "rc", "read"}
    (unread / "read").unlink()
    an_hour_ago = time.time() - 3600
    for path in (old / "read", old, unread / "rc", unread):
        os.utime(path, (an_hour_ago, an_hour_ago))

    (last,) = await run()

    assert set(spool.iterdir()) == {recent, unread, last}


def _without_end(line: str) -> str:
    """Return a line without its `; :`, so that it fits in the command that hands it over."""
    return line.rstrip(": ").rstrip("; ")


class LossyTransport(LocalTransport):
    """Local transport that loses the answers to some calls, as a broken connection does."""

    def __init__(self, *lost: int, reached: bool = True) -> None:
        self.lost = lost
        self.reached = reached
        self.commands: list[str] = []

    async def run(self, command: str | Command) -> str:
        self.commands.append(str(command))
        lost = len(self.commands) in self.lost
        output = await super().run(command) if self.reached or not lost else ""
        if lost:
            msg = "SSH command failed: Connection refused"
            raise TransportError(msg)
        return output


@pytest.mark.usefixtures("local_session_root")
@pytest.mark.parametrize("reached", [True, False])
@pytest.mark.parametrize("timeout", [None, 20])
async def test_lost_answer_is_read_again(*, reached: bool, timeout: float | None) -> None:
    """The result stays on the host until its caller has it, and the command runs once."""
    transport = LossyTransport(2, 3, reached=reached)
    lines: list[str] = []

    async def send(line: str) -> None:
        lines.append(line)
        await _shell_line(line)

    result = await run_spooled(
        transport, send, session_root=_root(), command="echo out; (exit 3)", timeout=timeout
    )

    assert (result.exit_code, result.stdout) == (3, "out\n")
    assert len(transport.commands) == 4
    assert len(lines) == 1


@pytest.mark.usefixtures("local_session_root")
@pytest.mark.parametrize(("timeout", "reconnect"), [(None, 0.3), (60, 0.3), (0.3, 60)])
async def test_lost_host(monkeypatch, timeout: float | None, reconnect: float) -> None:
    """The error says why, that the command may still run, and where its result is."""
    monkeypatch.setattr("diavlos.session.spool._RECONNECT_SECONDS", reconnect)
    transport = LossyTransport(*range(2, 1000), reached=False)

    with pytest.raises(TransportError, match="may still run") as error:
        await run_spooled(
            transport, AsyncMock(), session_root=_root(), command="deploy", timeout=timeout
        )

    assert "Connection refused" in str(error.value)
    assert re.search(rf" {_root()}/exec/[0-9a-f]{{32}} ", str(error.value))
    assert error.value.exit_code is None
    assert len(transport.commands) > 2


@pytest.mark.usefixtures("local_session_root")
@pytest.mark.parametrize(("timeout", "reconnect"), [(None, 0.3), (60, 0.3), (0.3, 60)])
async def test_silent_host_after_a_failure(
    monkeypatch, timeout: float | None, reconnect: float
) -> None:
    """A call that hangs doesn't extend the wait, or hide the reason of the failure."""
    monkeypatch.setattr("diavlos.session.spool.MINIMUM_CALL_SECONDS", 0.1)
    monkeypatch.setattr("diavlos.session.spool._RECONNECT_SECONDS", reconnect)

    class Transport(LossyTransport):
        async def run(self, command: str | Command) -> str:
            if len(self.commands) == 2:
                await asyncio.sleep(60)
            return await super().run(command)

    started = time.monotonic()
    with pytest.raises(TransportError, match="Connection refused"):
        await run_spooled(
            Transport(2, reached=False),
            AsyncMock(),
            session_root=_root(),
            command="deploy",
            timeout=timeout,
        )
    assert time.monotonic() - started < 5


async def test_lost_liveness_check(monkeypatch) -> None:
    """A check that can't reach the host doesn't mean that the session ended."""
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.0)
    transport = FakeSpoolTransport(pending_polls=2)
    is_alive = AsyncMock(side_effect=[TransportError("lost"), True])

    result = await run_spooled(
        transport, transport.send, session_root=_root(), command="slow", is_alive=is_alive
    )

    assert result.exit_code == 0
    assert is_alive.await_count == 2


@pytest.mark.parametrize("merged", [True, False])
async def test_lost_start_is_not_repeated(tmp_path: Path, *, merged: bool) -> None:
    """A command that may have started isn't started again."""
    transport = LossyTransport(1 if merged else 2)
    ran = tmp_path / "ran"

    async def send(line: str) -> None:
        await transport.run(line)

    with pytest.raises(TransportError, match="may still run"):
        await run_spooled(
            transport,
            send,
            session_root=PurePosixPath(tmp_path / "root"),
            command=f"echo ran >> {ran}",
            line_command=lambda line: _without_end(line) if merged else None,
        )

    assert ran.read_text() == "ran\n"


@pytest.mark.usefixtures("local_session_root")
async def test_rejected_login_is_not_repeated() -> None:
    """More failed logins could lock the caller out."""

    class Transport(LossyTransport):
        def may_recover(self, failure: TransportError) -> bool:
            assert "refused" in str(failure)
            return False

    transport = Transport(2, reached=False)

    with pytest.raises(TransportError, match="may still run"):
        await run_spooled(transport, AsyncMock(), session_root=_root(), command="deploy")

    assert len(transport.commands) == 2


@pytest.mark.usefixtures("local_session_root")
async def test_command_that_was_not_sent() -> None:
    """If the local program can't start, the command certainly didn't run."""
    with pytest.raises(TransportError, match="Argument list too long") as error:
        await run_spooled(
            LocalTransport(),
            AsyncMock(),
            session_root=_root(),
            command=f": {'x' * 3_000_000}",
            line_command=_without_end,
        )

    assert "may still run" not in str(error.value)


@pytest.mark.usefixtures("local_session_root")
async def test_reset_while_sending() -> None:
    """A custom transport can lose the connection with an `OSError` after it sent the command."""

    class ResetTransport(LocalTransport):
        async def run(self, command: str | Command) -> str:
            await super().run(command)
            msg = "reset"
            raise TransportError(msg) from ConnectionResetError(errno.ECONNRESET, "reset")

    with pytest.raises(TransportError, match="may still run"):
        await run_spooled(
            ResetTransport(),
            AsyncMock(),
            session_root=_root(),
            command="deploy",
            line_command=_without_end,
        )


async def test_result_without_a_mark(local_session_root) -> None:
    """A result that was read counts, although its directory can't be marked."""

    async def send(line: str) -> None:
        await _shell_line(line)
        (directory,) = Path(f"{local_session_root}handle/exec").iterdir()
        (directory / "read").mkdir()

    result = await run_spooled(LocalTransport(), send, session_root=_root(), command="echo out")

    assert result.stdout == "out\n"


@pytest.mark.parametrize("removable", [True, False])
async def test_large_result_is_removed_at_once(local_session_root, *, removable: bool) -> None:
    transport = LossyTransport(*(() if removable else (3,)), reached=False)

    result = await run_spooled(
        transport,
        _shell_line,
        session_root=_root(),
        command="head -c 300000 /dev/zero | tr '\\0' x",
    )

    assert len(result.stdout) == 300_000
    left = list(Path(f"{local_session_root}handle/exec").iterdir())
    assert len(left) == (0 if removable else 1)


async def test_removed_files_end_the_wait(local_session_root, monkeypatch) -> None:
    """A wait without a timeout ends if its result can't come any more."""
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.1)

    async def send(_line: str) -> None:
        shutil.rmtree(f"{local_session_root}handle/exec")

    with pytest.raises(SessionExecutionError, match="files of the command were removed"):
        await run_spooled(
            LocalTransport(),
            send,
            session_root=_root(),
            command="true",
            is_alive=AsyncMock(return_value=True),
        )


async def test_one_round_trip() -> None:
    """`run_spooled` collects a finished command in one round trip."""
    transport = FakeSpoolTransport()

    await run_spooled(transport, transport.send, session_root=_root(), command="true")

    # One command writes the script, and one reads the outcome.
    assert len(transport.commands) == 2


class CountingTransport(LocalTransport):
    """Local transport that keeps its commands, and can have a time limit for each."""

    def __init__(self, limit: float | None = None) -> None:
        self.limit = limit
        self.commands: list[str] = []
        self.received = 0

    def call_time_limit(self) -> float | None:
        return self.limit

    async def run(self, command: str | Command) -> str:
        self.commands.append(str(command))
        output = await super().run(command)
        self.received += len(output)
        return output


@pytest.mark.usefixtures("local_session_root")
async def test_host_waits_for_result() -> None:
    """A command that takes a while costs one call to wait for it, not one for each look."""
    transport = CountingTransport()

    result = await run_spooled(
        transport, _start_shell_line, session_root=_root(), command="sleep 0.3; echo done"
    )

    assert result.stdout == "done\n"
    assert len(transport.commands) == 2


def _pauses(command: str) -> list[float]:
    """Return the pauses between the looks of one wait command."""
    match = re.match(r"for spool_pause in ([0-9. ]+); do ", command)
    return [float(pause) for pause in match[1].split()] if match else []


def test_wait_slows_down() -> None:
    """The host looks often at first, and later at most twice a second."""
    early, late = (_pauses(_wait_command("/rc", waited, 5)) for waited in (0, 3600))

    assert early[0] == 0.05
    assert early == sorted(early[:-1]) + early[-1:]
    assert late == [0.5] * 10
    assert sum(early) == pytest.approx(5, abs=0.1)
    assert _wait_command("/rc", 0, 0) == ""


@pytest.mark.parametrize(
    ("limit", "timeout", "longest"), [(None, None, 5), (1, None, 0.5), (None, 0.3, 0.3)]
)
@pytest.mark.usefixtures("local_session_root")
async def test_wait_is_limited(limit: float | None, timeout: float | None, longest: float) -> None:
    """One call waits no longer than the liveness check, the transport, and the caller allow."""
    transport = CountingTransport(limit)

    await run_spooled(transport, _shell_line, session_root=_root(), command="true", timeout=timeout)

    waited = sum(_pauses(transport.commands[-1]))
    assert longest * 0.5 < waited <= longest + 0.05


async def test_answer_after_the_deadline_counts(monkeypatch) -> None:
    """The host waits until the deadline, so its answer needs time after that."""
    monkeypatch.setattr("diavlos.session.spool.MINIMUM_CALL_SECONDS", 0.5)

    class LateTransport(FakeSpoolTransport):
        async def run(self, command: str | Command) -> str:
            await asyncio.sleep(sum(_pauses(str(command))))
            if "spool_pause" in str(command):
                await asyncio.sleep(0.2)
            return await super().run(command)

    transport = LateTransport(stdout="late")

    result = await run_spooled(
        transport, transport.send, session_root=_root(), command="true", timeout=0.6
    )

    assert result.stdout == "late"


async def test_slows_down_if_the_host_does_not_wait(monkeypatch) -> None:
    """A `sleep` that takes only whole seconds fails at once."""
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 60)
    transport = FakeSpoolTransport(pending_polls=1_000)

    with pytest.raises(SessionTimeoutError):
        await run_spooled(
            transport, transport.send, session_root=_root(), command="true", timeout=1
        )

    assert transport.polls < 10


def test_wait_ends_without_a_reader(tmp_path: Path) -> None:
    """Over SSH, only the write of the wait command shows that its caller is gone."""
    started = time.monotonic()

    with subprocess.Popen(
        ["sh", "-c", _wait_command(str(tmp_path / "rc"), 0, 5)], stdout=subprocess.PIPE
    ) as process:
        assert process.stdout is not None
        process.stdout.read(1)
        process.stdout.close()

    assert time.monotonic() - started < 3


@pytest.mark.usefixtures("local_session_root")
async def test_few_calls_wait_at_once() -> None:
    """Each wait takes one of the few sessions that sshd allows on the shared connection."""
    waiting: list[int] = []

    class WaitingTransport(CountingTransport):
        now = 0

        async def run(self, command: str | Command) -> str:
            waits = "spool_pause" in str(command)
            self.now += waits
            waiting.append(self.now)
            try:
                return await super().run(command)
            finally:
                self.now -= waits

    transport = WaitingTransport()

    results = await asyncio.gather(
        *(
            run_spooled(
                transport, _start_shell_line, session_root=_root(), command=f"sleep 0.5; echo {i}"
            )
            for i in range(9)
        )
    )

    assert [result.stdout for result in results] == [f"{i}\n" for i in range(9)]
    assert max(waiting) == 4


@pytest.mark.usefixtures("local_session_root")
@pytest.mark.parametrize("shell", SHELLS)
async def test_write_and_send_in_one_call(shell: str, tmp_path: Path) -> None:
    """A session that takes a line at once gets it with the script, but not its umask."""
    transport = CountingTransport()
    send = AsyncMock()

    def line_command(line: str) -> str:
        return f"umask > {tmp_path}/umask; {shell} -c {shlex.quote(line)}"

    result = await run_spooled(
        transport,
        send,
        session_root=_root(),
        command="echo one\necho two",
        line_command=line_command,
    )

    assert result.stdout == "one\ntwo\n"
    assert len(transport.commands) == 2
    send.assert_not_called()
    current = subprocess.run(["sh", "-c", "umask"], check=True, capture_output=True, text=True)
    assert (tmp_path / "umask").read_text() == current.stdout


async def test_line_is_not_sent_without_script(tmp_path: Path) -> None:
    """A spool that can't be written stops the line in the same call."""
    root = PurePosixPath(tmp_path) / "absent" / "root"

    with pytest.raises(TransportError):
        await run_spooled(
            LocalTransport(),
            AsyncMock(),
            session_root=root,
            command="true",
            line_command=lambda _line: f"touch {tmp_path}/sent",
        )

    assert not (tmp_path / "sent").exists()


async def test_timeout_of_merged_call(monkeypatch) -> None:
    """The host can have taken the line, so the error doesn't say that it wasn't sent."""
    monkeypatch.setattr("diavlos.session.spool.MINIMUM_CALL_SECONDS", 0.05)

    async with asyncio.timeout(5):
        with pytest.raises(SessionTimeoutError, match="may or may not run"):
            await run_spooled(
                SilentTransport("DIAVLOS_SCRIPT_"),
                AsyncMock(),
                session_root=_root(),
                command="true",
                timeout=0.01,
                line_command=lambda _line: "true",
            )


async def test_non_text_output(local_session_root) -> None:
    result = await run_spooled(
        LocalTransport(),
        _shell_line,
        session_root=_root(),
        command=r"printf 'a\377b'",
    )

    assert result.stdout == "a\N{REPLACEMENT CHARACTER}b"


@pytest.mark.parametrize(
    ("limit", "stdout", "truncated"),
    [(7, "é€ab", False), (6, "€ab", True), (4, "ab", True), (0, "", True)],
)
async def test_end_of_the_output(
    local_session_root, limit: int, stdout: str, *, truncated: bool
) -> None:
    result = await run_spooled(
        LocalTransport(),
        _shell_line,
        session_root=_root(),
        command="printf 'é€ab'; (exit 3)",
        max_output_bytes=limit,
    )

    assert (result.exit_code, result.stdout, result.stderr) == (3, stdout, "")
    assert (result.stdout_size, result.stderr_size, result.truncated) == (7, 0, truncated)


async def test_only_the_end_is_read(local_session_root) -> None:
    """The rest must not cross the network, and must not stay on the host either."""
    transport = CountingTransport()

    result = await run_spooled(
        transport,
        _shell_line,
        session_root=_root(),
        command="head -c 1000000 /dev/zero | tr '\\0' x",
        max_output_bytes=10,
    )

    assert (result.stdout, result.stdout_size) == ("x" * 10, 1_000_000)
    assert transport.received < 1000
    assert not list(Path(_root() / "exec").iterdir())


async def test_output_grows_while_its_end_is_read(tmp_path: Path) -> None:
    """A process that the command left behind can write between two steps of one read."""
    output = tmp_path / "out"
    output.write_text("old")
    programs = tmp_path / "bin"
    programs.mkdir()
    writer = f"printf ' and new' >>{shlex.quote(str(output))}"
    for name in ("tail", "wc"):  # Each of them writes more once it has read.
        program = programs / name
        program.write_text(f'#!/bin/sh\n{shutil.which(name)} "$@"\n{writer}\n')
        program.chmod(0o755)

    command = f"PATH={shlex.quote(str(programs))}:$PATH; {_read_command(str(output), 5)}"
    text, size = _decoded(await LocalTransport().run(command), 5)

    assert (text, size) == ("old", len("old and new"))  # The size tells that there is more.


async def test_failed_read_of_the_end(tmp_path: Path) -> None:
    """The status of `tail` is lost in its pipeline, so an empty output must not pass for one."""
    output = tmp_path / "out"
    output.write_text("text")
    command = f"tail() {{ return 1; }}; {_read_command(str(output), 5)}"

    with pytest.raises(TransportError, match="could not be read"):
        _decoded(await LocalTransport().run(command), 5)


async def test_huge_limit(local_session_root) -> None:
    """Not every `tail` takes a number of 64 bits."""
    transport = CountingTransport()

    result = await run_spooled(
        transport,
        _shell_line,
        session_root=_root(),
        command="printf text",
        max_output_bytes=sys.maxsize,
    )

    assert (result.stdout, result.truncated) == ("text", False)
    assert str(sys.maxsize) not in "".join(transport.commands)


async def test_line_endings_are_kept(local_session_root) -> None:
    """A transport decodes what a command prints, which rewrites a carriage return."""
    result = await run_spooled(
        LocalTransport(),
        _shell_line,
        session_root=_root(),
        command=r"printf 'a\r\nb\rc'; printf 'd\r\n' >&2",
    )

    assert (result.stdout, result.stderr) == ("a\r\nb\rc", "d\r\n")


async def test_failed_spool_removal(local_session_root) -> None:
    spool = Path(f"{local_session_root}handle/exec")

    async def send(line: str) -> None:
        await _shell_line(line)
        spool.chmod(0o500)

    try:
        result = await run_spooled(
            LocalTransport(), send, session_root=_root(), command="printf ok"
        )
    finally:
        spool.chmod(0o700)

    assert (result.exit_code, result.stdout) == (0, "ok")


@pytest.mark.parametrize("name", ["rc", "out", "err"])
async def test_unreadable_file_keeps_spool(local_session_root, name: str) -> None:
    """Output that was not read in full is neither reported as complete nor deleted."""
    spool = Path(f"{local_session_root}handle/exec")

    async def send(line: str) -> None:
        """Run the line, then make one file unreadable."""
        await _shell_line(line)
        (directory,) = spool.iterdir()
        file = directory / name
        if os.geteuid() == 0 and Path("/proc/self/mem").exists():
            # The mode doesn't stop root. This regular file fails to be read from its start.
            file.unlink()
            file.symlink_to("/proc/self/mem")
        else:
            file.chmod(0o000)

    with pytest.raises(TransportError):
        await run_spooled(LocalTransport(), send, session_root=_root(), command="printf ok")

    (directory,) = spool.iterdir()
    assert {path.name for path in directory.iterdir()} == {
        *("cmd", "scope", "started", "out", "err", "rc")
    }


async def test_timeout_keeps_spool() -> None:
    transport = FakeSpoolTransport(pending_polls=1_000)

    with pytest.raises(SessionTimeoutError, match="did not finish within") as raised:
        await run_spooled(
            transport,
            transport.send,
            session_root=_root(),
            command="forever",
            timeout=0.01,
        )

    # Only the poll marks the spool as read, and only once the exit code exists.
    *polls, partial = transport.commands[1:]
    assert all("if [ -f " in command for command in polls)
    assert partial.startswith("{ tail -c ")
    # The output can't be read here, and the timeout is what counts.
    assert (raised.value.stdout, raised.value.stderr) == ("", "")


async def test_timeout_reports_partial_output(local_session_root: Path) -> None:
    """What a real shell wrote before the timeout is on the error, but not in its message."""
    processes: list[subprocess.Popen[bytes]] = []

    async def send(line: str) -> None:
        processes.append(subprocess.Popen(["/bin/sh", "-c", line], start_new_session=True))

    try:
        with pytest.raises(SessionTimeoutError) as raised:
            await run_spooled(
                LocalTransport(),
                send,
                session_root=_root(),
                command="echo o''ut; echo e''rr >&2; sleep 30",
                timeout=1,
            )
    finally:
        for process in processes:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()

    assert (raised.value.stdout, raised.value.stderr) == ("out\n", "err\n")
    assert "\nout" not in str(raised.value)


async def test_dropped_command_is_reported() -> None:
    """A command that an interrupt dropped must not pass for one that ended."""
    transport = FakeSpoolTransport(exit_code="interrupted")

    with pytest.raises(SessionExecutionError, match="may not have run"):
        await run_spooled(transport, transport.send, session_root=_root(), command="queued")


async def test_drop_keeps_a_result(local_session_root: Path) -> None:
    """Only the listed commands that never reported are marked."""
    spool = Path(f"{local_session_root}handle/exec")
    waiting, ended, later = ("a" * 32, "b" * 32, "c" * 32)
    for name in (waiting, ended, later):
        (spool / name).mkdir(parents=True)
    (spool / "other").mkdir()
    (spool / ended / "rc").write_text("3")

    listed = await unreported_commands(LocalTransport(), _root())
    await LocalTransport().run(drop_command(_root(), [waiting, ended]))

    assert listed == [waiting, later]
    assert (spool / waiting / "rc").read_text() == "interrupted"
    assert (spool / ended / "rc").read_text() == "3"
    assert list((spool / later).iterdir()) == []


async def test_unreported_without_spool() -> None:
    assert await unreported_commands(LocalTransport(), _root()) == []


async def _blocked_send(_line: str) -> None:
    """A line that the session never takes, such as one for a FIFO that nothing reads."""
    await asyncio.Event().wait()


async def test_send_timeout() -> None:
    async with asyncio.timeout(5):
        with pytest.raises(SessionTimeoutError, match=r"did not take a line within 0\.01 seconds"):
            await run_spooled(
                FakeSpoolTransport(),
                _blocked_send,
                session_root=_root(),
                command="true",
                timeout=0.01,
                is_alive=AsyncMock(return_value=True),
            )


class SilentTransport(FakeSpoolTransport):
    """Transport to a host that stops answering at a command."""

    def __init__(self, stall_at: str) -> None:
        super().__init__(pending_polls=1_000)
        self.stall_at = stall_at

    async def run(self, command: str | Command) -> str:
        if self.stall_at in str(command):
            await asyncio.Event().wait()
        return await super().run(command)

    async def is_alive(self) -> bool:
        await self.run("probe")
        return True


@pytest.mark.parametrize(
    ("stall_at", "message"),
    [
        ("DIAVLOS_SCRIPT_", r"did not answer within 0\.01 seconds, so the command was not started"),
        ("if [ -f ", r"did not finish within 0\.01 seconds"),
        ("probe", r"did not finish within 0\.01 seconds"),
    ],
    ids=["write", "poll", "liveness"],
)
async def test_timeout_on_silent_host(monkeypatch, stall_at: str, message: str) -> None:
    """The timeout also covers a call to the host that never returns."""
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr("diavlos.session.spool.MINIMUM_CALL_SECONDS", 0.05)
    transport = SilentTransport(stall_at)

    async with asyncio.timeout(5):
        with pytest.raises(SessionTimeoutError, match=message):
            await run_spooled(
                transport,
                transport.send,
                session_root=_root(),
                command="true",
                timeout=0.01,
                is_alive=transport.is_alive,
            )

    assert bool(transport.lines) is (stall_at != "DIAVLOS_SCRIPT_")


async def test_send_timeout_on_silent_host(monkeypatch) -> None:
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr("diavlos.session.spool.MINIMUM_CALL_SECONDS", 0.05)

    async with asyncio.timeout(5):
        with pytest.raises(SessionTimeoutError, match="did not take a line"):
            await run_spooled(
                FakeSpoolTransport(),
                _blocked_send,
                session_root=_root(),
                command="true",
                timeout=0.5,
                is_alive=SilentTransport("probe").is_alive,
            )


async def test_send_to_ended_session(monkeypatch) -> None:
    """Without a timeout, only the liveness check ends the wait."""
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.01)

    async with asyncio.timeout(5):
        with pytest.raises(SessionExecutionError, match="Session ended before it took"):
            await run_spooled(
                FakeSpoolTransport(),
                _blocked_send,
                session_root=_root(),
                command="true",
                is_alive=AsyncMock(side_effect=[True, False]),
            )


async def test_cancelled_send() -> None:
    sending, stopped = asyncio.Event(), asyncio.Event()

    async def send(_line: str) -> None:
        sending.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    running = asyncio.create_task(
        run_spooled(FakeSpoolTransport(), send, session_root=_root(), command="true")
    )
    await sending.wait()
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
    assert stopped.is_set()


async def test_zero_timeout_polls_once() -> None:
    """`run_spooled` polls at least once with a zero timeout."""
    transport = FakeSpoolTransport()

    result = await run_spooled(
        transport,
        transport.send,
        session_root=_root(),
        command="quick",
        timeout=0,
    )

    assert result.exit_code == 0


async def test_unreadable_exit_code() -> None:
    transport = FakeSpoolTransport(exit_code="not-a-number")

    with pytest.raises(SessionExecutionError, match="unreadable exit code"):
        await run_spooled(transport, transport.send, session_root=_root(), command="true")


async def test_markup_like_output() -> None:
    """`run_spooled` keeps output that looks like shell markup."""
    transport = FakeSpoolTransport(stdout="rc.part mv -- $? ")

    result = await run_spooled(transport, transport.send, session_root=_root(), command="true")

    assert result.stdout == "rc.part mv -- $? "


async def test_ended_session(monkeypatch) -> None:
    """A command that ends its own shell must not leave the caller waiting forever."""
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.0)
    transport = FakeSpoolTransport(pending_polls=1_000)

    with pytest.raises(SessionExecutionError, match="Session ended before reporting"):
        await run_spooled(
            transport,
            transport.send,
            session_root=_root(),
            command="exit",
            is_alive=AsyncMock(return_value=False),
        )


async def test_ended_session_shows_the_output(monkeypatch, tmp_path: Path) -> None:
    """`set -e` ends the shell at the first failure, and the output says which one it was."""
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.0)

    async def send(line: str) -> None:
        with pytest.raises(subprocess.CalledProcessError):
            await _shell_line(line)

    with pytest.raises(SessionExecutionError, match="Session ended before reporting") as error:
        await run_spooled(
            LocalTransport(),
            send,
            session_root=PurePosixPath(tmp_path / "root"),
            command="set -e; echo building; echo broken >&2; false; echo never",
            is_alive=AsyncMock(return_value=False),
        )

    assert (error.value.stdout, error.value.stderr) == ("building\n", "broken\n")


async def test_result_as_session_ends(monkeypatch) -> None:
    """A shell that reports and then exits has still reported."""
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.0)
    transport = FakeSpoolTransport(pending_polls=1, exit_code="5")

    result = await run_spooled(
        transport,
        transport.send,
        session_root=_root(),
        command="printf done; exit",
        is_alive=AsyncMock(return_value=False),
    )

    assert result.exit_code == 5


async def test_waits_while_session_lives(monkeypatch) -> None:
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.0)
    transport = FakeSpoolTransport(pending_polls=2)

    result = await run_spooled(
        transport,
        transport.send,
        session_root=_root(),
        command="slow",
        is_alive=AsyncMock(return_value=True),
    )

    assert result.exit_code == 0
    assert transport.polls == 3


async def _start_shell_line(line: str) -> None:
    """Run a line in a shell without waiting for it, as a session does."""
    await asyncio.create_subprocess_exec("/bin/sh", "-c", line)


async def _shell_line(line: str) -> None:
    """Run a line the way a session shell would, under a permissive umask and noclobber."""
    subprocess.run(["sh", "-c", f"umask 022; set -C; {line}"], check=True)


@pytest.mark.usefixtures("permissive_umask")
async def test_spool_is_private(local_session_root, monkeypatch) -> None:
    """`run_spooled` keeps the spool private on a real shell."""
    root = Path(f"{local_session_root}handle")
    monkeypatch.setattr("uuid.uuid4", lambda: uuid.UUID(int=0))

    spool = root / "exec"
    token = spool / ("0" * 32)
    modes: dict[str, int] = {}

    async def send(line: str) -> None:
        """Run the line, then read the modes before the result is collected and removed."""
        await _shell_line(line)
        for path in [root, spool, token, *token.iterdir()]:
            modes[str(path.relative_to(root))] = stat.S_IMODE(path.lstat().st_mode)

    result = await run_spooled(
        LocalTransport(),
        send,
        session_root=_root(),
        command="printf secret; printf e >&2",
    )

    assert (result.exit_code, result.stdout, result.stderr) == (0, "secret", "e")
    names = ("cmd", "scope", "started", "out", "err", "rc")
    assert modes == {
        ".": 0o700,
        "exec": 0o700,
        f"exec/{token.name}": 0o700,
        **{f"exec/{token.name}/{name}": 0o600 for name in names},
    }


async def test_exposed_root_is_refused(local_session_root) -> None:
    """`run_spooled` refuses a session root others can reach."""
    root = Path(f"{local_session_root}handle")
    root.mkdir()
    root.chmod(0o755)
    lines: list[str] = []

    with pytest.raises(TransportError, match="not a private directory"):
        await run_spooled(
            LocalTransport(),
            lines.append,
            session_root=_root(),
            command="true",
            timeout=1,
        )

    assert lines == []
    assert list(root.iterdir()) == []


async def test_symlinked_root_is_refused(local_session_root) -> None:
    """A root replaced by a link, say after /tmp was cleaned, is not followed."""
    target = local_session_root.parent / "elsewhere"
    target.mkdir(mode=0o700)
    Path(f"{local_session_root}handle").symlink_to(target)
    lines: list[str] = []

    with pytest.raises(TransportError, match="not a private directory"):
        await run_spooled(
            LocalTransport(),
            lines.append,
            session_root=_root(),
            command="true",
            timeout=1,
        )

    assert lines == []
    assert list(target.iterdir()) == []


@pytest.mark.usefixtures("local_session_root")
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("typed", ["true", "false", "echo a &&"])
async def test_result_of_other_text_is_refused(shell: str, typed: str) -> None:
    """Text before the line, which a terminal could not clear, runs in place of the command."""

    async def send(line: str) -> None:
        subprocess.run([shell, "-c", f"{typed}{line}"], check=True)

    running = run_spooled(LocalTransport(), send, session_root=_root(), command="printf mine")
    if typed.endswith("&&"):
        assert (await running).stdout == "mine"
        return
    with pytest.raises(SessionExecutionError, match="did not run: printf mine"):
        await running


@pytest.mark.usefixtures("local_session_root")
@pytest.mark.parametrize("shell", SHELLS)
async def test_words_after_the_line_are_ignored(shell: str) -> None:
    """The vi mode of a shell keeps what is after the cursor."""

    async def send(line: str) -> None:
        subprocess.run([shell, "-c", f"{line}rest of it"], check=True)

    result = await run_spooled(
        LocalTransport(), send, session_root=_root(), command="exit_code() { return 4; }; exit_code"
    )

    assert result.exit_code == 4


@pytest.mark.usefixtures("permissive_umask")
async def test_vanished_root_is_recreated(local_session_root) -> None:
    """A /tmp cleaned while the session ran costs the spool nothing it must keep."""
    root = Path(f"{local_session_root}handle")

    result = await run_spooled(
        LocalTransport(), _shell_line, session_root=_root(), command="printf ok"
    )

    assert (result.exit_code, result.stdout) == (0, "ok")
    assert stat.S_IMODE(root.lstat().st_mode) == 0o700
    assert len(list((root / "exec").iterdir())) == 1


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize(
    ("command", "exit_code"),
    [
        ('pwd; printf "%s" "$VALUE"', 0),
        ('pwd; printf "%s" "$VALUE" # a comment', 0),
        ('pwd; printf "%s" "$VALUE"; cd /; export VALUE=changed; exit 3', 3),
    ],
    ids=["plain", "comment", "exit"],
)
async def test_command_scope(local_session_root, tmp_path, shell, command, exit_code) -> None:
    """The shell that sources the command keeps its own directory, environment, and life."""
    directory = tmp_path / "a 'quoted' dir"
    directory.mkdir()
    value = "a 'b' $HOME\nc"
    after: list[str] = []

    async def send(line: str) -> None:
        script = f'VALUE=before; {line}; pwd; printf "%s" "$VALUE"'
        after.append(
            subprocess.run(
                [shell, "-c", script], check=True, capture_output=True, text=True, cwd=tmp_path
            ).stdout
        )

    result = await run_spooled(
        LocalTransport(),
        send,
        session_root=_root(),
        command=command,
        cwd=str(directory),
        env={"VALUE": value, "OTHER": ""},
    )

    assert (result.exit_code, result.stdout, result.stderr) == (
        exit_code,
        f"{directory}\n{value}",
        "",
    )
    assert result.command == command
    assert after == [f"{tmp_path}\nbefore"]


async def test_missing_directory_runs_nothing(local_session_root, tmp_path) -> None:
    """`run_spooled` does not run the command outside its directory."""
    result = await run_spooled(
        LocalTransport(),
        _shell_line,
        session_root=_root(),
        command="printf ran",
        cwd=str(tmp_path / "missing"),
        env={"A": "1"},
    )

    assert not result.ok
    assert result.stdout == ""
    assert "missing" in result.stderr


async def _run_in_bash(command: str, *, setup: str = ":", **scope: Any) -> CommandResult:
    """Run a command with a scope in a bash that has first run a line of setup."""

    async def send(line: str) -> None:
        subprocess.run(["bash", "-c", f"{setup}\n{line}\ntrue"], check=True)

    return await run_spooled(LocalTransport(), send, session_root=_root(), command=command, **scope)


@pytest.mark.parametrize(
    "command",
    [
        "shopt -s extglob\n[[ ab == +(a|b) ]] && echo !(*) >/dev/null; printf hi",
        "shopt -s expand_aliases\nalias greet='printf hi'\ngreet",
        "cat <<END\nhi\nEND",
        "printf hi # a comment",
    ],
    ids=["option", "alias", "heredoc", "comment"],
)
async def test_scoped_lines_run_one_by_one(local_session_root, command) -> None:
    """A scope must not change how the shell parses a command that works without one."""
    result = await _run_in_bash(command, cwd="/")

    assert (result.exit_code, result.stdout.strip(), result.stderr) == (0, "hi", "")


@pytest.mark.parametrize(
    "setup",
    ['cd() { builtin cd "$@" && ls -d .; }', "shopt -s expand_aliases\nalias cd='echo aliased'"],
    ids=["function", "alias"],
)
async def test_wrapped_cd_is_silent(local_session_root, setup) -> None:
    result = await _run_in_bash("pwd", setup=setup, cwd="/usr")

    assert (result.exit_code, result.stdout) == (0, "/usr\n")


async def test_empty_environment_scope(local_session_root) -> None:
    """An environment that turns out empty must not let `exit` end the session."""
    result = await _run_in_bash("exit 3", env={})

    assert result.exit_code == 3


@pytest.mark.parametrize("shell", ["sh", "bash", "zsh"])
@pytest.mark.parametrize("cwd", [None, "/"], ids=["sourced", "scoped"])
async def test_command_has_empty_input(local_session_root, shell, cwd) -> None:
    """A command that asks for input must not take the next command as its answer."""
    if shutil.which(shell) is None:
        pytest.skip(f"needs {shell}")
    after: list[str] = []

    async def send(line: str) -> None:
        after.append(
            subprocess.run(
                [shell], input=f"{line}\necho next\n", check=True, capture_output=True, text=True
            ).stdout
        )

    result = await run_spooled(
        LocalTransport(),
        send,
        session_root=_root(),
        command='read answer; echo "[$answer]"',
        cwd=cwd,
    )

    assert result.stdout == "[]\n"
    assert after == ["next\n"]


async def test_line_stays_out_of_history(local_session_root, tmp_path) -> None:
    """A shell set to ignore lines that start with a space saves only what the user typed."""
    history = tmp_path / "history"

    async def send(line: str) -> None:
        subprocess.run(
            ["bash", "--norc", "-i"],
            input=f"echo typed\n{line}\n",
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "HISTFILE": str(history), "HISTCONTROL": "ignorespace"},
        )

    await run_spooled(LocalTransport(), send, session_root=_root(), command="true")

    assert history.read_text() == "echo typed\n"


@pytest.mark.parametrize(
    ("exit_code", "alive"), [(1, True), (None, False), (1, TransportError("no answer"))]
)
async def test_other_failures_are_not_the_end_of_the_session(
    exit_code: int | None, alive: object
) -> None:
    """Only a host that answered can tell that the session is gone."""
    failure = TransportError("failed", exit_code=exit_code)
    is_alive = AsyncMock(side_effect=[alive])

    with pytest.raises(TransportError) as caught:
        await send_in_time(AsyncMock(side_effect=failure)(), "the command: true", is_alive)

    assert caught.value is failure
