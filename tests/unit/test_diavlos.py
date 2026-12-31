# SPDX-License-Identifier: Apache-2.0
import asyncio
import copy
import inspect
import logging
from collections.abc import Generator
from typing import Any, get_overloads
from unittest.mock import AsyncMock, MagicMock, patch

import docker
import pytest

from diavlos import MountSpec, ResourceState, SessionType, SSHFSConfig, ToolStatus
from diavlos.command import Command
from diavlos.diavlos import Diavlos, SessionStatus
from diavlos.exceptions import (
    MountRecoveryError,
    RegistryDataError,
    SessionCleanupError,
    SessionHostError,
    SessionSetupError,
    SessionStateError,
    TransportError,
)
from diavlos.mount import ResolvedMount
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.registry.schema import registered_schemas
from diavlos.runtime import DockerRuntime, Runtime, RuntimeStatus
from diavlos.runtime.dtach import DtachRuntime
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.session import (
    DockerSession,
    DtachSession,
    ScreenSession,
    Session,
    SessionFactory,
    TmuxSession,
)
from diavlos.session_root import session_root_path
from diavlos.tool_check import HostCheck
from diavlos.transport import LocalTransport, SSHTransport
from tests.unit.fakes import PerSessionTransport, ScriptedTransport, registry_mock, tmux_data


@patch("diavlos.diavlos.SessionRegistry")
@patch("docker.DockerClient")
@patch("diavlos.transport.ssh_transport.run_process")
async def test_create_docker_session(
    mock_run: MagicMock, mock_docker_client_class: MagicMock, mock_registry_class: MagicMock
) -> None:
    """Test creating a new Docker session.

    Args:
        mock_run: Mock for the subprocess.run function.
        mock_docker_client_class: Mock for the DockerClient class.
        mock_registry_class: Mock for the SessionRegistry class.
    """
    mock_run.return_value = MagicMock(stdout="")
    registry = SessionRegistry()
    mock_docker_client = mock_docker_client_class.return_value
    mock_container = MagicMock()
    mock_docker_client.containers.run.return_value = mock_container
    mock_container.id = "cont-123"

    transport = SSHTransport("user@host", multiplex=False)
    factory = SessionFactory()
    diavlos = Diavlos(transport=transport, factory=factory, registry=registry, host="user@host")
    session = await diavlos.create_session(SessionType.DOCKER, image="python:3.9", name="test-cont")

    assert session.host == "user@host"
    assert session.container_id == "cont-123"
    assert session.image == "python:3.9"

    mock_docker_client_class.assert_called_with(base_url="ssh://user@host")
    record = registry.get_session(session.handle_id)
    assert record["state"] == "active"
    assert record["data"]["host"] == "user@host"
    assert record["data"]["container_id"] == "cont-123"
    assert record["data"]["session_root"] == {
        "path": f"/tmp/diavlos-session-{session.handle_id}",
        "state": "owned",
    }
    assert mock_run.call_count == 1
    assert f"mkdir -m 0700 -- /tmp/diavlos-session-{session.handle_id}" in str(mock_run.call_args)


@patch("docker.DockerClient")
async def test_get_session_success(mock_docker_client_class: MagicMock) -> None:
    """Test retrieving an existing session from the registry.

    Args:
        mock_docker_client_class: Mock for the DockerClient class.
    """
    registry = SessionRegistry()
    registry.set_session(
        "handle-1",
        {
            "host": "user@host",
            "container_id": "cont-123",
            "image": "python:3.9",
            "stop_timeout": 1,
            "handle_id": "handle-1",
            "session_root": {"path": "/tmp/diavlos-session-handle-1", "state": "planned"},
        },
        SessionType.DOCKER,
    )

    transport = LocalTransport()
    factory = SessionFactory()
    diavlos = Diavlos(transport=transport, factory=factory, registry=registry, host="user@host")
    session = await diavlos.get_session("handle-1")

    assert session is not None
    assert session.handle_id == "handle-1"


@patch("diavlos.diavlos.SessionRegistry")
@patch("docker.DockerClient")
async def test_get_session_not_found_in_registry(
    mock_docker_client_class: MagicMock,
    mock_registry_class: MagicMock,
) -> None:
    """Test retrieving a session that does not exist in the registry.

    Args:
        mock_docker_client_class: Mock for the DockerClient class.
        mock_registry_class: Mock for the SessionRegistry class.
    """
    mock_registry = mock_registry_class.return_value
    mock_registry.get_session.return_value = None

    transport = LocalTransport()
    factory = SessionFactory()
    diavlos = Diavlos(transport=transport, factory=factory, registry=mock_registry)
    session = await diavlos.get_session("unknown")
    assert session is None


