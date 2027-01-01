# SPDX-License-Identifier: Apache-2.0
import asyncio
import os
import shlex
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from diavlos import DtachSession, MountSpec, SSHFSConfig
from diavlos.command import Command
from diavlos.exceptions import (
    MountConfigurationError,
    SessionExecutionError,
    SessionSetupError,
    TransportError,
)
from diavlos.mount import ResolvedMount
from diavlos.private_directory import private_root_command
from diavlos.registry import SessionRegistry
from diavlos.runtime import DtachStartCommand, RuntimeStatus
from diavlos.runtime.dtach import DtachPaths, DtachRuntime
from diavlos.session_root import session_root_path
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, Transport
from tests.unit.fakes import SHELLS, active_record, dtach_feed, registry_mock
from tests.unit.session.fakes import EventRegistry, RecordingMountManager, spooling_transport


@pytest.fixture
def mock_registry() -> MagicMock:
    return registry_mock()


@pytest.fixture
def mock_transport() -> MagicMock:
    return MagicMock(spec=Transport)


def test_dtach_session_init(mock_transport, mock_registry) -> None:
    session = DtachSession(
        transport=mock_transport,
        handle_id="h1",
        host="user@host",
        workspace="/work",
        registry=mock_registry,
    )
    assert session.transport == mock_transport
    assert session.handle_id == "h1"
    assert session.host == "user@host"
    assert session.socket_path == "/tmp/diavlos-session-h1/dtach/socket"
    assert session.fifo_path == "/tmp/diavlos-session-h1/dtach/fifo"
    assert session.log_path is None
    assert session.workspace == "/work"


async def test_dtach_session_run_cmd(mock_transport, mock_registry) -> None:
    session = DtachSession(
        mock_transport,
        handle_id="h1",
        host="user@host",
        workspace="/w",
        registry=mock_registry,
    )
    mock_transport.run.return_value = ""
    await session.run_cmd("ls")
    mock_transport.run.assert_called_once()
    args, _ = mock_transport.run.call_args
    assert args[0] == session._write_command("ls")


@pytest.mark.parametrize(
    "command",
    ["echo 'hi'", "printf -- '-n'", 'say "hello"', "a && rm -rf /", "trailing\\"],
)
async def test_run_cmd_is_verbatim(monkeypatch, tmp_path: Path, command: str) -> None:
    """A command reaches the FIFO unchanged, whatever quoting it contains."""
    fifo = tmp_path / "a fifo"
    os.mkfifo(fifo)
    session = _dtach_session(LocalTransport())
    monkeypatch.setattr(session, "paths", DtachPaths("socket", str(fifo), str(tmp_path / "ended")))

    with subprocess.Popen(["tail", "-f", fifo], stdout=subprocess.PIPE) as reader:
        try:
            await session.run_cmd(command)
            assert reader.stdout is not None
            assert reader.stdout.readline().decode() == f"{command}\n"
        finally:
            reader.kill()


async def test_run_cmd_without_reader(monkeypatch, tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    monkeypatch.setattr("diavlos.session.dtach_session.READER_POLLS", 1)
    session = _dtach_session(LocalTransport())
    monkeypatch.setattr(session, "paths", DtachPaths("socket", str(fifo), str(tmp_path / "ended")))

    with pytest.raises(SessionExecutionError, match="nothing reads its FIFO"):
        await session.run_cmd("true")


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("reader", ["none", "late", "ends"])
def test_write_never_waits_for_reader(monkeypatch, tmp_path: Path, shell: str, reader: str) -> None:
    """Over SSH nothing ends the command, so it must end by itself in every case."""
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    monkeypatch.setattr("diavlos.session.dtach_session.READER_POLLS", 20 if reader == "late" else 1)
    session = _dtach_session(MagicMock(spec=Transport))
    monkeypatch.setattr(session, "paths", DtachPaths("socket", str(fifo), str(tmp_path / "ended")))
    # Longer than the FIFO holds, so that the write is under way when its reader ends.
    line = "x" * 100_000 if reader == "ends" else "line"
    held = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK) if reader == "ends" else None

    with subprocess.Popen(
        [shell, "-c", session._write_command(line)], stdout=subprocess.PIPE, text=True
    ) as writer:
        try:
            if reader == "none":
                assert writer.communicate(timeout=5)[0] == "__DIAVLOS_NO_READER__"
                return
            with pytest.raises(subprocess.TimeoutExpired):
                writer.wait(0.3)
            if held is not None:
                os.close(held)
                assert writer.communicate(timeout=5)[0] == "__DIAVLOS_NO_READER__"
                return
            held = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            assert writer.communicate(timeout=5)[0] == ""
            assert os.read(held, 100) == b"line\n"
            os.close(held)
        finally:
            writer.kill()


