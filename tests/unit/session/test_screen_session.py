# SPDX-License-Identifier: Apache-2.0
"""Tests for the GNU Screen session backend."""

import asyncio
import os
import re
import shlex
import shutil
import signal
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from diavlos import (
    Diavlos,
    LocalTransport,
    ScreenSession,
    SessionFactory,
    SessionSetupError,
    SessionStatus,
)
from diavlos.command import Command
from diavlos.exceptions import SessionCleanupError, SessionExecutionError, TransportError
from diavlos.registry import SessionRegistry
from diavlos.registry.schema import MAX_HANDLE_ID_LENGTH
from diavlos.runtime.screen import (
    STUFF_CHUNK,
    ScreenConnection,
    ScreenRuntime,
    ScreenStartCommand,
    escape_stuff,
    stuff_chunks,
)
from diavlos.session.job_files import JobPaths, launch_line
from diavlos.session.spool import SpoolPaths, _wrapper_line
from diavlos.session_root import session_root_path
from tests.unit.fakes import SHELLS
from tests.waiting import wait_until

needs_screen = pytest.mark.skipif(
    None in map(shutil.which, ("screen", "timeout", "pgrep")),
    reason="screen, its timeout, or pgrep missing",
)

needs_timeout = pytest.mark.skipif(
    shutil.which("timeout") is None,
    reason="timeout missing, as on macOS; a screen session needs it",
)


@pytest.fixture
def screen_session(mock_transport: MagicMock, mock_registry: MagicMock) -> ScreenSession:
    """Provide a ScreenSession configured for testing."""
    return ScreenSession(
        transport=mock_transport,
        handle_id="test-handle",
        host="user@host",
        session_name="test-session",
        workspace="/home/user/workspace",
        registry=mock_registry,
    )


def test_escape_stuff_escapes_screen_special_chars() -> None:
    """Screen stuff metacharacters are escaped before sending."""
    # Regression for issue #21: stuff expands $, ^, and \ before the shell sees them.
    assert escape_stuff(r"$HOME ^C C:\tmp") == r"\$HOME \^C C:\\tmp"


def test_chunk_stuff_splits_long_lines() -> None:
    """Long stuff payloads are split so screen does not drop them silently."""
    # Regression for issue #21: screen has a buffer of 768 bytes.
    line = "aé$^\\" * 130
    chunks = stuff_chunks(line, size=200)

    assert "".join(chunks) == escape_stuff(line)
    assert all(len(chunk.encode()) <= 200 for chunk in chunks)
    # No chunk ends in the middle of an escape sequence.
    assert all((len(chunk) - len(chunk.rstrip("\\"))) % 2 == 0 for chunk in chunks)
    assert stuff_chunks("") == [""]


def test_lines_of_diavlos_fit_in_one_chunk() -> None:
    """Chunks of two lines can mix, also those of two processes, which share no lock."""
    handle = "h" * MAX_HANDLE_ID_LENGTH
    root = session_root_path(handle)
    token = uuid.uuid4().hex
    lines = [
        _wrapper_line(SpoolPaths(root / "exec" / token, root)),
        launch_line(JobPaths(root / "jobs" / token, root)),
    ]

    assert [len(stuff_chunks(f"{line}\r", STUFF_CHUNK)) for line in lines] == [1, 1]


async def test_run_cmd_uses_private_screendir_and_escaped_chunks(
    mock_transport: MagicMock, screen_session: ScreenSession
) -> None:
    """run_cmd targets the private SCREENDIR and escapes/splits the payload."""
    mock_transport.run.return_value = ""
    long_command = "echo " + ("$HOME^" * 200)  # more than one chunk
    result = await screen_session.run_cmd(long_command)

    assert result == "Command sent to screen session: test-session"
    [command] = [call.args[0] for call in mock_transport.run.call_args_list]
    calls = command[command.index("SCREENDIR=") :].removesuffix(
        "; else printf __DIAVLOS_NO_SHELL__; fi"
    )
    calls = calls.split(" && ")
    # One screen call for each chunk: `-X` takes everything after it as one command, so two `stuff`
    # payloads in one call type nothing while screen still exits 0.
    assert len(calls) >= 2
    for command in calls:
        assert command.startswith("SCREENDIR=")
        assert "/tmp/diavlos-session-test-handle/screen" in command
        assert "-S 'test-session'" in command or "-S test-session" in command
        assert command.count("-X") == 1
        assert "-X stuff" in command
    # Dangerous characters are escaped for screen stuff; the Enter key rides with the last chunk.
    assert "\\$HOME\\^" in calls[0]
    assert calls[-1].endswith("\r'")