@patch("diavlos.diavlos.SessionRegistry")
@patch("docker.DockerClient")
async def test_get_session_container_missing(
    mock_docker_client_class: MagicMock, mock_registry_class: MagicMock
) -> None:
    """Test retrieving a session where the container is missing on the host.

    Args:
        mock_docker_client_class: Mock for the DockerClient class.
        mock_registry_class: Mock for the SessionRegistry class.
    """
    registry = SessionRegistry()
    registry.set_session(
        "handle-1",
        {
            "host": "user@host",
            "container_id": "missing",
            "image": "python:3.9",
            "stop_timeout": 1,
            "handle_id": "handle-1",
            "session_root": {"path": "/tmp/diavlos-session-handle-1", "state": "planned"},
        },
        SessionType.DOCKER,
    )
    mock_docker_client = mock_docker_client_class.return_value
    mock_docker_client.containers.get.side_effect = docker.errors.NotFound("not found")

    transport = LocalTransport()
    factory = SessionFactory()
    diavlos = Diavlos(transport=transport, factory=factory, registry=registry, host="user@host")
    session = await diavlos.get_session("handle-1")

    assert session is None
    assert registry.get_session("handle-1") is not None
    assert await diavlos.get_ended_session("handle-1") is None  # Its jobs went with the container.


@patch("diavlos.diavlos.SessionRegistry")
@patch("diavlos.transport.ssh_transport.run_process")
async def test_create_dtach_session(mock_run: MagicMock, mock_registry_class: MagicMock) -> None:
    """Test creating a new dtach session.

    Args:
        mock_run: Mock for the subprocess.run function.
        mock_registry_class: Mock for the SessionRegistry class.
    """
    registry = SessionRegistry()
    mock_run.side_effect = [MagicMock(stdout=""), MagicMock(stdout=""), MagicMock(stdout="")]

    transport = SSHTransport("user@host", multiplex=False)
    factory = SessionFactory()
    diavlos = Diavlos(transport=transport, factory=factory, registry=registry, host="user@host")
    session = await diavlos.create_session(SessionType.DTACH, workspace="/home/user/ws")

    assert session.host == "user@host"
    assert session.socket_path == f"/tmp/diavlos-session-{session.handle_id}/dtach/socket"
    assert session.fifo_path == f"/tmp/diavlos-session-{session.handle_id}/dtach/fifo"
    assert session.workspace == "/home/user/ws"

    assert mock_run.call_count == 3
    assert registry.get_session(session.handle_id)["state"] == "active"


async def test_get_dtach_session() -> None:
    """Test retrieving an existing dtach session from the registry."""
    registry = SessionRegistry()
    registry.set_session(
        "dtach-1",
        {
            "host": "user@host",
            "workspace": "/home/user/ws",
            "stop_timeout": 1,
            "handle_id": "dtach-1",
            "session_root": {"path": "/tmp/diavlos-session-dtach-1", "state": "planned"},
        },
        SessionType.DTACH,
    )

    transport = LocalTransport()
    factory = SessionFactory()
    diavlos = Diavlos(transport=transport, factory=factory, registry=registry, host="user@host")
    with patch(
        "diavlos.session.dtach_session.DtachSession.record_runtime_status",
        return_value=RuntimeStatus.PRESENT,
    ):
        session = await diavlos.get_session("dtach-1")

    assert isinstance(session, DtachSession)
    assert session.handle_id == "dtach-1"
    assert session.host == "user@host"
    assert session.socket_path == "/tmp/diavlos-session-dtach-1/dtach/socket"
    assert session.fifo_path == "/tmp/diavlos-session-dtach-1/dtach/fifo"
    assert session.workspace == "/home/user/ws"


@patch("diavlos.diavlos.SessionRegistry")
async def test_get_session_unknown_type(mock_registry_class: MagicMock) -> None:
    """Test retrieving a session with an unknown type.

    Args:
        mock_registry_class: Mock for the SessionRegistry class.
    """
    mock_registry = mock_registry_class.return_value
    mock_registry.get_session.return_value = {
        "type": "unknown",
        "data": {
            "host": "user@host",
        },
    }

    transport = LocalTransport()
    factory = SessionFactory()
    diavlos = Diavlos(
        transport=transport, factory=factory, registry=mock_registry, host="user@host"
    )

    session = await diavlos.get_session("handle-1")
    assert session is None


async def test_get_session_malformed_data() -> None:
    mock_registry = registry_mock()
    # Data missing 'type' or 'data'
    mock_registry.get_session.return_value = {"broken": "data"}

    diavlos = Diavlos(LocalTransport(), SessionFactory(), mock_registry)
    assert await diavlos.get_session("any") is None


def test_diavlos_di_initialization() -> None:
    transport = LocalTransport()
    registry = SessionRegistry()
    factory = SessionFactory()

    diavlos = Diavlos(transport=transport, factory=factory, registry=registry)

    assert diavlos.transport is transport
    assert diavlos.registry is registry
    assert diavlos.factory is factory


def test_diavlos_default_registry() -> None:
    transport = LocalTransport()
    factory = SessionFactory()
    diavlos = Diavlos(transport=transport, factory=factory)

    assert isinstance(diavlos.registry, SessionRegistry)


