# SPDX-License-Identifier: Apache-2.0
"""Tests for the TmuxSession class."""

import asyncio
from pathlib import Path
from typing import Never
from unittest.mock import MagicMock, patch

import pytest

from diavlos import MountSpec, SSHFSConfig, TmuxSession
from diavlos.command import Command
from diavlos.exceptions import (
    ForwardSetupError,
    MountConfigurationError,
    SessionCleanupError,
    SessionSetupError,
    SessionStateError,
    SessionTimeoutError,
    TransportError,
)
from diavlos.forward import ForwardSpec, ResolvedForward
from diavlos.host_fallbacks import timeout_fallback
from diavlos.mount import ResolvedMount
from diavlos.registry import SessionRegistry
from diavlos.runtime import RuntimeStatus
from diavlos.runtime.tmux import TmuxConnection, TmuxRuntime
from diavlos.session import SessionFactory
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, Transport
from tests.unit.fakes import registry_mock
from tests.unit.forward.fakes import tmux_registry
from tests.unit.session.fakes import EventRegistry, RecordingMountManager, spooling_transport


@pytest.fixture
def mock_registry() -> MagicMock:
    """Fixture that provides a mock SessionRegistry.

    Returns:
        A MagicMock instance simulating SessionRegistry.
    """
    return registry_mock()


@pytest.fixture
def mock_transport() -> MagicMock:
    """Fixture that provides a mock Transport.

    Returns:
        A MagicMock instance simulating Transport.
    """
    return MagicMock(spec=Transport)


@pytest.fixture
def tmux_session(mock_transport: MagicMock, mock_registry: MagicMock) -> TmuxSession:
    """Fixture that provides a TmuxSession instance configured for testing.

    Args:
        mock_transport: The mock transport fixture.
        mock_registry: The mock registry fixture.

    Returns:
        An instance of TmuxSession.
    """
    return TmuxSession(
        transport=mock_transport,
        handle_id="test-handle",
        host="user@host",
        session_name="test-session",
        workspace="/home/user/workspace",
        registry=mock_registry,
    )


def test_tmux_session_init(tmux_session: TmuxSession, mock_transport: MagicMock) -> None:
    """Test that TmuxSession initializes correctly.

    Args:
        tmux_session: The tmux session fixture.
        mock_transport: The mock transport fixture.
    """
    assert tmux_session.transport == mock_transport
    assert tmux_session.handle_id == "test-handle"
    assert tmux_session.host == "user@host"
    assert tmux_session.session_name == "test-session"
    assert tmux_session.workspace == "/home/user/workspace"


async def test_run_cmd(mock_transport: MagicMock, tmux_session: TmuxSession) -> None:
    """Test that run_cmd sends the correct command to tmux via transport.

    Args:
        mock_transport: Mock for transport.
        tmux_session: The tmux session fixture.
    """
    result = await tmux_session.run_cmd("echo hello")
    assert result == "Command sent to tmux session: test-session"
    mock_transport.run.assert_called_once_with(
        TmuxRuntime.bounded(
            TmuxRuntime.targeted_command(
                "test-session",
                "send-keys",
                "-l",
                "--",
                "\v\x15echo hello\r",
                owner="test-handle",
                pane=True,
                leave_mode=True,
            )
        )
    )


async def test_interactive_shell(mock_transport: MagicMock, tmux_session: TmuxSession) -> None:
    """Test that interactive_shell calls the correct transport command to attach to tmux.

    Args:
        mock_transport: Mock for transport.
        tmux_session: The tmux session fixture.
    """
    await tmux_session.interactive_shell()
    mock_transport.interactive.assert_called_once_with(
        TmuxRuntime.targeted_command(
            "test-session", "attach", owner="test-handle", replace_shell=True
        )
    )


async def test_sync_local_to_remote(mock_transport: MagicMock, tmux_session: TmuxSession) -> None:
    """Test that sync_local_to_remote uses transport to transfer files to the remote host.

    Args:
        mock_transport: Mock for transport.
        tmux_session: The tmux session fixture.
    """
    await tmux_session.sync_local_to_remote("/local/path", "/remote/path")
    mock_transport.push.assert_called_once_with("/local/path", "/remote/path")