async def test_interactive_shell_uses_private_screendir(
    mock_transport: MagicMock,
    screen_session: ScreenSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Interactive attach runs in the session's private SCREENDIR, in place of the shell."""
    program = tmp_path / "screen"
    program.write_text('#!/bin/sh\necho "$$ $SCREENDIR $*"\n')
    program.chmod(0o700)
    monkeypatch.setattr(ScreenRuntime, "executable", str(program))

    await screen_session.interactive_shell()

    command = mock_transport.interactive.call_args.args[0]
    result = subprocess.run(
        ["/bin/sh", "-c", f"echo $$; {command}"], capture_output=True, text=True, check=False
    )
    shell_pid, _, attached = result.stdout.partition("\n")
    assert attached == (
        f"{shell_pid} /tmp/diavlos-session-test-handle/screen -S test-session -r\n"
    ), result.stderr


async def test_capture_output_hardcopies_in_private_screendir(
    mock_transport: MagicMock, screen_session: ScreenSession
) -> None:
    """Capture uses hardcopy -h in the private SCREENDIR and tails the file."""
    mock_transport.run.return_value = "hello\n"

    output = await screen_session.capture_output(lines=20)

    assert output == "hello\n"
    command = mock_transport.run.call_args.args[0]
    assert "hardcopy" in command
    assert "-h" in command
    assert "/tmp/diavlos-session-test-handle/screen/hardcopy" in command
    assert "tail -n 20" in command


def test_validate_session_name_rejects_unsafe_names() -> None:
    """Names that can confuse shell/screen handling are rejected."""
    for name in ["", "has space", "has/slash", "has\\slash", "bad\nname"]:
        with pytest.raises(SessionSetupError):
            ScreenRuntime.validate_session_name(name)


def test_validate_session_name_rejects_a_name_too_long_for_the_socket() -> None:
    """The socket path, `<SCREENDIR>/<pid>.<name>`, must fit in a socket address."""
    screen_dir = ScreenRuntime.session_directory("12345678-1234-1234-1234-123456789012")
    longest = "a" * 34

    ScreenRuntime.validate_session_name(longest)
    assert len(f"{screen_dir}/4194304.{longest}") == 107
    with pytest.raises(SessionSetupError, match="longer than 34"):
        ScreenRuntime.validate_session_name(longest + "a")


def test_validate_session_name_counts_the_bytes_of_undecodable_text() -> None:
    """Python holds a byte of an argument that isn't UTF-8 as a surrogate escape."""
    ScreenRuntime.validate_session_name(os.fsdecode(b"\xe9" * 34))
    with pytest.raises(SessionSetupError, match="longer than 34"):
        ScreenRuntime.validate_session_name(os.fsdecode(b"\xe9" * 35))


@pytest.fixture
def replace_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Return a function that sets what `screen -dm` does. Other commands run the real screen."""

    def replace(start: str) -> None:
        program = tmp_path / "screen"
        program.write_text(
            f"#!/bin/sh\nreal={shutil.which('screen')}\n"
            f'case " $* " in *" -dm "*)\n{start}\nexit 0 ;;\nesac\nexec "$real" "$@"\n'
        )
        program.chmod(0o755)
        monkeypatch.setattr(ScreenRuntime, "executable", str(program))

    return replace


def _late(seconds: float) -> str:
    return f'(sleep {seconds}; exec "$real" "$@") >/dev/null 2>&1 &'


def _screen_runs(session_name: str) -> bool:
    found = subprocess.run(["pgrep", "-f", f"SCREEN -S {session_name} "], check=False)
    return found.returncode == 0


@needs_screen
async def test_start_that_fails_silently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    short_session_root_parent: Path,
    replace_start: Callable[[str], None],
) -> None:
    """`screen -dm` exits with 0 before the detached process has a socket."""
    replace_start(":")
    monkeypatch.setattr(ScreenRuntime, "_start_polls", 2, raising=False)
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    with pytest.raises(SessionSetupError, match="did not start") as caught:
        await diavlos.create_session("screen", session_name="s", workspace=str(tmp_path))

    assert (caught.value.failed_step, caught.value.cleanup_error) == ("runtime", None)
    assert diavlos.list_sessions(include_incomplete=True) == []
    assert list(short_session_root_parent.iterdir()) == []


@needs_screen
@pytest.mark.usefixtures("short_session_root_parent")
async def test_start_that_takes_a_moment(
    tmp_path: Path, replace_start: Callable[[str], None]
) -> None:
    replace_start(_late(0.5))
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    session = await diavlos.create_session("screen", session_name="s", workspace=str(tmp_path))
    try:
        assert (await session.exec_cmd("pwd", timeout=30)).stdout == f"{tmp_path}\n"
    finally:
        await session.terminate()


@needs_screen
async def test_quit_of_a_stopped_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_session_root_parent: Path
) -> None:
    """A screen process that doesn't answer keeps its record, and doesn't hold the caller."""
    del short_session_root_parent
    monkeypatch.setattr(ScreenRuntime, "_runtime_timeout_seconds", 1)
    diavlos = Diavlos(LocalTransport(), SessionFactory())
    name = f"diavlos-{uuid.uuid4().hex[:8]}"
    session = await diavlos.create_session("screen", session_name=name, workspace=str(tmp_path))
    found = subprocess.check_output(["pgrep", "-f", f"SCREEN -S {name} "], text=True)
    server = int(found.split()[0])
    os.kill(server, signal.SIGSTOP)
    try:
        async with asyncio.timeout(30):
            with pytest.raises(SessionCleanupError):
                await session.terminate(kill_children=False)
        assert diavlos.list_sessions(include_incomplete=True) == [session.handle_id]
    finally:
        os.kill(server, signal.SIGCONT)
        await diavlos.cleanup_session(session.handle_id)

    assert not _screen_runs(name)
    assert diavlos.list_sessions(include_incomplete=True) == []


@needs_screen
async def test_session_lives_as_long_as_its_shell(
    tmp_path: Path, short_session_root_parent: Path
) -> None:
    """Only a recorded shell that screen no longer runs shows that the session has ended."""
    diavlos = Diavlos(LocalTransport(), SessionFactory())
    name = f"diavlos-{uuid.uuid4().hex[:8]}"
    session = await diavlos.create_session("screen", session_name=name, workspace=str(tmp_path))
    try:
        [recorded] = short_session_root_parent.glob("*/screen/shell")
        assert (await session.exec_cmd("echo $$ $WINDOW", timeout=30)).stdout == (
            recorded.read_text()
        )

        recorded.unlink()
        assert await diavlos.session_status(session.handle_id) is SessionStatus.ACTIVE
        assert (await session.exec_cmd("echo hi", timeout=30)).stdout == "hi\n"

        # A process that runs, but isn't a child of screen.
        recorded.write_text(f"{os.getpid()} 0\n")
        assert await diavlos.session_status(session.handle_id) is SessionStatus.VANISHED
        with pytest.raises(SessionExecutionError, match="Session ended before it took"):
            await session.run_cmd("true")
        assert _screen_runs(name)
    finally:
        await diavlos.terminate_session(session.handle_id)

    assert not _screen_runs(name)
    assert list(short_session_root_parent.iterdir()) == []


@needs_screen
@pytest.mark.usefixtures("short_session_root_parent")
async def test_session_without_pgrep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without pgrep, nothing shows that the shell has ended, so the session still works."""
    diavlos = Diavlos(LocalTransport(), SessionFactory())
    name = f"diavlos-{uuid.uuid4().hex[:8]}"
    session = await diavlos.create_session("screen", session_name=name, workspace=str(tmp_path))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(ScreenRuntime, "pgrep_executable", "/nonexistent/pgrep")
            assert (await session.exec_cmd("echo ok", timeout=30)).stdout == "ok\n"
            assert await diavlos.session_status(session.handle_id) is SessionStatus.ACTIVE
    finally:
        await session.terminate()


@needs_screen
@pytest.mark.usefixtures("short_session_root_parent")
async def test_capture_of_a_closed_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An earlier capture is never returned for a window that is gone."""
    config = tmp_path / "screenrc"
    config.write_text("screen -t mine sleep 600\n")
    monkeypatch.setenv("SCREENRC", str(config))
    diavlos = Diavlos(LocalTransport(), SessionFactory())
    name = f"diavlos-{uuid.uuid4().hex[:8]}"
    session = await diavlos.create_session("screen", session_name=name, workspace=str(tmp_path))
    try:
        await session.capture_output()
        await session.run_cmd("exit")

        async def ended() -> bool:
            return await diavlos.session_status(session.handle_id) is SessionStatus.VANISHED

        await wait_until(ended, description="the end of the shell")
        with pytest.raises(SessionExecutionError, match="Could not capture"):
            await session.capture_output()
    finally:
        await diavlos.terminate_session(session.handle_id)


@needs_screen
async def test_capture_waits_for_a_slow_screen(
    tmp_path: Path, short_session_root_parent: Path
) -> None:
    """`screen -X` returns before screen acts, and captures at the same time share no file."""
    diavlos = Diavlos(LocalTransport(), SessionFactory())
    name = f"diavlos-{uuid.uuid4().hex[:8]}"
    session = await diavlos.create_session("screen", session_name=name, workspace=str(tmp_path))
    found = subprocess.check_output(["pgrep", "-f", f"SCREEN -S {name} "], text=True)
    server = int(found.split()[0])
    try:
        await session.exec_cmd("echo shown > /dev/tty", timeout=30)
        os.kill(server, signal.SIGSTOP)
        captures = asyncio.gather(*(session.capture_output() for _ in range(5)))
        await asyncio.sleep(0.5)
        os.kill(server, signal.SIGCONT)

        assert all("shown" in output for output in await captures)
        assert list(short_session_root_parent.glob("*/screen/hardcopy*")) == []
    finally:
        os.kill(server, signal.SIGCONT)
        await session.terminate()


async def test_long_line_fits_in_the_arguments_of_a_process(
    mock_transport: MagicMock, screen_session: ScreenSession
) -> None:
    """Linux allows 128 KiB for one argument, and quotes grow with each level of quoting."""
    mock_transport.run.return_value = ""

    await screen_session.run_cmd("'" * 110_000)

    commands = [call.args[0] for call in mock_transport.run.call_args_list]
    assert max(len(shlex.quote(command)) for command in commands) < 128 * 1024
    assert sum(command.count("-X stuff") for command in commands) == 153


@pytest.mark.skipif(shutil.which("timeout") is None, reason="timeout missing")
async def test_quit_that_hangs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    screen = tmp_path / "screen"
    screen.write_text('#!/bin/sh\n[ "$1" = -ls ] && exit 1\nexec sleep 60\n')
    screen.chmod(0o755)
    monkeypatch.setattr(ScreenRuntime, "executable", str(screen))
    monkeypatch.setattr(ScreenRuntime, "_runtime_timeout_seconds", 1)

    async with asyncio.timeout(20):
        await ScreenRuntime.kill(ScreenConnection(LocalTransport(), "h", str(tmp_path)), "work")


@pytest.mark.parametrize(("status", "gone"), [(1, True), (124, False), (127, False)])
async def test_only_a_missing_session_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, *, gone: bool
) -> None:
    """A listing that ran out of time says nothing about the session."""
    screen = tmp_path / "screen"
    screen.write_text(f'#!/bin/sh\n[ "$1" != -ls ] || exit {status}\n')
    screen.chmod(0o755)
    limit = tmp_path / "limit"
    limit.write_text('#!/bin/sh\nshift\nexec "$@"\n')
    limit.chmod(0o755)
    monkeypatch.setattr(ScreenRuntime, "executable", str(screen))
    monkeypatch.setattr(ScreenRuntime, "timeout_executable", str(limit))
    connection = ScreenConnection(LocalTransport(), "h", str(tmp_path))

    if gone:
        await ScreenRuntime.kill(connection, "work")
    else:
        with pytest.raises(TransportError) as caught:
            await ScreenRuntime.kill(connection, "work")
        assert caught.value.exit_code == status


class _SlowTransport(LocalTransport):
    """Lets the late session appear just before the directory of its socket is removed."""

    def __init__(self, parent: Path) -> None:
        self.parent = parent

    async def run(self, command: str | Command) -> str:
        if "rmdir" in self._resolve(command) and list(self.parent.glob("*/screen")):
            await wait_until(
                lambda: bool(list(self.parent.glob("*/screen/*.*"))), description="the socket"
            )
        return await super().run(command)


@needs_screen
@pytest.mark.parametrize("during_rollback", [True, False])
async def test_start_that_is_too_late(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    short_session_root_parent: Path,
    replace_start: Callable[[str], None],
    *,
    during_rollback: bool,
) -> None:
    """The rollback ends a session that appears during it, and one that comes later can't start."""
    replace_start(_late(0.7))
    monkeypatch.setattr(ScreenRuntime, "_start_polls", 0, raising=False)
    name = f"diavlos-{uuid.uuid4().hex[:8]}"
    transport = _SlowTransport(short_session_root_parent) if during_rollback else LocalTransport()
    diavlos = Diavlos(transport, SessionFactory())

    try:
        with pytest.raises(SessionSetupError, match="did not start") as caught:
            await diavlos.create_session("screen", session_name=name, workspace=str(tmp_path))
        await asyncio.sleep(1)

        assert caught.value.cleanup_error is None
        assert not _screen_runs(name)
        assert list(short_session_root_parent.iterdir()) == []
        assert diavlos.list_sessions(include_incomplete=True) == []
    finally:
        subprocess.run(["pkill", "-f", f"SCREEN -S {name} "], check=False)


def test_runtime_plan_records_owned_session_name(mock_transport: MagicMock) -> None:
    """Planning records the screen session and owner handle."""
    registry = MagicMock(spec=SessionRegistry)
    runtime = ScreenRuntime(
        mock_transport,
        registry,
        session_name="work",
        workspace="/srv/project",
        host="user@host",
    )

    data = runtime.plan("handle-1")

    assert data["handle_id"] == "handle-1"
    assert data["host"] == "user@host"
    assert data["session_name"] == "work"
    assert data["workspace"] == "/srv/project"
    assert data["runtime"]["session_name"] == "work"
    assert data["runtime"]["state"] == "planned"


async def test_probe_scoped_to_private_screendir(mock_transport: MagicMock) -> None:
    """Probe checks only the session's private SCREENDIR (no prefix collisions)."""
    connection = ScreenConnection(
        transport=mock_transport,
        owner="test-handle",
        screen_dir="/tmp/diavlos-session-test-handle/screen",
    )
    mock_transport.run.return_value = "__DIAVLOS_SCREEN_PRESENT__\n"

    status = await ScreenRuntime.probe(connection, "test-session")

    command = mock_transport.run.call_args.args[0]
    assert "SCREENDIR=/tmp/diavlos-session-test-handle/screen" in command
    assert "-ls" in command
    assert "test-session" in command
    # A killed session shows as `Dead ???` and still exits 0, so the listing is read as well.
    assert "(Dead" in command
    assert status.name == "PRESENT"


async def test_find_process_sessions_reads_the_window_shells(mock_transport: MagicMock) -> None:
    """Child-process lookup reads the window shells of the private screen session."""
    mock_transport.run.side_effect = ["__DIAVLOS_SCREEN_PRESENT__\n", "4242\n5151\n"]

    sessions = await ScreenRuntime._find_process_sessions(
        {"handle_id": "test-handle", "session_name": "test-session"}, mock_transport
    )

    assert sessions == [4242, 5151]
    command = mock_transport.run.call_args.args[0]
    assert ScreenRuntime._process_pattern("/tmp/diavlos-session-test-handle/screen") in command
    assert "pgrep" in command
    assert "-P" in command


@needs_timeout
@pytest.mark.parametrize("shell", SHELLS)
def test_windows_ignore_the_names_of_the_sockets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """A file such as `1.name` must not lead to the children of init, which a release would kill.

    The fake `pgrep` only prints, so no process is looked up, and nothing is signalled.
    """
    screen_dir = tmp_path / "screen"
    screen_dir.mkdir()
    for name in ("0.zero", "1.lower", "1388000.work"):
        (screen_dir / name).touch()
    calls = tmp_path / "calls"
    pgrep = tmp_path / "pgrep"
    pgrep.write_text(
        f'#!/bin/sh\necho "$*" >> {calls}\n'
        f'case "$1" in -P) echo 4242;; *) echo {os.getpid()};; esac\n'
    )
    pgrep.chmod(0o755)
    monkeypatch.setattr(ScreenRuntime, "pgrep_executable", str(pgrep))
    command = ScreenRuntime._windows_command(str(screen_dir))
    assert "pkill" not in command

    output = subprocess.check_output([shell, "-c", command], text=True)

    assert output == "4242\n"
    assert calls.read_text().splitlines()[1:] == [f"-P {os.getpid()}"]


def test_process_pattern() -> None:
    """Only the process that Diavlos started for this SCREENDIR matches."""
    start = ScreenStartCommand("/tmp/diavlos-session-h/screen", "work", "/w")
    [_, _, arguments] = start.render().partition(" screen ")
    line = " ".join(shlex.split(arguments))
    pattern = re.compile(ScreenRuntime._process_pattern("/tmp/diavlos-session-h/screen"))

    assert pattern.search(f"SCREEN {line}")
    assert pattern.search(f"/opt/bin/SCREEN {line}")
    for other in (
        "/sbin/init splash",
        "/usr/lib/systemd/systemd --user",
        "SCREEN -S work -dm /bin/bash",
        f"SCREEN {line.replace('session-h', 'session-other')}",
        line.partition("-dm ")[2],  # the shell of the session
        f"/bin/sh -c pgrep -f -- {pattern.pattern}",
    ):
        assert not pattern.search(other), other


@pytest.mark.parametrize("ids", [[0], [1], [4242, 1]])
async def test_kill_refuses_the_session_of_init(mock_transport: MagicMock, ids: list[int]) -> None:
    with pytest.raises(SessionSetupError, match="Refused to kill"):
        await ScreenRuntime.kill_process_sessions(mock_transport, ids)

    mock_transport.run.assert_not_called()


@needs_timeout
@pytest.mark.parametrize(
    ("found", "windows", "lives"),
    [
        pytest.param(True, "4242", True, id="shell"),
        pytest.param(True, "5151", False, id="other-window"),
        pytest.param(True, "", False, id="no-window"),
        pytest.param(False, "", True, id="unknown-command-line"),
    ],
)
def test_shell_condition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, found: bool, windows: str, lives: bool
) -> None:
    """Only a screen process that was found, and doesn't run the shell, shows its end."""
    (tmp_path / "shell").write_text("4242 0\n")
    pgrep = tmp_path / "pgrep"
    search = f"echo {os.getpid()}" if found else "exit 1"
    children = f"echo {windows}" if windows else "exit 1"
    pgrep.write_text(f'#!/bin/sh\ncase "$1" in -P) {children};; *) {search};; esac\n')
    pgrep.chmod(0o755)
    monkeypatch.setattr(ScreenRuntime, "pgrep_executable", str(pgrep))

    condition = ScreenRuntime.shell_condition(str(tmp_path))

    script = f"if {condition}; then echo True; else echo False; fi"
    assert subprocess.check_output(["sh", "-c", script], text=True) == f"{lives}\n"


async def test_find_process_sessions_is_empty_when_the_session_is_absent(
    mock_transport: MagicMock,
) -> None:
    """Nothing is looked up once the screen session is gone."""
    mock_transport.run.return_value = "__DIAVLOS_SCREEN_ABSENT__\n"

    sessions = await ScreenRuntime._find_process_sessions(
        {"handle_id": "test-handle", "session_name": "test-session"}, mock_transport
    )

    assert sessions == []


async def test_kill_quits_session_in_private_screendir(mock_transport: MagicMock) -> None:
    """Kill targets the owned session inside the private SCREENDIR."""
    connection = ScreenConnection(
        transport=mock_transport,
        owner="test-handle",
        screen_dir="/tmp/diavlos-session-test-handle/screen",
    )
    mock_transport.run.return_value = ""

    await ScreenRuntime.kill(connection, "test-session")

    command = mock_transport.run.call_args.args[0]
    assert "SCREENDIR=/tmp/diavlos-session-test-handle/screen" in command
    assert "-X quit" in command
    assert "test-session" in command
    # The wait stops on a dead socket too, which `screen -ls` still reports as present.
    assert "(Dead" in command