def _diavlos(
    transport: ScriptedTransport,
    state: SessionRecordState = SessionRecordState.ACTIVE,
    **extra: Any,
) -> Diavlos:
    registry = SessionRegistry()
    registry.set_session("h", tmux_data(**extra), SessionType.TMUX, state=state)
    return Diavlos(transport, SessionFactory(), registry)


def test_list_hides_incomplete() -> None:
    diavlos = _diavlos(ScriptedTransport(), SessionRecordState.CREATING)
    diavlos.registry.set_session("a", tmux_data("a"), SessionType.TMUX)

    assert diavlos.list_sessions() == ["a"]
    assert diavlos.list_sessions(include_incomplete=True) == ["h", "a"]


@pytest.mark.parametrize("state", [SessionRecordState.CREATING, SessionRecordState.CLEANUP_PENDING])
async def test_get_rejects_incomplete(state: SessionRecordState) -> None:
    diavlos = _diavlos(ScriptedTransport(), state)

    with pytest.raises(SessionStateError, match="cleanup_session"):
        await diavlos.get_session("h")


async def test_get_present_runtime() -> None:
    session = await _diavlos(ScriptedTransport()).get_session("h")

    assert isinstance(session, TmuxSession)
    assert session.handle_id == "h"


async def test_get_keeps_vanished_runtime() -> None:
    """The files of its jobs are still on the host, and a job can still run."""
    transport = ScriptedTransport(tmux_present=False)
    diavlos = _diavlos(transport, runtime={"session_name": "diavlos-h", "state": "owned"})
    record = copy.deepcopy(diavlos.registry.get_session("h"))

    assert await diavlos.get_session("h") is None
    ended = await diavlos.get_ended_session("h")

    assert ended is not None
    assert ended.handle_id == "h"
    assert diavlos.registry.get_session("h") == record
    assert not any("rm -" in command for command in transport.commands)


async def test_only_a_vanished_session_has_ended() -> None:
    assert await _diavlos(ScriptedTransport()).get_ended_session("h") is None
    assert await _diavlos(ScriptedTransport()).get_ended_session("missing") is None
    incomplete = _diavlos(ScriptedTransport(tmux_present=False), SessionRecordState.CREATING)
    assert await incomplete.get_ended_session("h") is None


async def test_terminate_releases_vanished_runtime() -> None:
    transport = ScriptedTransport(tmux_present=False)
    diavlos = _diavlos(transport, runtime={"session_name": "diavlos-h", "state": "owned"})

    await diavlos.terminate_session("h")

    assert diavlos.list_sessions(include_incomplete=True) == []
    assert not any("kill-session" in command for command in transport.commands)


async def test_get_inspection_failure() -> None:
    """`get_session` inspection failure is not treated as absence."""
    transport = ScriptedTransport()
    transport.probe_error = TransportError("ssh down")
    diavlos = _diavlos(transport)

    with pytest.raises(TransportError, match="ssh down"):
        await diavlos.get_session("h")

    assert diavlos.registry.get_session("h")["state"] == "active"


async def test_cleanup_missing_or_active() -> None:
    diavlos = _diavlos(ScriptedTransport())

    await diavlos.cleanup_session("missing")
    with pytest.raises(SessionStateError, match=r"Session\.terminate"):
        await diavlos.cleanup_session("h")


async def test_terminate_unbuildable_session() -> None:
    """A mount that cannot be restored blocks `get_session()`, but must not block release."""
    transport = ScriptedTransport()
    diavlos = _diavlos(transport, runtime={"session_name": "diavlos-h", "state": "owned"})
    unrecoverable = MountRecoveryError("mount is stale")

    with (
        patch("diavlos.session.session.MountManager.reconcile", side_effect=unrecoverable),
        pytest.raises(MountRecoveryError),
    ):
        await diavlos.get_session("h")
    await diavlos.terminate_session("h")

    assert diavlos.registry.get_session("h") is None
    lookup, kill = transport.commands
    assert "list-panes" in lookup
    assert kill == TmuxRuntime.targeted_command("diavlos-h", "kill-session", owner="h")


@pytest.mark.parametrize("retry", ["terminate_session", "cleanup_session"])
async def test_retry_can_give_up_processes(monkeypatch: pytest.MonkeyPatch, retry: str) -> None:
    """Without `pkill` on the host every other retry fails, and nothing else is released."""
    monkeypatch.setattr(
        TmuxRuntime, "process_sessions", AsyncMock(side_effect=TransportError("no pkill"))
    )
    transport = ScriptedTransport()
    diavlos = _diavlos(transport)
    with pytest.raises(SessionCleanupError):
        await diavlos.terminate_session("h")
    with pytest.raises(SessionCleanupError):
        await getattr(diavlos, retry)("h")
    assert transport.commands == []

    await getattr(diavlos, retry)("h", kill_children=False)

    assert "kill-session" in transport.commands[0]
    assert diavlos.registry.get_session("h") is None