async def test_an_ended_shell_gets_no_line(monkeypatch, tmp_path: Path) -> None:
    """The `tail` of macOS still reads then, and a line would end the dtach process."""
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    (tmp_path / "ended").touch()
    session = _dtach_session(LocalTransport())
    paths = DtachPaths("socket", str(fifo), str(tmp_path / "ended"))
    monkeypatch.setattr(session, "paths", paths)
    reader = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        with pytest.raises(SessionExecutionError, match="Session ended"):
            await session.run_cmd("true")
        with pytest.raises(BlockingIOError):
            os.read(reader, 1)
    finally:
        os.close(reader)


async def test_run_cmd_without_directory(monkeypatch, tmp_path: Path) -> None:
    """Any other failure isn't taken for an ended session."""
    session = _dtach_session(LocalTransport())
    paths = DtachPaths("socket", str(tmp_path / "missing" / "fifo"), str(tmp_path / "ended"))
    monkeypatch.setattr(session, "paths", paths)
    monkeypatch.setattr(session, "_is_alive", AsyncMock(return_value=True))

    with pytest.raises(TransportError):
        await session.run_cmd("true")


async def test_dtach_session_from_registry_data(mock_transport) -> None:
    data = {
        "handle_id": "h1",
        "host": "user@host",
        "workspace": "/work",
        "stop_timeout": 2,
        "session_root": {"path": "/tmp/diavlos-session-h1", "state": "planned"},
    }
    mock_registry = SessionRegistry()
    mock_registry.set_session("h1", data, SessionType.DTACH)
    session = await DtachSession.from_registry_data(data, mock_transport, mock_registry)
    assert isinstance(session, DtachSession)
    assert session.handle_id == "h1"
    assert session.host == "user@host"
    assert session.socket_path == "/tmp/diavlos-session-h1/dtach/socket"
    assert session.fifo_path == "/tmp/diavlos-session-h1/dtach/fifo"
    assert session.workspace == "/work"
    assert session.registry == mock_registry
    assert session.transport == mock_transport