async def test_sync_remote_to_local(mock_transport: MagicMock, tmux_session: TmuxSession) -> None:
    """Test that sync_remote_to_local uses transport to transfer files from the remote host.

    Args:
        mock_transport: Mock for transport.
        tmux_session: The tmux session fixture.
    """
    await tmux_session.sync_remote_to_local("/remote/path", "/local/path")
    mock_transport.pull.assert_called_once_with("/remote/path", "/local/path")


async def test_terminate_records_pending_first(
    mock_transport: MagicMock,
    tmp_path,
) -> None:
    """Catch tmux termination killing the runtime before durable cleanup intent."""
    events: list[str] = []
    registry = EventRegistry(events)
    registry.set_session(
        "test-handle",
        {
            "handle_id": "test-handle",
            "host": None,
            "session_name": "test-session",
            "workspace": "/home/user/workspace",
            "session_root": {"path": "/tmp/diavlos-session-test-handle", "state": "planned"},
        },
        SessionType.TMUX,
    )
    events.clear()

    def run(command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "__DIAVLOS_TMUX_PRESENT__" in rendered:
            return "__DIAVLOS_TMUX_PRESENT__"
        if "list-panes" in rendered or "/jobs/*" in rendered:
            return ""
        assert rendered == TmuxRuntime.bounded(
            TmuxRuntime.targeted_command("test-session", "kill-session", owner="test-handle")
        )
        events.append("runtime:release")
        return ""

    mock_transport.run.side_effect = run
    session = TmuxSession(
        transport=mock_transport,
        handle_id="test-handle",
        host="user@host",
        session_name="test-session",
        workspace="/home/user/workspace",
        registry=registry,
    )

    await session.terminate()

    assert events == [
        "state:cleanup_pending",
        "runtime:release",
        "registry:delete",
    ]
    assert registry.get_session("test-handle") is None


async def test_tmux_session_from_registry() -> None:
    t = LocalTransport()
    r = SessionRegistry()
    data = {
        "handle_id": "handle-1",
        "host": "local",
        "session_name": "test-sess",
        "workspace": "/ws",
        "session_root": {"path": "/tmp/diavlos-session-handle-1", "state": "planned"},
    }
    r.set_session("handle-1", data, SessionType.TMUX)

    factory = SessionFactory()
    assert SessionType.TMUX in factory._session_classes

    session = await TmuxSession.from_registry_data(data, t, r)
    assert session.handle_id == "handle-1"
    assert session.session_name == "test-sess"


async def test_create_registry_failure_cleanup(
    mock_transport: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed registry write happens before tmux starts, so nothing is orphaned."""
    registry = SessionRegistry()
    registry.set_session(
        "baseline",
        {
            "handle_id": "baseline",
            "host": None,
            "session_name": "s",
            "workspace": "/tmp",
            "session_root": {"path": "/tmp/diavlos-session-baseline", "state": "planned"},
        },
        SessionType.TMUX,
    )

    monkeypatch.setattr(
        registry, "set_session", MagicMock(side_effect=OSError("registry write failed"))
    )
    mock_transport.run.return_value = "1"

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(OSError, match="registry write failed"),
    ):
        await TmuxSession.create(
            mock_transport,
            registry,
            session_name="diavlos-new",
            workspace="/tmp/diavlos-new",
        )

    assert registry.list_sessions() == ["baseline"]
    assert not any(
        "kill-session" in str(call_args) for call_args in mock_transport.run.call_args_list
    )


async def test_create_start_failure_cleanup(mock_transport: MagicMock) -> None:
    """A failed creation command rolls the provisional record back."""
    registry = SessionRegistry()
    creation_error = RuntimeError("tmux create failed")
    mock_transport.run.side_effect = ["1", creation_error, "__DIAVLOS_TMUX_ABSENT__"]

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(SessionSetupError, match="Failed to create tmux session"),
    ):
        await TmuxSession.create(
            mock_transport,
            registry,
            session_name="diavlos-new",
            workspace="/tmp/diavlos-new",
        )

    assert registry.list_sessions(include_incomplete=True) == []
    assert not any(
        "kill-session" in str(call_args) for call_args in mock_transport.run.call_args_list
    )


async def test_create_rejects_existing_session(
    mock_transport: MagicMock,
    mock_registry: MagicMock,
) -> None:
    """A caller-owned tmux session survives a rejected create request."""
    mock_transport.run.return_value = "0"
    mock_transport.call_time_limit.return_value = None

    with pytest.raises(SessionSetupError, match="already exists"):
        await TmuxSession.create(
            mock_transport,
            mock_registry,
            session_name="caller-session",
            workspace="/tmp/workspace",
        )

    mock_transport.run.assert_called_once()
    assert mock_transport.run.call_args.args[0].endswith(
        "tmux -V 2>/dev/null; timeout 5 tmux has-session -t =caller-session >/dev/null 2>&1; "
        "tmux_status=$?; printf '%s' \"$tmux_status\""
    )
    mock_registry.delete_session.assert_not_called()


@pytest.mark.usefixtures("local_session_root")
@pytest.mark.parametrize("hangs", ["new-session", "kill-session"])
async def test_server_that_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hangs: str
) -> None:
    """A server that gets stuck in the start or the end of a session doesn't hold the caller."""
    tmux = tmp_path / "tmux"
    tmux.write_text(
        '#!/bin/sh\n[ "$1" != -u ] || shift\n'
        f'[ "$1" != {hangs} ] || exec sleep 60\n'
        'case "$1" in -V) echo "tmux 3.6";; has-session) exit 1;; '
        'display-message) echo "\\$1 work $(cat "$0.owner")";; esac\n'
    )
    tmux.chmod(0o755)
    monkeypatch.setattr(TmuxRuntime, "executable", str(tmux))
    monkeypatch.setattr(TmuxRuntime, "_start_timeout_seconds", 1)
    monkeypatch.setattr(TmuxRuntime, "_runtime_timeout_seconds", 1)

    async with asyncio.timeout(20):
        if hangs == "new-session":
            (tmp_path / "tmux.owner").write_text("other")
            runtime = TmuxRuntime(
                LocalTransport(), SessionRegistry(), session_name="work", workspace="/"
            )
            with pytest.raises(TransportError, match="tmux did not answer"):
                await runtime.acquire("h", [])
        else:
            (tmp_path / "tmux.owner").write_text("h")
            with pytest.raises(TransportError, match="tmux did not answer"):
                await TmuxRuntime.kill(TmuxConnection(LocalTransport(), "h"), "work")


async def test_server_that_stops_answering_after_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session exists, so it is created without a record of its terminal."""
    tmux = tmp_path / "tmux"
    tmux.write_text('#!/bin/sh\ncase " $* " in *" display-message "*) exec sleep 60 ;; esac\n')
    tmux.chmod(0o755)
    monkeypatch.setattr(TmuxRuntime, "executable", str(tmux))
    monkeypatch.setattr(TmuxRuntime, "_runtime_timeout_seconds", 1)
    runtime = TmuxRuntime(
        LocalTransport(), registry_mock(), session_name="s", workspace=str(tmp_path)
    )

    async with asyncio.timeout(20):
        assert await runtime.acquire("handle", []) == "s"


async def test_create_prepares_mounts_first(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch tmux creation starting before its public host mounts exist."""
    events: list[str] = []
    registry = EventRegistry(events)
    transport = MagicMock(spec=Transport)

    def run(command: str | Command) -> str:
        if "new-session" in str(command):
            record = registry.get_session("new-handle")
            assert record is not None
            assert record["state"] == "creating"
            assert record["data"]["runtime"]["state"] == "acquiring"
            events.append("runtime")
            return ""
        return "1"

    transport.run.side_effect = run
    monkeypatch.setattr("diavlos.session.lifecycle.MountManager", RecordingMountManager)

    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"):
        session = await TmuxSession.create(
            transport,
            registry,
            session_name="diavlos-new",
            workspace="/tmp/diavlos-new",
            mounts=[MountSpec("/caller", "/session")],
            mount_config=SSHFSConfig("caller"),
        )

    assert events.index("state:creating") < events.index("mount") < events.index("runtime")
    assert events.index("runtime") < events.index("state:active")
    record = registry.get_session("new-handle")
    assert record is not None
    assert record["state"] == "active"
    assert record["data"]["mount_config"] == SSHFSConfig("caller").to_dict()
    assert record["data"]["runtime"] == {
        "session_name": "diavlos-new",
        "state": "owned",
    }
    assert session.handle_id == "new-handle"


async def test_create_failure_releases_mounts(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch a failed tmux start orphaning mounts or its provisional record."""
    events: list[str] = []
    registry = EventRegistry(events)
    transport = MagicMock(spec=Transport)
    creation_error = RuntimeError("tmux start failed")

    def run(command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "new-session" in str(command):
            events.append("runtime:start")
            raise creation_error
        if "__DIAVLOS_TMUX_ABSENT__" in rendered:
            return "__DIAVLOS_TMUX_ABSENT__"
        return "1"

    transport.run.side_effect = run
    monkeypatch.setattr("diavlos.session.lifecycle.MountManager", RecordingMountManager)

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(SessionSetupError, match="tmux session") as caught,
    ):
        await TmuxSession.create(
            transport,
            registry,
            session_name="diavlos-new",
            workspace="/tmp/diavlos-new",
            mounts=[MountSpec("/caller", "/session")],
            mount_config=SSHFSConfig("caller"),
        )

    assert caught.value.__cause__ is creation_error
    assert caught.value.handle_id == "new-handle"
    assert caught.value.cleanup_error is None
    assert events.index("runtime:start") < events.index("state:cleanup_pending")
    assert events.index("state:cleanup_pending") < events.index("unmount")
    assert registry.get_session("new-handle") is None


async def test_create_nests_rollback_failure(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch tmux creation discarding its cause or mount rollback details."""
    events: list[str] = []
    registry = EventRegistry(events)
    transport = MagicMock(spec=Transport)
    creation_error = RuntimeError("tmux start failed")
    cleanup_error = RuntimeError("unmount failed")
    RecordingMountManager.release_error = cleanup_error

    def run(command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "new-session" in str(command):
            raise creation_error
        if "__DIAVLOS_TMUX_ABSENT__" in rendered:
            return "__DIAVLOS_TMUX_ABSENT__"
        return "1"

    transport.run.side_effect = run
    monkeypatch.setattr("diavlos.session.lifecycle.MountManager", RecordingMountManager)
    try:
        with (
            patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
            pytest.raises(SessionSetupError) as caught,
        ):
            await TmuxSession.create(
                transport,
                registry,
                session_name="diavlos-new",
                workspace="/tmp/diavlos-new",
                mounts=[MountSpec("/caller", "/session")],
                mount_config=SSHFSConfig("caller"),
            )
    finally:
        RecordingMountManager.release_error = None

    assert caught.value.__cause__ is creation_error
    assert isinstance(caught.value.cleanup_error, SessionCleanupError)
    assert caught.value.cleanup_error.failures[0].error is cleanup_error
    record = registry.get_session("new-handle")
    assert record is not None
    assert record["state"] == "cleanup_pending"


async def test_registry_failure_prevents_mutation(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch external mount/runtime mutation preceding provisional persistence."""
    events: list[str] = []
    registry = EventRegistry(events)
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "1"
    monkeypatch.setattr("diavlos.session.lifecycle.MountManager", RecordingMountManager)

    monkeypatch.setattr(
        registry, "set_session", MagicMock(side_effect=OSError("registry unavailable"))
    )

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(OSError, match="registry unavailable"),
    ):
        await TmuxSession.create(
            transport,
            registry,
            session_name="diavlos-new",
            workspace="/tmp/diavlos-new",
            mounts=[MountSpec("/caller", "/session")],
            mount_config=SSHFSConfig("caller"),
        )

    assert "mount" not in events
    assert "runtime" not in events
    assert registry.get_session("new-handle") is None


async def test_create_requires_typed_config(
    mock_transport: MagicMock,
    mock_registry: MagicMock,
) -> None:
    """Catch untyped provider data reaching registry or shell boundaries."""
    with pytest.raises(MountConfigurationError, match="SSHFSConfig"):
        await TmuxSession.create(
            mock_transport,
            mock_registry,
            session_name="diavlos-new",
            workspace="/tmp/diavlos-new",
            mounts=[MountSpec("/caller", "/session")],
            mount_config={"source_host": "caller"},
        )

    mock_transport.run.assert_not_called()
    mock_registry.set_session.assert_not_called()


async def test_rebuild_reconciles_mounts(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch reconstruction dropping mount configuration or resolved ownership."""
    events: list[str] = []
    registry = EventRegistry(events)
    mount = ResolvedMount(MountSpec("/caller", "/session"), "/session", state="owned")
    data = {
        "handle_id": "handle",
        "host": None,
        "session_name": "diavlos-new",
        "workspace": "/tmp/diavlos-new",
        "mount_config": SSHFSConfig("caller").to_dict(),
        "mounts": [mount.to_dict()],
        "runtime": {"session_name": "diavlos-new", "state": "owned"},
        "session_root": {"path": "/tmp/diavlos-session-handle", "state": "planned"},
    }
    registry.set_session("handle", data, SessionType.TMUX)
    events.clear()
    monkeypatch.setattr("diavlos.session.session.MountManager", RecordingMountManager)

    session = await TmuxSession.from_registry_data(data, MagicMock(spec=Transport), registry)

    assert events == ["reconcile"]
    assert session.handle_id == "handle"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("__DIAVLOS_TMUX_PRESENT__", RuntimeStatus.PRESENT),
        ("__DIAVLOS_TMUX_ABSENT__", RuntimeStatus.ABSENT),
    ],
)
async def test_status_needs_sentinel(
    tmux_session: TmuxSession,
    mock_transport: MagicMock,
    output: str,
    expected: RuntimeStatus,
) -> None:
    """Catch tmux runtime inspection inferring presence from ambiguous output."""
    mock_transport.run.return_value = output

    assert await tmux_session.runtime_status() is expected
    command = mock_transport.run.call_args.args[0]
    assert "timeout" in command
    assert "tmux -u display-message -p -t =test-session: " in command


async def test_status_propagates_failure(
    tmux_session: TmuxSession,
    mock_transport: MagicMock,
) -> None:
    """Catch transport failure being misclassified as an absent tmux runtime."""
    error = TransportError("inspection failed")
    mock_transport.run.side_effect = error

    with pytest.raises(TransportError) as caught:
        await tmux_session.runtime_status()

    assert caught.value is error


async def test_terminate_rejects_bad_ownership(tmp_path) -> None:
    """Catch malformed explicit ownership being used to kill a caller runtime."""
    events: list[str] = []
    registry = EventRegistry(events)
    registry.set_session(
        "handle",
        {
            "handle_id": "handle",
            "host": None,
            "session_name": "diavlos-new",
            "workspace": "/tmp/diavlos-new",
            "runtime": {"session_name": "diavlos-new", "state": "invalid"},
            "session_root": {"path": "/tmp/diavlos-session-handle", "state": "planned"},
        },
        SessionType.TMUX,
    )
    events.clear()
    transport = MagicMock(spec=Transport)
    session = TmuxSession(
        transport,
        handle_id="handle",
        host=None,
        session_name="diavlos-new",
        workspace="/tmp/diavlos-new",
        registry=registry,
    )

    with pytest.raises(SessionCleanupError):
        await session.terminate()

    transport.run.assert_not_called()
    record = registry.get_session("handle")
    assert record is not None
    assert record["state"] == "cleanup_pending"


async def test_terminate_without_record(mock_transport: MagicMock) -> None:
    """A deleted record must not strand the tmux session it described."""
    mock_transport.run.side_effect = lambda command: (
        "" if "list-panes" in str(command) else "__DIAVLOS_TMUX_PRESENT__"
    )
    session = TmuxSession(
        mock_transport,
        handle_id="gone-handle",
        host=None,
        session_name="diavlos-orphan",
        workspace="/tmp",
        registry=SessionRegistry(),
    )

    await session.terminate()

    commands = [str(call_args.args[0]) for call_args in mock_transport.run.call_args_list]
    expected = TmuxRuntime.bounded(
        TmuxRuntime.targeted_command("diavlos-orphan", "kill-session", owner="gone-handle")
    )
    assert expected in commands


def _tmux_session(transport: MagicMock | LocalTransport) -> TmuxSession:
    """An active tmux session wired to a transport."""
    return TmuxSession(
        transport,
        handle_id="handle",
        host=None,
        session_name="diavlos",
        workspace="/tmp/workspace",
        registry=tmux_registry("handle"),
    )


async def test_exec_cmd_non_zero_exit() -> None:
    """A failing command is a result, not an error, unlike run_cmd on Docker."""
    transport = spooling_transport(exit_code="7", stdout="out", stderr="err")

    result = await _tmux_session(transport).exec_cmd("false")

    assert (result.exit_code, result.stdout, result.stderr) == (7, "out", "err")
    assert result.ok is False


async def test_exec_cmd_after_release(
    local_session_root,
) -> None:
    """Nothing would remove the root again, since the record that named it is gone."""
    session = _tmux_session(LocalTransport())
    session.registry.delete_session("handle")

    with pytest.raises(SessionStateError, match="not active"):
        await session.exec_cmd("true")

    assert not Path(f"{local_session_root}handle").exists()


async def test_exec_cmd_wait_counts_to_timeout() -> None:
    """A slow mount holds the same lock, and must not hold up a bounded command."""
    transport = spooling_transport()
    session = _tmux_session(transport)

    async with session.registry.resource_lock("handle"):
        worker = asyncio.create_task(session.exec_cmd("true", timeout=0.05))
        with pytest.raises(SessionTimeoutError, match="was not started"):
            await asyncio.wait_for(worker, 2)

    assert transport.run.call_count == 0


async def test_exec_cmd_waits_for_release() -> None:
    """A release that already holds the lock must finish before the record is checked."""
    transport = spooling_transport()
    session = _tmux_session(transport)

    async with session.registry.resource_lock("handle"):
        worker = asyncio.create_task(session.exec_cmd("true"))
        await asyncio.sleep(0.05)
        assert transport.run.call_count == 0
        # Deleting the record drops its lock from the registry; this task still holds it.
        session.registry.delete_session("handle")
    with pytest.raises(SessionStateError):
        await asyncio.wait_for(worker, 5)

    assert transport.run.call_count == 0


async def test_exec_cmd_uses_send_keys() -> None:
    """The wrapper reaches the session's own shell, so its state persists."""
    transport = spooling_transport()

    await _tmux_session(transport).exec_cmd("true")

    sent = [
        call.args[0]
        for call in transport.run.call_args_list
        if isinstance(call.args[0], str) and "send-keys" in call.args[0]
    ]
    assert len(sent) == 1
    assert "-t =diavlos: " in sent[0]
    assert "/tmp/diavlos-session-handle/exec/" in sent[0]
    # The call that sends the line also writes the script. A second one reads the result.
    assert "DIAVLOS_SCRIPT_" in sent[0]
    assert transport.run.call_count == 2


async def test_hung_tmux_does_not_hold_the_line(tmp_path: Path, monkeypatch) -> None:
    """`exec_cmd()` hands over the line while it holds the lock of the session."""
    tmux = tmp_path / "tmux"
    tmux.write_text("#!/bin/sh\nexec sleep 30\n")
    tmux.chmod(0o755)
    monkeypatch.setattr(TmuxRuntime, "executable", str(tmux))
    monkeypatch.setattr(TmuxRuntime, "_runtime_timeout_seconds", 1)

    async with asyncio.timeout(10):
        with pytest.raises(TransportError, match="tmux did not answer"):
            await LocalTransport().run(_tmux_session(LocalTransport())._line_command("true"))


async def test_liveness_is_one_call() -> None:
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "__DIAVLOS_TMUX_PRESENT__"

    assert await _tmux_session(transport)._is_alive()

    (call,) = transport.run.call_args_list
    assert "#{pane_dead}" in call.args[0]


async def test_run_cmd_only_sends() -> None:
    """Unlike `exec_cmd()`, `run_cmd()` does not wait for the command or read its result."""
    transport = spooling_transport()

    assert (
        await _tmux_session(transport).run_cmd("sleep 1") == "Command sent to tmux session: diavlos"
    )

    assert transport.run.call_count == 1


async def test_capture_output() -> None:
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "line one\nline two\n"

    assert await _tmux_session(transport).capture_output(lines=50) == "line one\nline two\n"

    transport.run.assert_called_once_with(
        TmuxRuntime.targeted_command(
            "diavlos", "capture-pane", "-p", "-S", "-50", owner="handle", pane=True
        )
    )


async def test_capture_output_default_tail() -> None:
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""

    await _tmux_session(transport).capture_output()

    assert " -S -200;" in transport.run.call_args.args[0]


async def test_capture_output_rejects_bad_limit() -> None:
    transport = MagicMock(spec=Transport)

    with pytest.raises(ValueError, match="lines must be a positive integer"):
        await _tmux_session(transport).capture_output(lines=0)

    transport.run.assert_not_called()


async def test_create_with_forwards() -> None:
    """A session on this machine reaches its own ports, so the forward owns no tunnel."""
    registry = SessionRegistry()
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = lambda command: "1" if "has-session" in str(command) else ""

    session = await TmuxSession.create(
        transport,
        registry,
        session_name="diavlos-new",
        workspace="/tmp/diavlos-new",
        forwards=[ForwardSpec(remote_port=9123, local_port=9123)],
    )

    assert [forward.local_port for forward in session.forwards] == [9123]
    assert session.forwards[0].tunnelled is False
    recorded = registry.get_session(session.handle_id)["data"]["forwards"]
    assert recorded == [
        {
            "spec": {"remote_port": 9123, "local_port": 9123, "target_host": "127.0.0.1"},
            "local_port": 9123,
            "control_path": "",
            "state": "owned",
            "connect_host": None,
            "connect_port": None,
        }
    ]

    transport.run.side_effect = lambda command: (
        "__DIAVLOS_TMUX_ABSENT__" if "__DIAVLOS_TMUX_PRESENT__" in str(command) else ""
    )
    await session.terminate()

    assert registry.get_session(session.handle_id) is None


async def test_create_forward_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forward that cannot bind must leave neither a tunnel nor a record behind."""
    events: list[str] = []
    registry = EventRegistry(events)
    transport = MagicMock(spec=Transport)

    def run(command) -> str:
        rendered = str(command)
        # The tmux session started before the forward failed, so cleanup must kill it.
        if "__DIAVLOS_TMUX_PRESENT__" in rendered:
            return "__DIAVLOS_TMUX_PRESENT__"
        if "has-session" in rendered:
            return "1"
        return ""

    transport.run.side_effect = run
    setup_error = ForwardSetupError("port taken")

    class FailingForwardManager:
        """Forward manager whose tunnels cannot be established."""

        def __init__(self, host, registry, handle_id) -> None:
            self.host = host
            self.registry = registry

        @staticmethod
        def validate_specs(specs) -> None:
            pass

        def resolve(self, specs, *, published) -> list[ResolvedForward]:
            events.append("forward:resolve")
            return [
                ResolvedForward(spec, 9000 + index, "/run/fwd") for index, spec in enumerate(specs)
            ]

        async def start(self, forwards) -> Never:
            events.append("forward:prepare")
            raise setup_error

        async def release_all(self) -> None:
            events.append("forward:release")

    monkeypatch.setattr("diavlos.session.lifecycle.ForwardManager", FailingForwardManager)

    with pytest.raises(SessionSetupError, match="tmux session") as caught:
        await TmuxSession.create(
            transport,
            registry,
            session_name="diavlos-new",
            workspace="/tmp/diavlos-new",
            forwards=[ForwardSpec(remote_port=8000)],
        )

    assert caught.value.__cause__ is setup_error
    assert events.index("forward:prepare") < events.index("state:cleanup_pending")
    assert "forward:release" in events
    assert "kill-session" in str(transport.run.call_args_list)
    assert registry.list_sessions(include_incomplete=True) == []


@pytest.mark.parametrize(
    "session_name",
    [
        "",
        "a.b",
        "a:b",
        "pts/7",
        "$0",
        "@1",
        "%2",
        "=work",
        "-work",
        "work;",
        "a b",
        "bell\x07",
        "x##y",
        "a\\b",
    ],
)
async def test_create_rejects_bad_name(
    mock_transport: MagicMock, mock_registry: MagicMock, session_name: str
) -> None:
    """A name tmux rewrites or resolves as something else never reaches tmux."""
    with pytest.raises(SessionSetupError, match="tmux session name"):
        await TmuxSession.create(
            mock_transport,
            mock_registry,
            session_name=session_name,
            workspace="/tmp/workspace",
        )

    mock_transport.run.assert_not_called()
    mock_registry.set_session.assert_not_called()


@pytest.mark.parametrize("session_name", ["work", "diavlos-1_a+b,c", "x;y", "naïve"])
def test_valid_names(session_name: str) -> None:
    """Names tmux stores and resolves unchanged pass validation."""
    TmuxRuntime.validate_session_name(session_name)


def test_targeted_command() -> None:
    """A client name resolves to the client's session, so the name is compared first."""
    assert TmuxRuntime.targeted_command(
        "work", "send-keys", "echo hi", "Enter", owner="h", pane=True
    ) == (
        "if diavlos_tmux_session=$(tmux -u display-message -p -t =work: "
        "'#{session_id} #{session_name} #{@diavlos-handle}' 2>/dev/null) "
        "&& [ \"${diavlos_tmux_session#* }\" = 'work h' ]; "
        'then diavlos_tmux_pane=$(tmux list-panes -s -t "${diavlos_tmux_session%% *}" '
        "-F '#{@diavlos-pane} #{pane_id} #{pane_dead}' "
        "| sed -n 's/^\\(%[0-9]*\\) \\1 0$/\\1/p'); "
        'if [ -n "$diavlos_tmux_pane" ]; '
        "then tmux send-keys -t \"${diavlos_tmux_pane}\" 'echo hi' Enter; "
        "else printf '%s\\n' 'the original pane of session work is closed or not recorded' >&2; "
        "false; fi; "
        "else printf '%s\\n' 'can'\"'\"'t find session: work' >&2; false; fi"
    )


async def test_probe_other_name() -> None:
    """A probe is present only when the session tmux resolved carries the recorded name."""
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "__DIAVLOS_TMUX_ABSENT__"

    await TmuxRuntime.probe(TmuxConnection(transport, "h"), "$0")

    assert transport.run.call_args.args[0] == timeout_fallback("timeout") + (
        "if diavlos_tmux_session=$(timeout 5 tmux -u display-message -p -t '=$0:' "
        "'#{session_id} #{session_name} #{@diavlos-handle}' 2>/dev/null); "
        "then if [ \"${diavlos_tmux_session#* }\" = '$0 h' ] && "
        '{ diavlos_tmux_pane=$(timeout 5 tmux show-options -qv -t "${diavlos_tmux_session%% *}" '
        '@diavlos-pane 2>/dev/null) && { [ -z "$diavlos_tmux_pane" ] || { '
        "tmux_panes=$(timeout 5 tmux list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null) && "
        'printf \'%s\\n\' "$tmux_panes" | grep -qx -e "$diavlos_tmux_pane 0"; }; } || '
        '{ tmux_status=$?; [ "$tmux_status" -eq 1 ] || exit "$tmux_status"; false; }; }; '
        "then printf '__DIAVLOS_TMUX_PRESENT__\\n'; "
        "else printf '__DIAVLOS_TMUX_ABSENT__\\n'; fi; "
        'else tmux_status=$?; if [ "$tmux_status" -eq 1 ]; '
        "then printf '__DIAVLOS_TMUX_ABSENT__\\n'; "
        'else exit "$tmux_status"; fi; fi'
    )