async def test_terminate_waits_for_session() -> None:
    """Releasing while another task creates a resource would leave that resource behind."""
    diavlos = _diavlos(ScriptedTransport())

    async with diavlos.registry.resource_lock("h"):
        worker = asyncio.create_task(diavlos.terminate_session("h"))
        await asyncio.sleep(0.05)
        assert diavlos.registry.get_session("h")["state"] == "active"
    await asyncio.wait_for(worker, 5)

    assert diavlos.registry.get_session("h") is None


async def test_terminate_missing_handle() -> None:
    await _diavlos(ScriptedTransport()).terminate_session("missing")


async def test_cleanup_creating_record() -> None:
    """`cleanup_session` rolls back creating record without touching planned runtime."""
    transport = ScriptedTransport()
    diavlos = _diavlos(
        transport,
        SessionRecordState.CREATING,
        runtime={"session_name": "diavlos-h", "state": "planned"},
    )

    await diavlos.cleanup_session("h")

    assert diavlos.registry.get_session("h") is None
    assert transport.commands == []


async def test_cleanup_pending_record() -> None:
    """`cleanup_session` resumes pending cleanup of owned runtime."""
    transport = ScriptedTransport()
    diavlos = _diavlos(
        transport,
        SessionRecordState.CLEANUP_PENDING,
        runtime={"session_name": "diavlos-h", "state": "owned"},
    )

    await diavlos.cleanup_session("h")

    assert diavlos.registry.get_session("h") is None
    assert transport.commands == [
        TmuxRuntime.targeted_command("diavlos-h", "kill-session", owner="h"),
    ]


async def test_cleanup_failure_keeps_record() -> None:
    """`cleanup_session` failure keeps record pending for retry."""
    transport = ScriptedTransport()
    transport.kill_error = TransportError("kill failed")
    diavlos = _diavlos(
        transport,
        SessionRecordState.CLEANUP_PENDING,
        runtime={"session_name": "diavlos-h", "state": "owned"},
    )

    with pytest.raises(SessionCleanupError):
        await diavlos.cleanup_session("h")
    assert diavlos.registry.get_session("h")["state"] == "cleanup_pending"

    transport.kill_error = None
    await diavlos.cleanup_session("h")
    assert diavlos.registry.get_session("h") is None


async def test_cleanup_recorded_mounts() -> None:
    """`cleanup_session` releases recorded mounts without reconciling."""
    events: list[str] = []

    class RecordingMountManager:
        def __init__(self, transport: Any, registry: SessionRegistry, handle_id: str) -> None:
            self.registry = registry
            self.handle_id = handle_id

        async def reconcile(self) -> None:
            events.append("reconcile")

        async def release_all(self) -> None:
            record = self.registry.get_session(self.handle_id)
            mounts = [ResolvedMount.from_dict(raw) for raw in record["data"]["mounts"]]
            events.append(f"release:{[mount.host_path for mount in mounts]}")

    mount = ResolvedMount(MountSpec("/src", "/dst"), "/dst", state=ResourceState.OWNED)
    diavlos = _diavlos(
        ScriptedTransport(),
        SessionRecordState.CLEANUP_PENDING,
        runtime={"session_name": "diavlos-h", "state": "released"},
        mounts=[mount.to_dict()],
        mount_config=SSHFSConfig("caller").to_dict(),
    )

    with patch("diavlos.session.session.MountManager", RecordingMountManager):
        await diavlos.cleanup_session("h")

    assert events == ["release:['/dst']"]
    assert diavlos.registry.get_session("h") is None


MOUNT_TAG = "diavlos-" + "0" * 32