async def test_create_registry_failure_cleanup(
    mock_transport: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed registry write happens before dtach or its paths exist."""
    registry = SessionRegistry()
    registry.set_session(
        "baseline",
        {
            "handle_id": "baseline",
            "host": None,
            "workspace": "/tmp",
            "stop_timeout": 2,
            "session_root": {"path": "/tmp/diavlos-session-baseline", "state": "planned"},
        },
        SessionType.DTACH,
    )

    monkeypatch.setattr(
        registry, "set_session", MagicMock(side_effect=OSError("registry write failed"))
    )
    mock_transport.run.return_value = ""

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(OSError, match="registry write failed"),
    ):
        await DtachSession.create(
            mock_transport,
            registry,
            workspace="/tmp",
        )

    assert registry.list_sessions() == ["baseline"]
    commands = [str(call_args.args[0]) for call_args in mock_transport.run.call_args_list]
    assert not any("mkfifo" in command or "dtach -n" in command for command in commands)


async def test_create_start_failure_cleanup(
    mock_transport: MagicMock,
) -> None:
    """A failed start removes the directories this attempt created, and rolls the record back."""
    registry = SessionRegistry()
    mock_transport.run.side_effect = [
        None,
        None,
        RuntimeError("dtach start failed"),
        "__DIAVLOS_DTACH_ABSENT__",
        None,
        None,
    ]

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(SessionSetupError, match="Failed to create dtach session"),
    ):
        await DtachSession.create(
            mock_transport,
            registry,
            workspace="/tmp",
        )

    commands = [str(call_args.args[0]) for call_args in mock_transport.run.call_args_list]
    assert commands[0] == private_root_command(PurePosixPath("/tmp/diavlos-session-new-handle"))
    assert commands[-2] == DtachRuntime._remove_root_command(session_root_path("new-handle"))
    assert commands[-1].endswith("rmdir -- /tmp/diavlos-session-new-handle; fi")
    assert registry.list_sessions(include_incomplete=True) == []


async def test_create_prepares_mounts_first(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch dtach FIFO/process mutation preceding public host mounts."""
    events: list[str] = []
    registry = EventRegistry(events)
    transport = MagicMock(spec=Transport)

    def run(command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "mkfifo" in rendered:
            record = registry.get_session("new-handle")
            assert record is not None
            assert record["data"]["runtime"]["state"] == "acquiring"
            events.append("fifo:create")
            return ""
        if isinstance(command, DtachStartCommand):
            record = registry.get_session("new-handle")
            assert record is not None
            assert record["data"]["runtime"]["state"] == "acquiring"
            events.append("runtime")
        return ""

    transport.run.side_effect = run
    monkeypatch.setattr("diavlos.session.lifecycle.MountManager", RecordingMountManager)

    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"):
        session = await DtachSession.create(
            transport,
            registry,
            workspace="/tmp",
            mounts=[MountSpec("/caller", "/session")],
            mount_config=SSHFSConfig("caller"),
        )

    assert events.index("state:creating") < events.index("mount")
    assert events.index("mount") < events.index("fifo:create") < events.index("runtime")
    assert events.index("runtime") < events.index("state:active")
    record = registry.get_session("new-handle")
    assert record is not None
    assert record["data"]["runtime"] == {
        "socket": "/tmp/diavlos-session-new-handle/dtach/socket",
        "state": "owned",
    }
    assert session.handle_id == "new-handle"


async def test_create_failure_releases_mounts(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch a failed dtach start orphaning its directory, mounts, or record."""
    events: list[str] = []
    registry = EventRegistry(events)
    transport = MagicMock(spec=Transport)
    creation_error = RuntimeError("dtach start failed")

    def run(command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "mkfifo" in rendered:
            return ""
        if isinstance(command, DtachStartCommand):
            events.append("runtime:start")
            raise creation_error
        if "__DIAVLOS_DTACH_ABSENT__" in rendered:
            return "__DIAVLOS_DTACH_ABSENT__"
        if rendered == DtachRuntime._remove_root_command(session_root_path("new-handle")):
            events.append("directory:release")
        return ""

    transport.run.side_effect = run
    monkeypatch.setattr("diavlos.session.lifecycle.MountManager", RecordingMountManager)

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(SessionSetupError, match="dtach session") as caught,
    ):
        await DtachSession.create(
            transport,
            registry,
            workspace="/tmp",
            mounts=[MountSpec("/caller", "/session")],
            mount_config=SSHFSConfig("caller"),
        )

    assert caught.value.__cause__ is creation_error
    assert caught.value.handle_id == "new-handle"
    assert events.index("runtime:start") < events.index("state:cleanup_pending")
    assert events.index("state:cleanup_pending") < events.index("directory:release")
    assert events.index("directory:release") < events.index("unmount")
    assert registry.get_session("new-handle") is None


async def test_registry_failure_prevents_mutation(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch dtach path, mount, or runtime mutation before provisional persistence."""
    events: list[str] = []
    registry = EventRegistry(events)
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "absent"
    monkeypatch.setattr("diavlos.session.lifecycle.MountManager", RecordingMountManager)

    monkeypatch.setattr(
        registry, "set_session", MagicMock(side_effect=OSError("registry unavailable"))
    )

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(OSError, match="registry unavailable"),
    ):
        await DtachSession.create(
            transport,
            registry,
            workspace="/tmp",
            mounts=[MountSpec("/caller", "/session")],
            mount_config=SSHFSConfig("caller"),
        )

    assert events == []
    assert all(
        "mkdir" not in call_.args[0] and not isinstance(call_.args[0], DtachStartCommand)
        for call_ in transport.run.call_args_list
    )
    assert registry.get_session("new-handle") is None


async def test_create_requires_typed_config(
    mock_transport,
    mock_registry,
) -> None:
    """Catch untyped SSHFS data reaching dtach registry or shell boundaries."""
    with pytest.raises(MountConfigurationError, match="SSHFSConfig"):
        await DtachSession.create(
            mock_transport,
            mock_registry,
            workspace="/tmp",
            mounts=[MountSpec("/caller", "/session")],
            mount_config={"source_host": "caller"},
        )

    mock_transport.run.assert_not_called()
    mock_registry.set_session.assert_not_called()


async def test_rebuild_reconciles_mounts(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch dtach reconstruction dropping resolved mount ownership."""
    events: list[str] = []
    registry = EventRegistry(events)
    mount = ResolvedMount(MountSpec("/caller", "/session"), "/session", state="owned")
    data = {
        "handle_id": "handle",
        "host": None,
        "workspace": "/tmp",
        "stop_timeout": 2,
        "mount_config": SSHFSConfig("caller").to_dict(),
        "mounts": [mount.to_dict()],
        "runtime": {"socket": "/tmp/diavlos-session-handle/dtach/socket", "state": "owned"},
        "session_root": {"path": "/tmp/diavlos-session-handle", "state": "planned"},
    }
    registry.set_session("handle", data, SessionType.DTACH)
    events.clear()
    monkeypatch.setattr("diavlos.session.session.MountManager", RecordingMountManager)

    session = await DtachSession.from_registry_data(data, MagicMock(spec=Transport), registry)

    assert events == ["reconcile"]
    assert session.handle_id == "handle"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("__DIAVLOS_DTACH_PRESENT__", RuntimeStatus.PRESENT),
        ("__DIAVLOS_DTACH_ABSENT__", RuntimeStatus.ABSENT),
    ],
)
async def test_status_probe(
    mock_transport,
    mock_registry,
    output: str,
    expected: RuntimeStatus,
) -> None:
    """Catch dtach status treating a leftover socket as a live process."""
    mock_transport.run.return_value = output
    session = DtachSession(
        mock_transport,
        handle_id="handle",
        host=None,
        workspace="/tmp",
        registry=mock_registry,
    )

    assert await session.runtime_status() is expected
    command = mock_transport.run.call_args.args[0]
    assert "timeout" in command
    assert "pgrep -f" in command
    assert "[d]tach" in command
    assert "[ -S" not in command


async def test_status_propagates_failure(mock_transport, mock_registry) -> None:
    """Catch pgrep transport failure being misclassified as an absent runtime."""
    error = TransportError("inspection failed")
    mock_transport.run.side_effect = error
    session = DtachSession(
        mock_transport,
        handle_id="handle",
        host=None,
        workspace="/tmp",
        registry=mock_registry,
    )

    with pytest.raises(TransportError) as caught:
        await session.runtime_status()

    assert caught.value is error


def _dtach_session(transport: Transport, *, keep_log: bool = False) -> DtachSession:
    """An active dtach session wired to a transport."""
    return DtachSession(
        transport,
        handle_id="handle",
        host=None,
        workspace="/tmp/workspace",
        registry=registry_mock(**{"get_session.return_value": active_record("handle")}),
        keep_log=keep_log,
    )


async def test_exec_cmd_non_zero_exit() -> None:
    """A failing command is a result, not an error."""
    transport = spooling_transport(exit_code="7", stdout="out", stderr="err")

    result = await _dtach_session(transport).exec_cmd("false")

    assert (result.exit_code, result.stdout, result.stderr) == (7, "out", "err")


@pytest.mark.parametrize("call", ["run_cmd", "start_job"])
async def test_ended_session_takes_nothing(monkeypatch: pytest.MonkeyPatch, call: str) -> None:
    """Opening a FIFO that nothing reads blocks, and neither call has a timeout."""
    monkeypatch.setattr("diavlos.session.spool.LIVENESS_CHECK_INTERVAL_SECONDS", 0.01)
    transport = MagicMock(spec=Transport)

    async def run(command: Any) -> str:
        if "write_polls" in str(command):
            await asyncio.Event().wait()
        return ""

    transport.run.side_effect = run
    session = _dtach_session(transport)
    monkeypatch.setattr(session, "runtime_status", AsyncMock(return_value=RuntimeStatus.ABSENT))

    async with asyncio.timeout(5):
        with pytest.raises(SessionExecutionError, match="Session ended before it took"):
            await getattr(session, call)("true")


async def test_exec_cmd_uses_fifo() -> None:
    """The wrapper reaches the shell reading the FIFO, so its state persists."""
    transport = spooling_transport()

    await _dtach_session(transport).exec_cmd("true")

    sent = [
        call_args.args[0]
        for call_args in transport.run.call_args_list
        if isinstance(call_args.args[0], str) and "write_polls" in call_args.args[0]
    ]
    assert len(sent) == 1
    assert ">>/tmp/diavlos-session-handle/dtach/fifo " in sent[0]
    assert "/tmp/diavlos-session-handle/exec/" in sent[0]


async def test_run_cmd_only_sends() -> None:
    """Unlike `exec_cmd()`, `run_cmd()` does not wait for the command or read its result."""
    transport = spooling_transport()

    result = await _dtach_session(transport).run_cmd("sleep 1")

    assert (
        result == "Command sent to dtach session via FIFO: /tmp/diavlos-session-handle/dtach/fifo"
    )
    assert transport.run.call_count == 1


async def test_capture_output() -> None:
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "first\nsecond\n"
    session = _dtach_session(transport, keep_log=True)

    assert await session.capture_output(lines=20) == "first\nsecond\n"

    transport.run.assert_called_once_with("tail -n 20 -- /tmp/diavlos-session-handle/dtach/log")


async def test_capture_output_without_log() -> None:
    """Dtach has no scrollback, so a session that kept no log has nothing to show."""
    transport = MagicMock(spec=Transport)

    with pytest.raises(SessionExecutionError, match="keeps no log"):
        await _dtach_session(transport).capture_output()

    transport.run.assert_not_called()


async def test_capture_output_unreadable_log() -> None:
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = TransportError("gone")
    session = _dtach_session(transport, keep_log=True)

    with pytest.raises(SessionExecutionError, match="Could not read the log"):
        await session.capture_output()


def test_start_command_tees_log() -> None:
    command = DtachStartCommand(
        "/tmp/s.sock", "/tmp/fifo", "/bin/sh", "/tmp/s.log", ended="/tmp/ended"
    )
    feed, shell = dtach_feed("/tmp/fifo"), "( trap : INT TERM; /bin/sh; : >| /tmp/ended )"
    inner = f"trap : INT TERM; {feed} | {shell} 2>&1 | tee -a /tmp/s.log"

    assert command.render() == f"dtach -n /tmp/s.sock /bin/sh -c {shlex.quote(inner)}"


@pytest.mark.parametrize("keep_log", [True, False])
def test_create_records_process(*, keep_log: bool) -> None:
    """The process is recorded by its derived socket before anything exists."""
    runtime = DtachRuntime(
        MagicMock(spec=Transport), SessionRegistry(), workspace="/tmp", keep_log=keep_log
    )

    planned = runtime.plan("handle")

    assert planned["keep_log"] is keep_log
    assert planned["runtime"] == {
        "socket": "/tmp/diavlos-session-handle/dtach/socket",
        "state": "planned",
    }


async def test_directory_is_created_as_acquiring() -> None:
    """A crash after the directory exists must leave a record that cleanup acts on."""
    registry = SessionRegistry()
    transport = MagicMock(spec=Transport)
    directory_states: list[str] = []

    def run(command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "mkfifo" in rendered:
            assert "mkfifo -m 600 -- /tmp/diavlos-session-new-handle/dtach/fifo" in rendered
            assert rendered.endswith(" && : > /tmp/diavlos-session-new-handle/dtach/log")
            assert rendered.startswith("umask 077; ")
            record = registry.get_session("new-handle")
            assert record is not None
            directory_states.append(record["data"]["runtime"]["state"])
        return ""

    transport.run.side_effect = run

    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"):
        await DtachSession.create(transport, registry, workspace="/tmp", keep_log=True)

    assert directory_states == ["acquiring"]


async def test_terminate_kills_first() -> None:
    """Terminate kills the process before it removes the directory."""
    events: list[str] = []
    registry = EventRegistry(events)
    transport = MagicMock(spec=Transport)

    def run(command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "__DIAVLOS_DTACH_PRESENT__" in rendered:
            return "__DIAVLOS_DTACH_PRESENT__"
        if "kill -s TERM" in rendered:
            events.append("process:release")
        elif rendered == DtachRuntime._remove_root_command(session_root_path("new-handle")):
            events.append("directory:release")
        return ""

    transport.run.side_effect = run
    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"):
        session = await DtachSession.create(transport, registry, workspace="/tmp")
    events.clear()

    await session.terminate()

    assert events == [
        "state:cleanup_pending",
        "process:release",
        "directory:release",
        "registry:delete",
    ]


@pytest.mark.parametrize(("kwargs", "expected"), [({}, 2), ({"stop_timeout": 5}, 5)])
async def test_terminate_uses_recorded_timeout(kwargs: dict[str, Any], expected: int) -> None:
    """The stop timeout chosen at creation is recorded and sets when release sends SIGKILL."""
    registry = SessionRegistry()
    transport = MagicMock(spec=Transport)
    kills: list[str] = []

    def run(command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "__DIAVLOS_DTACH_PRESENT__" in rendered:
            return "__DIAVLOS_DTACH_PRESENT__"
        if "kill -s TERM" in rendered:
            kills.append(rendered)
        return ""

    transport.run.side_effect = run
    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"):
        session = await DtachSession.create(transport, registry, workspace="/tmp", **kwargs)

    assert registry.get_session("new-handle")["data"]["stop_timeout"] == expected
    await session.terminate()

    assert kills == [DtachRuntime._kill_command(session.socket_path, expected)]


@pytest.mark.parametrize("stop_timeout", [-1, 1.5, True, "3"])
async def test_create_rejects_bad_timeout(stop_timeout: object) -> None:
    """A stop timeout is a whole number of seconds, zero or more."""
    registry = SessionRegistry()

    with pytest.raises(ValueError, match="stop_timeout"):
        await DtachSession.create(
            MagicMock(spec=Transport), registry, workspace="/tmp", stop_timeout=stop_timeout
        )

    assert registry.list_sessions(include_incomplete=True) == []


async def test_release_rejects_negative_timeout() -> None:
    """A tampered timeout is refused before any signal is sent."""
    registry = SessionRegistry()
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""
    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"):
        await DtachSession.create(transport, registry, workspace="/tmp")
    # Release reads the stored record, so the tampering goes there.
    registry.data["sessions"]["new-handle"]["data"]["stop_timeout"] = -1
    data = registry.get_session("new-handle")["data"]
    transport.run.reset_mock()

    with pytest.raises(SessionSetupError, match="stop_timeout"):
        await DtachRuntime.release(transport, registry, "new-handle", data)

    assert not any("kill -s" in str(call) for call in transport.run.call_args_list)