class MountedTransport(ScriptedTransport):
    """Scripted transport whose destination reports every probed path as a live mount."""

    async def run(self, command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "__DIAVLOS_MOUNT_PRESENT__" in rendered:
            return f"__DIAVLOS_MOUNT_PRESENT__\n{MOUNT_TAG}\n"
        if "__DIAVLOS_STAT_HEALTHY__" in rendered:
            return "__DIAVLOS_STAT_HEALTHY__\n"
        return await super().run(command)


async def test_vanished_with_rejected_config() -> None:
    """Release ignores a recorded configuration that fails validation."""
    mount = ResolvedMount(
        MountSpec("/src", "/dst"), "/dst", state=ResourceState.OWNED, tag=MOUNT_TAG
    )
    transport = MountedTransport(tmux_present=False)
    diavlos = _diavlos(
        transport,
        runtime={"session_name": "diavlos-h", "state": "owned"},
        mounts=[mount.to_dict()],
        mount_config={**SSHFSConfig("caller").to_dict(), "identity_file": "/k ey"},
    )

    await diavlos.terminate_session("h")

    assert diavlos.registry.get_session("h") is None
    assert any("-u -- /dst" in command for command in transport.commands)


async def test_cleanup_dtach_record() -> None:
    registry = SessionRegistry()
    released = {"state": "released"}
    registry.set_session(
        "d",
        {
            "handle_id": "d",
            "host": None,
            "workspace": "/w",
            "stop_timeout": 2,
            "runtime": {"socket": "/tmp/diavlos-session-d/dtach/socket", **released},
            "session_root": {"path": "/tmp/diavlos-session-d", "state": "planned"},
        },
        SessionType.DTACH,
        state=SessionRecordState.CLEANUP_PENDING,
    )
    transport = ScriptedTransport()

    await Diavlos(transport, SessionFactory(), registry).cleanup_session("d")

    assert registry.get_session("d") is None
    assert transport.commands == [DtachRuntime._remove_root_command(session_root_path("d"))]


def _registry(*handles: tuple[str, SessionRecordState]) -> SessionRegistry:
    registry = SessionRegistry()
    for handle_id, state in handles:
        registry.set_session(
            handle_id,
            tmux_data(
                handle_id, runtime={"session_name": f"diavlos-{handle_id}", "state": "owned"}
            ),
            SessionType.TMUX,
            state=state,
        )
    return registry


async def test_session_status() -> None:
    """A missing handle, a dead runtime, and an unreadable record are three answers."""
    transport = PerSessionTransport({"diavlos-live"})
    registry = _registry(
        ("live", SessionRecordState.ACTIVE),
        ("dead", SessionRecordState.ACTIVE),
        ("half", SessionRecordState.CREATING),
    )
    registry.data["sessions"]["odd"] = {"type": "nope", "data": {"handle_id": "odd"}}
    diavlos = Diavlos(transport, SessionFactory(), registry)

    assert await diavlos.session_status("live") is SessionStatus.ACTIVE
    assert await diavlos.session_status("dead") is SessionStatus.VANISHED
    assert await diavlos.session_status("half") is SessionStatus.INCOMPLETE
    assert await diavlos.session_status("odd") is SessionStatus.UNUSABLE
    assert await diavlos.session_status("never") is SessionStatus.UNKNOWN


async def test_session_status_changes_nothing() -> None:
    transport = PerSessionTransport(set())
    diavlos = Diavlos(transport, SessionFactory(), _registry(("dead", SessionRecordState.ACTIVE)))

    assert await diavlos.session_status("dead") is SessionStatus.VANISHED
    assert diavlos.list_sessions() == ["dead"]
    assert transport.commands == []


async def test_reconcile_releases_vanished() -> None:
    """Reconcile releases only the sessions whose runtime is gone."""
    transport = PerSessionTransport({"diavlos-live"})
    diavlos = Diavlos(
        transport,
        SessionFactory(),
        _registry(("live", SessionRecordState.ACTIVE), ("dead", SessionRecordState.ACTIVE)),
    )

    report = await diavlos.reconcile()

    assert report.active == ["live"]
    assert report.released == ["dead"]
    assert report.failed == {}
    assert diavlos.list_sessions() == ["live"]


async def test_reconcile_skips_incomplete() -> None:
    """A creating record may belong to a creation happening right now."""
    transport = PerSessionTransport({"diavlos-half"})
    diavlos = Diavlos(transport, SessionFactory(), _registry(("half", SessionRecordState.CREATING)))

    report = await diavlos.reconcile()

    assert report.incomplete == ["half"]
    assert report.released == []
    assert diavlos.list_sessions(include_incomplete=True) == ["half"]
    assert transport.commands == []


async def test_reconcile_incomplete_on_request() -> None:
    transport = PerSessionTransport({"diavlos-half"})
    diavlos = Diavlos(transport, SessionFactory(), _registry(("half", SessionRecordState.CREATING)))

    report = await diavlos.reconcile(cleanup_incomplete=True)

    assert report.released == ["half"]
    assert report.incomplete == []
    assert diavlos.list_sessions(include_incomplete=True) == []
    assert transport.commands == [
        TmuxRuntime.targeted_command("diavlos-half", "kill-session", owner="half"),
    ]


async def test_reconcile_probe_failure() -> None:
    """One unreachable host must not hide the rest of the registry."""
    transport = PerSessionTransport({"diavlos-live"})
    transport.probe_error = TransportError("ssh down")
    diavlos = Diavlos(
        transport,
        SessionFactory(),
        _registry(("live", SessionRecordState.ACTIVE), ("dead", SessionRecordState.ACTIVE)),
    )

    report = await diavlos.reconcile()

    assert sorted(report.failed) == ["dead", "live"]
    assert isinstance(report.failed["live"], TransportError)
    assert diavlos.list_sessions() == ["live", "dead"]


@pytest.mark.parametrize("error", [ValueError("no JSON"), KeyError("state")])
async def test_reconcile_keeps_unprobed(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    """A probe that can't read an answer says nothing about the record or the runtime."""
    monkeypatch.setattr(TmuxRuntime, "probe", AsyncMock(side_effect=error))
    transport = PerSessionTransport({"diavlos-live"})
    diavlos = Diavlos(transport, SessionFactory(), _registry(("live", SessionRecordState.ACTIVE)))

    report = await diavlos.reconcile()

    assert report.released == []
    assert isinstance(report.failed["live"], SessionSetupError)
    assert report.failed["live"].__cause__ is error
    assert diavlos.list_sessions() == ["live"]
    assert transport.commands == []


async def test_reconcile_release_failure() -> None:
    """A host that goes away between the probe and the release leaves a retryable record."""
    transport = PerSessionTransport(set())
    transport.fail_probes_after = 1
    diavlos = Diavlos(transport, SessionFactory(), _registry(("dead", SessionRecordState.ACTIVE)))

    report = await diavlos.reconcile()

    assert report.released == []
    assert isinstance(report.failed["dead"], SessionCleanupError)
    assert diavlos.registry.get_session("dead")["state"] == "cleanup_pending"


async def test_reconcile_empty_registry() -> None:
    transport = PerSessionTransport(set())
    diavlos = Diavlos(transport, SessionFactory(), SessionRegistry())

    assert await diavlos.reconcile() == ([], [], [], {})
    assert transport.commands == []


async def test_reconcile_rejects_bad_limit() -> None:
    diavlos = Diavlos(PerSessionTransport(set()), SessionFactory(), SessionRegistry())

    with pytest.raises(ValueError, match="max_workers must be a positive integer"):
        await diavlos.reconcile(max_workers=0)


async def test_reconcile_unreadable_record() -> None:
    """An unreadable record needs a person, so the sweep names it instead of deleting it."""
    transport = PerSessionTransport(set())
    registry = _registry(("live", SessionRecordState.ACTIVE))
    registry.data["sessions"]["odd"] = {
        "schema_version": 1,
        "type": "nope",
        "state": "active",
        "data": {"handle_id": "odd"},
        "user_data": None,
    }
    diavlos = Diavlos(transport, SessionFactory(), registry)

    report = await diavlos.reconcile()

    assert isinstance(report.failed["odd"], ValueError)
    assert report.released == ["live"]
    assert registry.get_session("odd") is not None


def _inject_unsafe_record(registry: SessionRegistry, handle_id: str) -> None:
    """Plant a record the registry would refuse, as a tampered file edited in place would."""
    registry.data["sessions"][handle_id] = {
        "schema_version": 1,
        "type": "tmux",
        "state": "active",
        "data": tmux_data(
            handle_id, runtime={"session_name": f"diavlos-{handle_id}", "state": "owned"}
        ),
        "user_data": None,
    }


async def test_reconcile_unsafe_handle() -> None:
    """A handle that is not one safe path component is reported, never cleaned up."""
    handle_id = "x/../../../home/u"
    transport = PerSessionTransport(set())
    registry = SessionRegistry()
    _inject_unsafe_record(registry, handle_id)
    diavlos = Diavlos(transport, SessionFactory(), registry)

    report = await diavlos.reconcile(cleanup_incomplete=True)

    assert isinstance(report.failed[handle_id], RegistryDataError)
    assert report.released == []
    assert transport.commands == []
    assert registry.get_session(handle_id) is not None


async def test_get_unsafe_handle() -> None:
    transport = PerSessionTransport({"diavlos-x/../y"})
    registry = SessionRegistry()
    _inject_unsafe_record(registry, "x/../y")
    diavlos = Diavlos(transport, SessionFactory(), registry)

    assert await diavlos.get_session("x/../y") is None
    assert await diavlos.session_status("x/../y") is SessionStatus.UNUSABLE
    assert transport.commands == []
    assert registry.get_session("x/../y") is not None


async def test_cleanup_unsafe_handle() -> None:
    """`cleanup_session` refuses a record with an unsafe handle."""
    transport = PerSessionTransport(set())
    registry = SessionRegistry()
    _inject_unsafe_record(registry, "x/../y")
    registry.data["sessions"]["x/../y"]["state"] = "cleanup_pending"
    diavlos = Diavlos(transport, SessionFactory(), registry)

    with pytest.raises(RegistryDataError, match="handle"):
        await diavlos.cleanup_session("x/../y")

    assert transport.commands == []
    assert registry.get_session("x/../y") is not None


async def test_reconcile_incomplete_unsafe_handle() -> None:
    """Left in `incomplete`, it would steer the caller to a cleanup_session() that refuses it."""
    transport = PerSessionTransport(set())
    registry = SessionRegistry()
    _inject_unsafe_record(registry, "x/../y")
    registry.data["sessions"]["x/../y"]["state"] = "cleanup_pending"
    diavlos = Diavlos(transport, SessionFactory(), registry)

    assert await diavlos.session_status("x/../y") is SessionStatus.UNUSABLE
    report = await diavlos.reconcile()

    assert isinstance(report.failed["x/../y"], RegistryDataError)
    assert report.incomplete == []
    assert transport.commands == []


async def test_unsafe_key_is_refused() -> None:
    """An unsafe key is refused even when the recorded handle is safe."""
    transport = PerSessionTransport(set())
    registry = _registry(("dead", SessionRecordState.ACTIVE))
    registry.data["sessions"]["x/../y"] = registry.data["sessions"].pop("dead")
    diavlos = Diavlos(transport, SessionFactory(), registry)

    assert await diavlos.get_session("x/../y") is None
    report = await diavlos.reconcile()

    assert isinstance(report.failed["x/../y"], RegistryDataError)
    assert transport.commands == []
    assert registry.get_session("x/../y") is not None


def _records(caplog: pytest.LogCaptureFixture, name: str) -> list[tuple[int, str]]:
    """Return the level and message of each record of one logger."""
    return [(level, message) for logger, level, message in caplog.record_tuples if logger == name]


async def test_reconcile_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reconcile logs each session it releases with its status."""
    caplog.set_level(logging.INFO, "diavlos")
    registry = _registry(
        ("live", SessionRecordState.ACTIVE),
        ("dead", SessionRecordState.ACTIVE),
        ("half", SessionRecordState.CREATING),
    )

    await Diavlos(PerSessionTransport({"diavlos-live"}), SessionFactory(), registry).reconcile(
        cleanup_incomplete=True
    )

    assert _records(caplog, "diavlos.diavlos") == [
        (logging.INFO, "Session 'dead' is vanished; trying to release it"),
        (logging.INFO, "Session 'half' is incomplete; trying to release it"),
    ]


async def test_unsafe_handle_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = SessionRegistry()
    _inject_unsafe_record(registry, "x/../y")

    await Diavlos(PerSessionTransport(set()), SessionFactory(), registry).session_status("x/../y")

    [record] = caplog.records
    assert (record.name, record.levelno) == ("diavlos.diavlos", logging.WARNING)
    assert record.getMessage().startswith("Session record is unusable: session handle 'x/../y'")
    assert record.exc_info is None


async def test_unusable_record_log(caplog) -> None:
    """Python chains the error being handled, whose traceback shows its command."""
    registry = _registry()
    registry.data["sessions"]["odd"] = {"type": "nope", "data": {"handle_id": "odd"}}
    diavlos = Diavlos(LocalTransport(), SessionFactory(), registry)

    try:
        await LocalTransport().run("false s3cret")
    except TransportError:
        assert await diavlos.session_status("odd") is SessionStatus.UNUSABLE

    assert "Session 'odd' has unusable registry data" in caplog.text
    assert "s3cret" not in caplog.text


def _remote_registry(state: SessionRecordState = SessionRecordState.ACTIVE) -> SessionRegistry:
    """Return a registry with one session on another host."""
    registry = _registry()
    data = tmux_data("far", runtime={"session_name": "diavlos-far", "state": "owned"})
    registry.set_session("far", {**data, "host": "user@far"}, SessionType.TMUX, state=state)
    return registry


@pytest.mark.parametrize(
    "operation", ["get_session", "session_status", "cleanup_session", "terminate_session"]
)
async def test_other_host_is_refused(operation: str) -> None:
    """Asked through the wrong host, a running session would look vanished."""
    state = (
        SessionRecordState.CREATING if operation == "cleanup_session" else SessionRecordState.ACTIVE
    )
    registry = _remote_registry(state)
    transport = PerSessionTransport(set())
    diavlos = Diavlos(transport, SessionFactory(), registry, host="user@near")

    with pytest.raises(SessionHostError, match=r"'user@far'.*'user@near'"):
        await getattr(diavlos, operation)("far")

    assert registry.get_session("far")["state"] == state
    assert (transport.probes, transport.commands) == (0, [])


@pytest.mark.parametrize("state", [SessionRecordState.ACTIVE, SessionRecordState.CREATING])
async def test_reconcile_keeps_other_host(state: SessionRecordState) -> None:
    registry = _remote_registry(state)
    data = tmux_data("dead", runtime={"session_name": "diavlos-dead", "state": "owned"})
    registry.set_session("dead", data, SessionType.TMUX)
    diavlos = Diavlos(PerSessionTransport(set()), SessionFactory(), registry)

    report = await diavlos.reconcile(cleanup_incomplete=True)

    assert report.released == ["dead"]
    assert isinstance(report.failed["far"], SessionHostError)
    assert registry.list_sessions(include_incomplete=True) == ["far"]


async def test_create_refuses_other_host() -> None:
    """The session would start on one host and be recorded on another."""
    transport = PerSessionTransport(set())
    diavlos = Diavlos(transport, SessionFactory())

    with pytest.raises(SessionHostError, match="'user@far'"):
        await diavlos.create_session(
            SessionType.TMUX, session_name="s", workspace="/w", host="user@far"
        )

    assert transport.commands == []
    assert diavlos.list_sessions(include_incomplete=True) == []


async def test_ssh_transport_sets_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host of an SSH transport needs no other mention."""
    transport = SSHTransport("user@far", multiplex=False)
    monkeypatch.setattr(transport, "run", PerSessionTransport({"diavlos-far"}).run)
    diavlos = Diavlos(transport, SessionFactory(), _remote_registry())

    assert await diavlos.session_status("far") is SessionStatus.ACTIVE


async def test_ssh_transport_records_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Recorded as local, the session would look vanished to a sweep of this machine."""
    transport = SSHTransport("user@far", multiplex=False)
    monkeypatch.setattr(transport, "run", AsyncMock(return_value="tmux 3.4\n1"))
    diavlos = Diavlos(transport, SessionFactory())

    session = await diavlos.create_session(SessionType.TMUX, session_name="s", workspace="/w")

    assert diavlos.registry.get_session(session.handle_id)["data"]["host"] == "user@far"
    with pytest.raises(SessionHostError, match="local machine"):
        await diavlos.create_session(SessionType.TMUX, session_name="s", workspace="/w", host=None)


@pytest.mark.parametrize("session_class", [DockerSession, TmuxSession, DtachSession])
def test_create_session_overloads(session_class: type[Session]) -> None:
    """Each overload must take exactly what `create()` of its session class takes."""
    signatures = [inspect.signature(overload) for overload in get_overloads(Diavlos.create_session)]
    [overload] = [
        signature
        for signature in signatures
        if str(signature.return_annotation).strip("'").endswith(session_class.__name__)
        or signature.return_annotation is session_class
    ]

    def keywords(signature: inspect.Signature) -> dict[str, tuple[Any, bool]]:
        return {
            name: (parameter.annotation, parameter.default is inspect.Parameter.empty)
            for name, parameter in signature.parameters.items()
            if parameter.kind is inspect.Parameter.KEYWORD_ONLY
        }

    expected = keywords(inspect.signature(session_class.create))
    assert keywords(overload) == {**expected, "user_data": (object, False)}


def _status(session_type: str) -> ToolStatus:
    return ToolStatus(session_type, usable=True, version="1", features=frozenset(), reason=None)


class _CustomRuntime(TmuxRuntime):
    session_type = "custom"

    @classmethod
    def check_command(cls) -> str | None:
        return "true"


class _CustomSession(TmuxSession):
    runtime_class = _CustomRuntime


@pytest.fixture
def custom_types(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Restore the registered session classes and schemas after the test."""
    monkeypatch.setattr(SessionFactory, "_session_classes", SessionFactory._session_classes.copy())
    schemas = registered_schemas()
    old_schemas = schemas.copy()
    yield
    schemas.clear()
    schemas.update(old_schemas)


@pytest.fixture
def host_checks(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Answer the shell check and the Docker check without reaching a host."""

    async def check_host(_transport: object, runtimes: list[type[Runtime]]) -> HostCheck:
        checked = [r.session_type for r in runtimes if r.check_command() is not None]
        return HostCheck({name: _status(name) for name in checked}, None)

    service = AsyncMock(return_value=_status("docker"))
    monkeypatch.setattr("diavlos.diavlos.check_host", check_host)
    monkeypatch.setattr(DockerRuntime, "check_service", service)
    return service


@pytest.mark.usefixtures("custom_types")
async def test_check_tools_order(host_checks: AsyncMock) -> None:
    """The built-in types keep their rank, custom types follow, and Docker is last."""
    SessionFactory.register("custom", _CustomSession)
    diavlos = Diavlos(ScriptedTransport(), SessionFactory(), host="user@host")

    types = [status.session_type for status in await diavlos.check_tools()]

    assert types == ["tmux", "screen", "dtach", "custom", "docker"]
    host_checks.assert_awaited_once_with("user@host")


@pytest.mark.usefixtures("custom_types", "host_checks")
@pytest.mark.parametrize("opts_in", [False, True])
async def test_check_tools_leaves_out(*, opts_in: bool) -> None:
    """A type that does not opt in, or that nothing can check, is left out."""

    class UncheckedRuntime(TmuxRuntime):
        session_type = "custom"

        @classmethod
        def check_command(cls) -> str | None:
            return None

    class UncheckedSession(TmuxSession):
        runtime_class = UncheckedRuntime if opts_in else _CustomRuntime
        automatic = opts_in

    SessionFactory.register("custom", UncheckedSession)

    statuses = await Diavlos(ScriptedTransport(), SessionFactory()).check_tools()

    assert [status.session_type for status in statuses] == ["tmux", "screen", "dtach", "docker"]


@pytest.mark.usefixtures("host_checks")
async def test_check_tools_records_nothing() -> None:
    registry = SessionRegistry()
    before = copy.deepcopy(registry.data)

    await Diavlos(ScriptedTransport(), SessionFactory(), registry).check_tools()

    assert registry.data == before


@pytest.mark.usefixtures("host_checks")
async def test_check_tools_unreachable_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "diavlos.diavlos.check_host", AsyncMock(side_effect=TransportError("ssh down"))
    )

    with pytest.raises(TransportError, match="ssh down"):
        await Diavlos(ScriptedTransport(), SessionFactory()).check_tools()


@pytest.mark.parametrize(
    ("session_class", "session_type"),
    [
        (TmuxSession, "tmux"),
        (ScreenSession, "screen"),
        (DtachSession, "dtach"),
        (DockerSession, "docker"),
    ],
)
def test_built_in_types_are_automatic(session_class: type[Session], session_type: str) -> None:
    assert session_class.automatic
    assert not Session.automatic
    # The property reads the class alone, so the session needs no state.
    assert object.__new__(session_class).session_type == session_type
