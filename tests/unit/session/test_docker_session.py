# SPDX-License-Identifier: Apache-2.0
"""Tests for the DockerSession class."""

import asyncio
import logging
import os
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import docker
import pytest
import requests
from docker.transport.sshconn import SSHHTTPAdapter

from diavlos import (
    ContainerOptions,
    DockerSession,
    Feature,
    ForwardSpec,
    MountAccess,
    MountSpec,
    ResourceState,
    SessionType,
    SSHFSConfig,
    ToolStatus,
)
from diavlos.exceptions import (
    DiavlosError,
    ForwardConfigurationError,
    ForwardSetupError,
    MountConfigurationError,
    MountRecoveryError,
    RegistryDataError,
    SessionExecutionError,
    SessionSetupError,
    SessionStateError,
    SessionTimeoutError,
    TransportError,
)
from diavlos.forward import ResolvedForward
from diavlos.mount import MountHealth, MountManager, ResolvedMount
from diavlos.private_directory import private_directory_command
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.runtime import RuntimeStatus
from diavlos.runtime.docker import DockerRuntime, docker_client, open_client
from diavlos.runtime.docker_late_mounts import LateMountRoot
from diavlos.runtime.docker_network import ContainerNetwork, published_ports
from diavlos.transport import LocalTransport, SSHTransport, Transport
from diavlos.transport.releasing import release_time_limit
from tests.processes import SETSID
from tests.unit.fakes import active_record, registry_mock
from tests.unit.forward.fakes import MasterRunner
from tests.unit.session.fakes import RecordingMountManager, exec_client
from tests.waiting import wait_until

pytestmark = pytest.mark.usefixtures("shared_kernel")


def test_session_init() -> None:
    """Test that DockerSession initializes correctly with the provided parameters."""
    mock_docker = MagicMock()
    mock_registry = registry_mock()
    mock_transport = MagicMock(spec=Transport)
    session = DockerSession(
        transport=mock_transport,
        handle_id="test-handle",
        host="user@host",
        container_id="12345",
        image="python:3.9",
        docker_client=mock_docker,
        registry=mock_registry,
    )
    assert session.handle_id == "test-handle"
    assert session.host == "user@host"
    assert session.container_id == "12345"
    assert session.image == "python:3.9"


async def test_run_cmd() -> None:
    """Test that run_cmd returns Docker command output."""
    mock_docker = MagicMock()
    mock_registry = registry_mock()
    mock_container = MagicMock()
    mock_docker.containers.get.return_value = mock_container
    mock_container.exec_run.return_value = (0, b"hello world")

    mock_transport = MagicMock(spec=Transport)
    session = DockerSession(
        transport=mock_transport,
        handle_id="test-handle",
        host="user@host",
        container_id="12345",
        image="python:3.9",
        docker_client=mock_docker,
        registry=mock_registry,
    )

    result = await session.run_cmd("echo hello world")
    assert result == "hello world"
    mock_docker.containers.get.assert_called_with("12345")
    mock_container.exec_run.assert_called_with("echo hello world")


async def test_run_cmd_failure() -> None:
    """Test that run_cmd raises a `SessionExecutionError` when the command fails."""
    mock_docker = MagicMock()
    mock_registry = registry_mock()
    mock_container = MagicMock()
    mock_docker.containers.get.return_value = mock_container
    mock_container.exec_run.return_value = (1, b"error")

    mock_transport = MagicMock(spec=Transport)
    session = DockerSession(
        transport=mock_transport,
        handle_id="test-handle",
        host="user@host",
        container_id="12345",
        image="python:3.9",
        docker_client=mock_docker,
        registry=mock_registry,
    )

    with pytest.raises(SessionExecutionError, match="Command failed with exit code 1: error"):
        await session.run_cmd("false")


async def test_terminate() -> None:
    """Test that terminate stops the container and clears the registry."""
    mock_docker = MagicMock()
    mock_container = _named_container("diavlos", {"diavlos.handle": "test-handle"})
    mock_container.id = "12345"
    mock_docker.containers.get.return_value = mock_container
    registry = SessionRegistry()
    registry.set_session(
        "test-handle",
        {
            "handle_id": "test-handle",
            "host": "user@host",
            "container_id": "12345",
            "image": "python:3.9",
            "stop_timeout": 1,
            "session_root": {"path": "/tmp/diavlos-session-test-handle", "state": "planned"},
        },
        SessionType.DOCKER,
    )

    mock_transport = MagicMock(spec=Transport)
    session = DockerSession(
        transport=mock_transport,
        handle_id="test-handle",
        host="user@host",
        container_id="12345",
        image="python:3.9",
        docker_client=mock_docker,
        registry=registry,
    )

    await session.terminate()
    mock_container.stop.assert_called_once_with(timeout=1)
    mock_container.remove.assert_called_once()
    assert registry.get_session("test-handle") is None


@patch("docker.DockerClient")
@patch("docker.from_env")
async def test_docker_session_from_registry_data(mock_from_env, mock_docker_client) -> None:
    """Test that from_registry_data correctly reconstructs a DockerSession."""
    mock_registry = SessionRegistry()
    mock_transport = MagicMock(spec=Transport)
    data = {
        "handle_id": "test-handle",
        "host": None,
        "container_id": "12345",
        "image": "python:3.9",
        "stop_timeout": 1,
        "session_root": {"path": "/tmp/diavlos-session-test-handle", "state": "planned"},
    }
    mock_registry.set_session("test-handle", data, SessionType.DOCKER)

    session = await DockerSession.from_registry_data(data, mock_transport, mock_registry)
    assert isinstance(session, DockerSession)
    assert session.handle_id == "test-handle"
    assert session.host is None
    mock_from_env.assert_called_once()

    data_remote = data.copy()
    data_remote["host"] = "user@host"
    session_remote = await DockerSession.from_registry_data(
        data_remote, mock_transport, mock_registry
    )
    assert session_remote.host == "user@host"
    mock_docker_client.assert_called_once_with(base_url="ssh://user@host")


@patch("diavlos.runtime.docker.docker.from_env")
async def test_create_records_first(
    mock_from_env: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed registry write happens first, so no container exists to orphan."""
    client = MagicMock()
    container = MagicMock(id="container-id")
    client.containers.run.return_value = container
    mock_from_env.return_value = client
    registry = SessionRegistry()
    registry.set_session(
        "baseline",
        {
            "handle_id": "baseline",
            "host": None,
            "container_id": "c",
            "image": "alpine",
            "stop_timeout": 1,
            "session_root": {"path": "/tmp/diavlos-session-baseline", "state": "planned"},
        },
        SessionType.DOCKER,
    )

    monkeypatch.setattr(
        registry, "set_session", MagicMock(side_effect=OSError("registry write failed"))
    )
    container.remove.side_effect = RuntimeError("container cleanup failed")
    client.close.side_effect = RuntimeError("client cleanup failed")

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(OSError, match="registry write failed"),
    ):
        await DockerSession.create(MagicMock(spec=Transport), registry, image="alpine:3.20")

    assert registry.list_sessions() == ["baseline"]
    client.containers.run.assert_not_called()
    container.remove.assert_not_called()
    client.close.assert_called_once_with()


@patch("diavlos.runtime.docker.docker.from_env")
async def test_create_failure_closes_client(mock_from_env: MagicMock) -> None:
    """A client is closed, and the provisional record rolled back, if no container starts."""
    client = MagicMock()
    client.containers.run.side_effect = docker.errors.APIError("container run failed")
    client.containers.get.side_effect = docker.errors.NotFound("gone")
    mock_from_env.return_value = client
    registry = SessionRegistry()

    with pytest.raises(
        SessionSetupError, match=r"Failed to create docker session '.*': .*container run failed$"
    ):
        await DockerSession.create(MagicMock(spec=Transport), registry, image="alpine:3.20")

    assert registry.list_sessions(include_incomplete=True) == []
    client.close.assert_called_once_with()


@patch("diavlos.runtime.docker.docker.from_env")
async def test_cancelled_open_closes_client(mock_from_env: MagicMock) -> None:
    """The thread that opens it cannot be stopped, so the client arrives after the caller left."""
    client = MagicMock()
    release = threading.Event()

    def from_env() -> MagicMock:
        release.wait(10)
        return client

    mock_from_env.side_effect = from_env
    closed = threading.Event()
    client.close.side_effect = closed.set
    opening = asyncio.create_task(open_client(None))
    await asyncio.sleep(0.01)
    opening.cancel()

    with pytest.raises(asyncio.CancelledError):
        await opening
    client.close.assert_not_called()

    release.set()
    assert await asyncio.to_thread(closed.wait, 10)


@pytest.mark.parametrize("refused", [False, True])
@patch("diavlos.runtime.docker.docker.from_env")
async def test_create_waits_for_start(mock_from_env: MagicMock, *, refused: bool) -> None:
    """Cancelled sooner, the container would start after a cleanup that could not find it."""
    client = MagicMock()
    registry = SessionRegistry()
    release, started = threading.Event(), threading.Event()

    def run(*_args: object, **_kwargs: object) -> MagicMock:
        started.set()
        release.wait(10)
        if refused:
            client.containers.get.side_effect = docker.errors.NotFound("gone")
            msg = "pull access denied"
            raise docker.errors.APIError(msg)
        return MagicMock(id="container-id")

    client.containers.run.side_effect = run
    mock_from_env.return_value = client
    creating = asyncio.create_task(
        DockerSession.create(MagicMock(spec=Transport), registry, image="alpine")
    )
    assert await asyncio.to_thread(started.wait, 10)

    creating.cancel()
    await asyncio.sleep(0.05)
    creating.cancel()
    await asyncio.sleep(0.05)
    assert not creating.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await creating
    assert registry.list_sessions(include_incomplete=True) == []
    client.close.assert_called_once_with()


@pytest.mark.parametrize("stuck", [False, True])
async def test_cancelled_removal_ends_first(
    monkeypatch: pytest.MonkeyPatch, *, stuck: bool
) -> None:
    """Left running, it would make a retry fail, but a host may also have stopped answering."""
    if stuck:
        monkeypatch.setattr("diavlos.runtime.docker.SETTLE_SECONDS", 0.2)
    client, container = MagicMock(), MagicMock()
    client.containers.get.return_value = container
    release, started = threading.Event(), threading.Event()

    def stop(**_kwargs: object) -> None:
        started.set()
        release.wait(10)

    container.stop.side_effect = stop
    removing = asyncio.create_task(DockerRuntime.kill(client, "container-id", stop_timeout=0))
    assert await asyncio.to_thread(started.wait, 10)

    removing.cancel()
    await asyncio.sleep(0.05)
    assert not removing.done()

    if not stuck:
        release.set()
    await asyncio.wait([removing], timeout=5)
    assert removing.done()
    with pytest.raises(asyncio.CancelledError):
        await removing
    assert container.remove.called != stuck
    release.set()


@patch("diavlos.runtime.docker.docker.from_env")
async def test_create_missing_image(
    mock_from_env: MagicMock,
) -> None:
    """A missing image is reported by the daemon's reason, not the HTTP request it failed on."""
    client = MagicMock()
    explanation = "pull access denied for nosuch, repository does not exist"
    client.containers.run.side_effect = docker.errors.ImageNotFound(
        "404 Client Error for http+docker://ssh/v1.56/images/create?fromImage=nosuch",
        explanation=explanation,
    )
    client.containers.get.side_effect = docker.errors.NotFound("gone")
    mock_from_env.return_value = client

    with pytest.raises(SessionSetupError) as excinfo:
        await DockerSession.create(MagicMock(spec=Transport), SessionRegistry(), image="nosuch:1")

    message = str(excinfo.value)
    assert message.endswith(f": Could not start a container from image 'nosuch:1': {explanation}")
    assert "http+docker" not in message


@patch("diavlos.runtime.docker.docker.from_env")
async def test_rebuild_failure_closes_client(
    mock_from_env: MagicMock,
) -> None:
    """Rebuild failures do not leak the client allocated for reconstruction."""
    client = MagicMock()
    mock_from_env.return_value = client
    incomplete_data = {
        "handle_id": "test-handle",
        "host": None,
        "image": "alpine:3.20",
    }

    with pytest.raises(KeyError, match="container_id"):
        await DockerSession.from_registry_data(
            incomplete_data, MagicMock(spec=Transport), MagicMock()
        )

    client.close.assert_called_once_with()


_SESSION_ROOT = "/tmp/diavlos-session-test-handle"
_STAGING_ROOT = f"{_SESSION_ROOT}/docker"
_LOGGER = "diavlos.session.docker_session"


def _registry_without_record() -> MagicMock:
    """Return a registry that holds no session record."""
    return registry_mock(**{"get_session.return_value": None})


def _active_registry() -> MagicMock:
    """Return a registry whose `test-handle` is active and owns nothing but its root."""
    return registry_mock(**{"get_session.return_value": active_record("test-handle")})


@contextmanager
def _fixed_staging(token: str = "0" * 32) -> Generator[str]:
    """Pin the per-transfer staging directory so its path can be asserted exactly."""
    with patch("uuid.uuid4", return_value=uuid.UUID(token)):
        yield f"{_STAGING_ROOT}/{token}"


def _staging_command(staging: str) -> str:
    """The command a transfer runs to create its own staging directory."""
    return private_directory_command(PurePosixPath(staging), root=PurePosixPath(_SESSION_ROOT))


def _removal_command(staging: str) -> str:
    """The cleanup a finished transfer runs for its own staging directory."""
    return f"rm -rf -- {staging}"


async def test_upload_staging() -> None:
    transport = MagicMock(spec=Transport)
    session = DockerSession(
        transport=transport,
        handle_id="test-handle",
        host=None,
        container_id="container-id",
        image="alpine:3.20",
        docker_client=MagicMock(),
        registry=_active_registry(),
    )

    with _fixed_staging() as staging:
        await session.sync_local_to_remote("/work/source.txt", "/workspace/")

    transport.run.assert_any_call(_staging_command(staging))
    transport.push.assert_called_once_with("/work/source.txt", f"{staging}/source.txt")
    transport.run.assert_any_call(f"docker cp {staging}/source.txt container-id:/workspace/")
    transport.run.assert_any_call(_removal_command(staging))


@pytest.mark.parametrize(
    ("remote_path", "name"),
    [
        ("/workspace/result.txt", "result.txt"),
        ("/workspace/.", "workspace"),
        ("/workspace/..", "content"),
        ("/", "content"),
    ],
)
async def test_download_staging(remote_path: str, name: str) -> None:
    """The staged copy has a name of its own, also if the path doesn't end in one."""
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""
    session = DockerSession(
        transport=transport,
        handle_id="test-handle",
        host=None,
        container_id="container-id",
        image="alpine:3.20",
        docker_client=MagicMock(),
        registry=_active_registry(),
    )

    with _fixed_staging() as staging:
        await session.sync_remote_to_local(remote_path, "/work/")

    transport.run.assert_any_call(_staging_command(staging))
    transport.run.assert_any_call(f"docker cp container-id:{remote_path} {staging}/{name}")
    transport.pull.assert_called_once_with(f"{staging}/{name}", "/work/")
    transport.run.assert_any_call(_removal_command(staging))


class RecordingProvider:
    """Mount provider fake whose health result the tests choose."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.health_result = MountHealth.HEALTHY

    async def health(self, mount_path: str, tag: str | None = None) -> MountHealth:
        """Report the configured health for a bound mount."""
        self.events.append("health")
        return self.health_result


class EventRegistry(SessionRegistry):
    """Registry that also collects the mount and runtime events tests assert on."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []
        self.prepare_error: Exception | None = None
        self.provider = RecordingProvider(self.events)


class RecordingDockerMountManager(RecordingMountManager):
    """Session-level fake exposing Docker mount orchestration events."""

    def __init__(self, transport: Any, registry: Any, handle_id: str, **_: Any) -> None:
        super().__init__(transport, registry, handle_id)
        self.provider = registry.provider

    @property
    def late_directory(self) -> str:
        """Name the late-mount directory like the real manager."""
        return f"/tmp/diavlos-session-{self.handle_id}/mounts/late"

    async def health_all(self, mounts: Sequence[ResolvedMount]) -> list[MountHealth]:
        """Probe each mount through the recording provider, in declaration order."""
        return [await self.provider.health(mount.host_path) for mount in mounts]

    async def prepare(
        self,
        specs: Sequence[MountSpec],
        *,
        staged: bool,
        late: bool = False,
    ) -> list[ResolvedMount]:
        """Resolve staged host paths and record them like the real manager."""
        assert staged
        self.events.append("mount")
        if self.registry.prepare_error is not None:
            raise self.registry.prepare_error
        mounts = [
            ResolvedMount(
                spec,
                f"/tmp/diavlos-session-{self.handle_id}/mounts/{index}",
                state=ResourceState.OWNED,
            )
            for index, spec in enumerate(specs)
        ]
        self.registry.update_session_data(
            self.handle_id,
            {"mounts": [mount.to_dict() for mount in mounts]},
        )
        return mounts

    async def release_all(self) -> None:
        """Expose mount release after the container is removed."""
        self.events.append("unmount")


@pytest.fixture
def mounted_docker(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, EventRegistry]:
    """Patch the Docker client and mount manager used by mounted creation."""
    client = MagicMock()
    registry = EventRegistry()

    def run_container(*_args: Any, **_kwargs: Any) -> MagicMock:
        registry.events.append("runtime")
        return MagicMock(id="container-id")

    client.containers.run.side_effect = run_container
    monkeypatch.setattr("diavlos.runtime.docker.docker.from_env", lambda: client)
    for target in (
        "diavlos.session.lifecycle.MountManager",
        "diavlos.session.docker_session.MountManager",
        "diavlos.session.session.MountManager",
    ):
        monkeypatch.setattr(target, RecordingDockerMountManager)
    return client, registry


async def _create_mounted(registry: SessionRegistry, **kwargs: Any) -> DockerSession:
    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"):
        return await DockerSession.create(
            MagicMock(spec=Transport),
            registry,
            image="alpine:3.20",
            mounts=[
                MountSpec("/src", "/work"),
                MountSpec("/cache", "/cache", MountAccess.READ_WRITE),
            ],
            mount_config=SSHFSConfig("caller"),
            **kwargs,
        )


async def test_create_binds_mounts(mounted_docker) -> None:
    """Resolved staging paths are bound at their public targets with their access modes."""
    client, registry = mounted_docker

    session = await _create_mounted(registry)

    volumes = client.containers.run.call_args.kwargs["volumes"]
    assert volumes == {
        "/tmp/diavlos-session-new-handle/mounts/0": {"bind": "/work", "mode": "ro"},
        "/tmp/diavlos-session-new-handle/mounts/1": {"bind": "/cache", "mode": "rw"},
    }
    assert session.container_id == "container-id"
    assert registry.get_session("new-handle")["state"] == "active"


async def test_create_prepares_mounts_first(mounted_docker) -> None:
    """Mounts must be healthy before the runtime that binds them exists."""
    _, registry = mounted_docker

    await _create_mounted(registry)

    assert registry.events == ["mount", "runtime"]


async def test_create_container_name(mounted_docker) -> None:
    """A recorded name lets cleanup find a container whose id was never stored."""
    client, registry = mounted_docker

    await _create_mounted(registry)

    assert client.containers.run.call_args.kwargs["name"] == "diavlos-new-handle"
    assert registry.get_session("new-handle")["data"]["runtime"] == {
        "name": "diavlos-new-handle",
        "state": "owned",
    }
    assert registry.get_session("new-handle")["data"]["container_id"] == "container-id"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"mounts": [MountSpec("/src", "/work")]}, "typed SSHFSConfig"),
        (
            {"mounts": [MountSpec("/src", "/work")], "mount_config": "caller"},
            "typed SSHFSConfig",
        ),
        (
            {"mounts": ["/src:/work"], "mount_config": SSHFSConfig("caller")},
            "only MountSpec values",
        ),
        ({"late_mount_root": "/mnt/late"}, "late mounts require a typed SSHFSConfig"),
    ],
)
@patch("diavlos.runtime.docker.docker.from_env")
async def test_create_rejects_untyped_config(
    mock_from_env: MagicMock, kwargs: dict[str, Any], message: str
) -> None:
    """Invalid mounts are rejected even when no Docker daemon is available."""
    mock_from_env.side_effect = docker.errors.DockerException("Docker daemon unavailable")
    registry = SessionRegistry()
    transport = MagicMock(spec=Transport)

    with pytest.raises(MountConfigurationError, match=message):
        await DockerSession.create(transport, registry, image="alpine:3.20", **kwargs)

    mock_from_env.assert_not_called()
    transport.run.assert_not_called()
    assert registry.list_sessions(include_incomplete=True) == []


async def test_create_mount_failure(mounted_docker) -> None:
    """A failed mount preparation must not start a container."""
    client, registry = mounted_docker
    registry.prepare_error = SessionSetupError("mount failed")

    with pytest.raises(SessionSetupError, match="Failed to create docker session"):
        await _create_mounted(registry)

    assert registry.events == ["mount", "unmount"]
    client.containers.run.assert_not_called()
    assert registry.list_sessions(include_incomplete=True) == []


async def test_create_container_failure(mounted_docker) -> None:
    """A failed container run releases the mounts the attempt acquired."""
    client, registry = mounted_docker
    client.containers.run.side_effect = docker.errors.APIError("container run failed")

    with pytest.raises(SessionSetupError, match="Failed to create docker session"):
        await _create_mounted(registry)

    assert registry.events == ["mount", "unmount"]
    assert registry.list_sessions(include_incomplete=True) == []
    client.close.assert_called_once_with()


async def test_terminate_order(mounted_docker) -> None:
    """Mounts are released only after the container binding them is gone."""
    client, registry = mounted_docker
    session = await _create_mounted(registry)
    registry.events.clear()
    container = _named_container("diavlos-new-handle", {"diavlos.handle": "new-handle"})
    container.id = "container-id"
    client.containers.get.return_value = container

    await session.terminate()

    assert registry.events == ["unmount"]
    container.stop.assert_called_once_with(timeout=1)
    container.remove.assert_called_once_with(v=True)
    assert registry.get_session("new-handle") is None


async def test_rebuild_verifies_mounts(mounted_docker) -> None:
    """Rebuilding a mounted session checks the health of every bound mount."""
    _, registry = mounted_docker
    await _create_mounted(registry)
    data = registry.get_session("new-handle")["data"]
    registry.events.clear()

    session = await DockerSession.from_registry_data(data, MagicMock(spec=Transport), registry)

    assert registry.events == ["health", "health"]
    assert session.container_id == "container-id"


@pytest.mark.parametrize("health", [MountHealth.ABSENT, MountHealth.STALE, MountHealth.FOREIGN])
async def test_rebuild_reports_unseen_mount(
    mounted_docker,
    health: MountHealth,
) -> None:
    """A remount on the host never reaches a running container, so rebuild fails loudly."""
    _, registry = mounted_docker
    await _create_mounted(registry)
    data = registry.get_session("new-handle")["data"]
    registry.provider.health_result = health

    with pytest.raises(MountRecoveryError, match="terminate the session"):
        await DockerSession.from_registry_data(data, MagicMock(spec=Transport), registry)


async def test_status_of_missing_container(mounted_docker) -> None:
    """A removed container is reported absent without changing anything."""
    client, registry = mounted_docker
    await _create_mounted(registry)
    data = registry.get_session("new-handle")["data"]

    assert await DockerSession.record_runtime_status(data, MagicMock()) is RuntimeStatus.PRESENT

    client.containers.get.side_effect = docker.errors.NotFound("gone")
    assert await DockerSession.record_runtime_status(data, MagicMock()) is RuntimeStatus.ABSENT


def _creating_record(registry: SessionRegistry, name: str) -> dict[str, Any]:
    registry.set_session(
        "h",
        {
            "handle_id": "h",
            "host": None,
            "container_id": "",
            "image": "alpine:3.20",
            "stop_timeout": 1,
            "runtime": {"name": name, "state": "acquiring"},
            "session_root": {"path": "/tmp/diavlos-session-h", "state": "planned"},
        },
        SessionType.DOCKER,
        state=SessionRecordState.CREATING,
    )
    return registry.get_session("h")


async def test_cleanup_removes_named_container(mounted_docker) -> None:
    """A crash before the container id is recorded still cleans up by name."""
    client, registry = mounted_docker
    record = _creating_record(registry, "diavlos-h")
    container = _named_container("diavlos-h", {"diavlos.handle": "h"})
    client.containers.get.return_value = container

    await DockerSession.cleanup_record("h", record, MagicMock(), registry)

    client.containers.get.assert_called_once_with("diavlos-h")
    container.remove.assert_called_once_with(v=True)
    assert registry.get_session("h") is None


def _session(**overrides: Any) -> DockerSession:
    """Build a DockerSession over mocks, overriding whichever fields a test needs."""
    fields: dict[str, Any] = {
        "transport": MagicMock(spec=Transport),
        "handle_id": "test-handle",
        "host": None,
        "container_id": "container-id",
        "image": "alpine:3.20",
        "docker_client": MagicMock(),
        "registry": _active_registry(),
    }
    return DockerSession(**(fields | overrides))


async def test_terminate_requires_kill_children() -> None:
    """Terminate cannot leave the processes of a container running."""
    session = _session()

    with pytest.raises(ValueError, match="kill_children"):
        await session.terminate(kill_children=False)
    with pytest.raises(ValueError, match="kill_children"):
        await DockerSession.cleanup_record(
            "h", {}, session.transport, session.registry, kill_children=False
        )

    session.docker_client.containers.get.assert_not_called()
    session.docker_client.close.assert_not_called()


async def test_terminate_closes_the_docker_client() -> None:
    """A terminated session releases the SSH connection its client holds."""
    client = MagicMock()
    registry = registry_mock()
    registry.get_session.return_value = None
    session = _session(docker_client=client, registry=registry)

    await session.terminate()

    client.close.assert_called_once_with()


async def test_terminate_failure_closes_client() -> None:
    """A failed release still closes the client instead of leaking the connection."""
    client = MagicMock()
    registry = registry_mock()
    session = _session(docker_client=client, registry=registry)
    registry.get_session.side_effect = RuntimeError("registry unavailable")

    with pytest.raises(RuntimeError, match="registry unavailable"):
        await session.terminate()

    client.close.assert_called_once_with()


def test_unsafe_handle_is_refused() -> None:
    """A tampered handle cannot make a transfer create or remove a directory elsewhere."""
    with pytest.raises(RegistryDataError, match="handle"):
        _session(handle_id="x/../../../home/u")


def test_context_manager_closes_client() -> None:
    """Using a session as a context manager closes its client on exit."""
    client = MagicMock()

    with _session(docker_client=client) as session:
        assert session.container_id == "container-id"

    client.close.assert_called_once_with()


def test_close_swallows_client_failures() -> None:
    """A client that fails to close never masks the caller's own result."""
    client = MagicMock()
    client.close.side_effect = RuntimeError("close failed")

    _session(docker_client=client).close()


def test_context_has_container_id() -> None:
    """Manifest paths can substitute `{container_id}` for a Docker session."""
    session = _session()

    assert session._context_vars() == {
        "handle_id": "test-handle",
        "container_id": "container-id",
    }


async def test_interactive_shell_quotes_id() -> None:
    """A container id is never interpolated into the shell unquoted."""
    transport = MagicMock(spec=Transport)
    session = _session(transport=transport, container_id="weird id;rm -rf /")

    await session.interactive_shell()

    transport.interactive.assert_called_once_with(
        "exec docker exec -it 'weird id;rm -rf /' /bin/sh -c "
        "'if command -v bash >/dev/null 2>&1; then exec bash; fi; exec sh'"
    )


async def test_failed_sync_removes_staging() -> None:
    """A failed transfer still leaves no staging directory behind on the host."""
    transport = MagicMock(spec=Transport)
    transport.push.side_effect = RuntimeError("push failed")
    session = _session(transport=transport)

    with _fixed_staging() as staging, pytest.raises(RuntimeError, match="push failed"):
        await session.sync_local_to_remote("/work/source.txt", "/workspace/")

    transport.run.assert_any_call(_removal_command(staging))


async def test_run_cmd_wraps_docker_sdk_failures() -> None:
    """A daemon failure surfaces as a Diavlos exception, not a Docker one."""
    client = MagicMock()
    client.containers.get.side_effect = docker.errors.APIError("daemon down")
    session = _session(docker_client=client)

    with pytest.raises(SessionExecutionError, match="Could not run a command"):
        await session.run_cmd("ls")


async def test_concurrent_syncs_are_separate() -> None:
    """Two transfers of one session must not share, overwrite, or remove each other's staging."""
    transport = MagicMock(spec=Transport)
    session = _session(transport=transport)

    await session.sync_local_to_remote("/work/source.txt", "/workspace/")
    await session.sync_local_to_remote("/other/source.txt", "/workspace/")

    staged = [args[1] for args, _ in transport.push.call_args_list]
    assert len(staged) == 2
    assert staged[0] != staged[1]
    for path in staged:
        assert path.startswith(f"{_STAGING_ROOT}/")
        transport.run.assert_any_call(_staging_command(path.removesuffix("/source.txt")))


@pytest.mark.parametrize(
    ("source", "name"), [("project", "project"), (".", "work"), ("project/..", "work")]
)
async def test_upload_staging_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, name: str
) -> None:
    """The container gets this name, and `..` as a name would leave the staging directory."""
    work = tmp_path / "work"
    (work / "project").mkdir(parents=True)
    monkeypatch.chdir(work)
    transport = MagicMock(spec=Transport)

    with _fixed_staging() as staging:
        session = _session(transport=transport)
        await session.sync_local_to_remote(source, "/workspace/")

    transport.push.assert_called_once_with(source, f"{staging}/{name}")
    commands = [args[0] for args, _ in transport.run.call_args_list]
    assert any(
        f"docker cp {staging}/{name} {session.container_id}:/workspace/" in command
        for command in commands
    )


async def test_transfer_keeps_staging_root() -> None:
    """Removing the root per transfer would race a concurrent transfer creating its own."""
    transport = MagicMock(spec=Transport)
    session = _session(transport=transport)

    await session.sync_local_to_remote("/work/source.txt", "/workspace/")

    commands = [args[0] for args, _ in transport.run.call_args_list]
    assert f"rm -rf -- {_STAGING_ROOT}" not in commands
    assert not any("rmdir" in command for command in commands)


def _docker_session(container: MagicMock) -> DockerSession:
    """A Docker session whose client hands back one prepared container."""
    client = MagicMock()
    client.containers.get.return_value = container
    return _exec_session(client)


def _exec_session(client: MagicMock) -> DockerSession:
    """A Docker session on a prepared client."""
    return DockerSession(
        transport=MagicMock(spec=Transport),
        handle_id="handle",
        host=None,
        container_id="12345",
        image="python:3.12",
        docker_client=client,
        registry=registry_mock(),
    )


async def test_exec_cmd_separates_streams() -> None:
    """A pipeline or redirection means in Docker what it means in the other backends."""
    client = exec_client(0, (b"out", b"err"))

    result = await _exec_session(client).exec_cmd("echo out | cat")

    client.api.exec_create.assert_called_once_with(
        "12345", ["/bin/sh", "-c", "echo out | cat"], workdir=None, environment=None
    )
    assert (result.exit_code, result.stdout, result.stderr) == (0, "out", "err")


async def test_context_reads_home() -> None:
    """The container has a home of its own, and only a shell expands `$HOME`."""
    client = exec_client(0, (b"/home/app", None))

    context = await _exec_session(client).get_context()

    assert context == {"handle_id": "handle", "container_id": "12345", "home": "/home/app"}
    (_, argv), _ = client.api.exec_create.call_args
    assert argv[:2] == ["/bin/sh", "-c"]


async def test_context_without_home() -> None:
    """`get_context` falls back when the container has no home."""
    client = exec_client(2, (None, b"HOME: parameter not set"))

    assert (await _exec_session(client).get_context())["home"] == "/root"


async def test_exec_cmd_non_zero_exit() -> None:
    """Unlike run_cmd, exec_cmd leaves the verdict to the caller."""
    client = exec_client(3, (None, b"boom"))

    result = await _exec_session(client).exec_cmd("false")

    assert (result.exit_code, result.stdout, result.stderr) == (3, "", "boom")
    with pytest.raises(SessionExecutionError, match="exit code 3"):
        result.check()


@pytest.mark.parametrize("timeout", [None, 5])
async def test_exec_cmd_scope(timeout: float | None) -> None:
    """`exec_cmd` gives Docker the directory and environment."""
    client = exec_client(0, (None, None))

    await _exec_session(client).exec_cmd("true", cwd="/work", env={"A": "x y"}, timeout=timeout)

    client.api.exec_create.assert_called_once_with(
        "12345", ["/bin/sh", "-c", "true"], workdir="/work", environment={"A": "x y"}
    )


async def test_exec_cmd_rejects_relative_cwd() -> None:
    """`exec_cmd` refuses a relative directory before running."""
    client = exec_client(0)

    with pytest.raises(ValueError, match="absolute"):
        await _exec_session(client).exec_cmd("true", cwd="work")

    client.api.exec_create.assert_not_called()


async def test_exec_cmd_reports_a_daemon_failure() -> None:
    client = exec_client(0)
    client.api.exec_create.side_effect = docker.errors.APIError("down")

    with pytest.raises(SessionExecutionError, match="Could not run a command"):
        await _exec_session(client).exec_cmd("true")


async def test_exec_cmd_without_exit_code() -> None:
    """An unknown outcome must not pass for a success."""
    client = exec_client(None, (b"", b""))

    with pytest.raises(SessionExecutionError, match="no exit code"):
        await _exec_session(client).exec_cmd("true")


async def test_exec_cmd_returns_the_end() -> None:
    client = exec_client(3, (b"first ", b"err"), (b"last", None))

    result = await _exec_session(client).exec_cmd("make", max_output_bytes=4)

    assert (result.exit_code, result.stdout, result.stderr) == (3, "last", "err")
    assert (result.stdout_size, result.stderr_size, result.truncated) == (10, 3, True)


async def test_exec_cmd_rejects_a_negative_limit() -> None:
    client = exec_client(0)

    with pytest.raises(ValueError, match="must not be negative"):
        await _exec_session(client).exec_cmd("true", max_output_bytes=-1)

    client.api.exec_create.assert_not_called()


async def test_exec_cmd_timeout() -> None:
    """A timeout reports that Diavlos stopped waiting, not that the work was stopped."""
    client = exec_client(0, (b"partial ", None), (b"out", b"partial err"), ends=False)

    try:
        with pytest.raises(SessionTimeoutError, match="did not finish within") as raised:
            await _exec_session(client).exec_cmd("sleep 30", timeout=0.5)
    finally:
        client.daemon.close()

    assert (raised.value.stdout, raised.value.stderr) == ("partial out", "partial err")


async def test_exec_cmd_result_in_time() -> None:
    """`exec_cmd` with a timeout returns a result that arrives in time."""
    client = exec_client(0, (b"quick", None))

    result = await _exec_session(client).exec_cmd("true", timeout=5)

    assert (result.exit_code, result.stdout, result.stderr) == (0, "quick", "")


async def test_capture_output() -> None:
    container = MagicMock()
    container.logs.return_value = b"first\nsecond\n"

    assert await _docker_session(container).capture_output(lines=20) == "first\nsecond\n"

    container.logs.assert_called_once_with(tail=20)


async def test_capture_output_daemon_failure() -> None:
    container = MagicMock()
    container.logs.side_effect = docker.errors.APIError("down")

    with pytest.raises(SessionExecutionError, match="Could not read the logs"):
        await _docker_session(container).capture_output()


async def test_capture_output_rejects_bad_limit() -> None:
    container = MagicMock()

    with pytest.raises(ValueError, match="lines must be a positive integer"):
        await _docker_session(container).capture_output(lines=-1)

    container.logs.assert_not_called()


def _container_attrs(
    *, address: str = "172.17.0.2", published: dict[int, int] | None = None
) -> dict[str, Any]:
    """Inspection data naming a container's address and the host ports it publishes."""
    ports = {
        f"{port}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(host_port)}]
        for port, host_port in (published or {}).items()
    }
    return {"NetworkSettings": {"Networks": {"default": {"IPAddress": address}}, "Ports": ports}}


async def test_remote_forward_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker picks a free port on its own host, so the tunnel goes wherever it chose."""
    client = MagicMock()
    client.containers.run.return_value = MagicMock(id="container-id")
    client.containers.get.return_value = MagicMock(attrs=_container_attrs(published={80: 49153}))
    monkeypatch.setattr("diavlos.runtime.docker.docker.DockerClient", lambda **_kwargs: client)
    opened: list[str] = []

    class RecordingRunner:
        async def run(self, command: str) -> str:
            opened.append(command)
            return ""

    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", RecordingRunner)

    session = await DockerSession.create(
        MagicMock(spec=Transport),
        SessionRegistry(),
        image="alpine:3.20",
        host="user@host",
        forwards=[ForwardSpec(remote_port=80, local_port=9111)],
    )

    assert client.containers.run.call_args.kwargs["ports"] == {"80/tcp": [("127.0.0.1", None)]}
    assert opened[1].endswith("-O forward -L 127.0.0.1:9111:127.0.0.1:49153 -- user@host")
    assert session.forwards[0].target == ("127.0.0.1", 49153)


async def test_local_forward_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No tunnel runs to a local container, so the published port is the offered one."""
    client = MagicMock()
    client.containers.run.return_value = MagicMock(id="container-id")
    monkeypatch.setattr("diavlos.runtime.docker.docker.from_env", lambda: client)

    await DockerSession.create(
        MagicMock(spec=Transport),
        SessionRegistry(),
        image="alpine:3.20",
        forwards=[ForwardSpec(remote_port=80, local_port=9111)],
    )

    assert client.containers.run.call_args.kwargs["ports"] == {"80/tcp": [("127.0.0.1", 9111)]}


@pytest.mark.parametrize(("local", "hosts"), [(True, [8080, 8081]), (False, [None])])
def test_forwards_share_a_container_port(*, local: bool, hosts: list[int | None]) -> None:
    """A local container publishes every local port; tunnels can share one published port."""
    forwards = [
        ResolvedForward(ForwardSpec(remote_port=80, local_port=port), port, "")
        for port in (8080, 8081)
    ]

    assert published_ports(forwards, local=local) == {
        "80/tcp": [("127.0.0.1", host) for host in hosts]
    }


async def test_local_forward_free_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The container's port is not the caller's, so its number may be taken here."""
    client = MagicMock()
    client.containers.run.return_value = MagicMock(id="container-id")
    monkeypatch.setattr("diavlos.runtime.docker.docker.from_env", lambda: client)
    monkeypatch.setattr("diavlos.forward.manager._free_port", lambda _taken: 41273)

    session = await DockerSession.create(
        MagicMock(spec=Transport),
        SessionRegistry(),
        image="alpine:3.20",
        forwards=[ForwardSpec(remote_port=80)],
    )

    assert client.containers.run.call_args.kwargs["ports"] == {"80/tcp": [("127.0.0.1", 41273)]}
    assert session.forwards[0].local_port == 41273


@pytest.mark.parametrize("host", [None, "user@host"])
async def test_create_rejects_other_host_forward(
    monkeypatch: pytest.MonkeyPatch, host: str | None
) -> None:
    """A Docker forward reaches a port of the container, never another address."""
    client = MagicMock()
    monkeypatch.setattr("diavlos.runtime.docker.docker.DockerClient", lambda **_kwargs: client)
    monkeypatch.setattr("diavlos.runtime.docker.docker.from_env", lambda: client)
    runner = MagicMock(spec=Transport)
    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", lambda: runner)

    with pytest.raises(ForwardConfigurationError, match="target_host"):
        await DockerSession.create(
            MagicMock(spec=Transport),
            SessionRegistry(),
            image="alpine:3.20",
            host=host,
            forwards=[ForwardSpec(remote_port=5432, target_host="db")],
        )

    client.containers.run.assert_not_called()
    runner.run.assert_not_called()


async def test_create_keeps_option_mounts(
    mounted_docker,
) -> None:
    """Create keeps the mounts of the options beside the late mount directory."""
    client, registry = mounted_docker
    volume = docker.types.Mount("/cache", "cache")
    options = ContainerOptions(extra={"mounts": [volume]})

    await _create_mounted(registry, late_mount_root="/mnt/late", options=options)

    first, late = client.containers.run.call_args.kwargs["mounts"]
    assert first == volume
    assert late["Target"] == "/mnt/late"
    assert options.extra["mounts"] == [volume]


@pytest.mark.parametrize(
    "kwargs", [{"mounts": [MountSpec("/src", "/dst")]}, {"late_mount_root": "/mnt/late"}]
)
async def test_create_refuses_mounts_in_virtual_machine(
    mounted_docker, shared_kernel: AsyncMock, kwargs: dict[str, Any]
) -> None:
    """A container there would find an empty directory in place of the files."""
    client, registry = mounted_docker
    shared_kernel.return_value = True

    with pytest.raises(SessionSetupError, match="virtual machine"):
        await DockerSession.create(
            MagicMock(spec=Transport),
            registry,
            image="alpine:3.20",
            mount_config=SSHFSConfig("caller"),
            **kwargs,
        )

    assert "mount" not in registry.events
    client.containers.run.assert_not_called()


async def test_create_binds_late_directory(
    mounted_docker,
) -> None:
    """A later mount must reach the container, which must not replace its mount point."""
    client, registry = mounted_docker

    session = await _create_mounted(registry, late_mount_root="/mnt/late")

    binds = client.containers.run.call_args.kwargs["mounts"]
    assert binds == LateMountRoot("/mnt/late").binds("/tmp/diavlos-session-new-handle/mounts/late")
    assert session.late_mount_root == "/mnt/late"
    assert registry.get_session("new-handle")["data"]["late_mount_root"] == "/mnt/late"


@pytest.mark.parametrize("root", ["relative", "/", "/mnt/late/", "/mnt/../late", "/work/late"])
async def test_create_rejects_bad_late_root(mounted_docker, root: str) -> None:
    client, registry = mounted_docker

    with pytest.raises(MountConfigurationError, match="late_mount_root"):
        await _create_mounted(registry, late_mount_root=root)

    client.containers.run.assert_not_called()


async def test_late_root_needs_configuration(mounted_docker) -> None:
    """Create with a late mount root needs a configuration."""
    client, registry = mounted_docker

    with pytest.raises(MountConfigurationError, match="late mounts require a typed SSHFSConfig"):
        await DockerSession.create(
            MagicMock(spec=Transport), registry, image="alpine:3.20", late_mount_root="/mnt"
        )

    client.containers.run.assert_not_called()


def _active_docker(
    *, host: str | None = "user@host", late_mount_root: str | None = "/mnt/late", **kwargs: Any
) -> DockerSession:
    registry = SessionRegistry()
    registry.set_session(
        "h",
        {
            "handle_id": "h",
            "host": host,
            "container_id": "c",
            "image": "alpine",
            "stop_timeout": 1,
            "session_root": {"path": "/tmp/diavlos-session-h", "state": "planned"},
        },
        SessionType.DOCKER,
    )
    return DockerSession(
        MagicMock(spec=Transport),
        handle_id="h",
        host=host,
        container_id="c",
        image="alpine",
        docker_client=MagicMock(),
        registry=registry,
        late_mount_root=late_mount_root,
        **kwargs,
    )


def _late_mount_manager() -> MagicMock:
    manager = MagicMock(spec=MountManager)
    manager.late_directory = "/tmp/diavlos-session-h/mounts/late"
    manager.late_host_path.side_effect = lambda spec: MountManager.late_host_path(manager, spec)
    manager.add.side_effect = lambda specs, _config=None, *, resolve: resolve(specs)
    return manager


async def test_add_mounts() -> None:
    """`add_mounts` makes each mount under the late directory."""
    manager = _late_mount_manager()
    session = _active_docker(mount_manager=manager)

    mounts = await session.add_mounts([MountSpec("/src", "/mnt/late/src")])

    assert [mount.host_path for mount in mounts] == ["/tmp/diavlos-session-h/mounts/late/src"]


@pytest.mark.parametrize("target", ["/work", "/mnt/late", "/mnt/late/a/b"])
async def test_add_mounts_rejects_outside_target(target: str) -> None:
    """`add_mounts` rejects a target not directly under the root."""
    manager = _late_mount_manager()
    session = _active_docker(mount_manager=manager)

    with pytest.raises(MountConfigurationError, match="directly under"):
        await session.add_mounts([MountSpec("/src", target)])


async def test_add_mounts_needs_late_root() -> None:
    """`add_mounts` needs a session created with a late mount root."""
    session = _active_docker(late_mount_root=None, mount_manager=_late_mount_manager())

    with pytest.raises(MountConfigurationError, match="late_mount_root"):
        await session.add_mounts([MountSpec("/src", "/mnt/late/src")])


async def test_remove_mount_rejects_bound_mount() -> None:
    """`remove_mount` rejects a mount bound when the container started."""
    manager = _late_mount_manager()
    session = _active_docker(mount_manager=manager)

    with pytest.raises(MountConfigurationError, match="released only with the session"):
        await session.remove_mount("/work")

    manager.remove.assert_not_called()


async def test_add_forwards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running container cannot publish a port, but its host reaches it directly."""
    opened: list[str] = []

    class RecordingRunner:
        async def run(self, command: str) -> str:
            opened.append(command)
            return ""

    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", RecordingRunner)
    session = _active_docker()
    session.docker_client.containers.get.return_value = MagicMock(
        attrs={"NetworkSettings": {"Networks": {"default": {"IPAddress": "172.17.0.2"}}}}
    )

    added = await session.add_forwards([ForwardSpec(remote_port=80, local_port=9001)])

    assert added[0].target == ("172.17.0.2", 80)
    assert opened[1].endswith("-O forward -L 127.0.0.1:9001:172.17.0.2:80 -- user@host")


async def test_add_forwards_needs_address() -> None:
    """`add_forwards` rejects a container without an address."""
    session = _active_docker()
    session.docker_client.containers.get.return_value = MagicMock(
        attrs={"NetworkSettings": {"Networks": {}}}
    )

    with pytest.raises(ForwardSetupError, match="no network address"):
        await session.add_forwards([ForwardSpec(remote_port=80)])


async def test_local_add_forwards_is_refused() -> None:
    session = _active_docker(host=None)

    with pytest.raises(ForwardSetupError, match="declared when it is created"):
        await session.add_forwards([ForwardSpec(remote_port=80)])


async def test_remove_forward_rejects_published() -> None:
    """`remove_forward` rejects a port the container publishes locally."""
    forward = ResolvedForward(ForwardSpec(remote_port=80), 9001, state=ResourceState.OWNED)
    manager = MagicMock(items=[forward])
    session = _active_docker(host=None, forward_manager=manager)

    with pytest.raises(ForwardConfigurationError, match="published by the container"):
        await session.remove_forward(9001)

    manager.remove.assert_not_called()


async def test_add_forwards_rejects_other_host() -> None:
    session = _active_docker()

    with pytest.raises(ForwardConfigurationError, match="target_host"):
        await session.add_forwards([ForwardSpec(remote_port=5432, target_host="db")])

    assert "forwards" not in session.registry.get_session("h")["data"]


async def test_rejected_mount_keeps_record() -> None:
    """A session that takes no late mounts records no configuration for one it refused."""
    session = _active_docker(late_mount_root=None)

    with pytest.raises(MountConfigurationError, match="late_mount_root"):
        await session.add_mounts([MountSpec("/src", "/mnt/late/src")], SSHFSConfig("caller"))

    data = session.registry.get_session("h")["data"]
    assert "mount_config" not in data
    assert "mounts" not in data


def _tunnelled(connect_host: str, connect_port: int) -> ResolvedForward:
    return ResolvedForward(
        ForwardSpec(remote_port=80),
        9001,
        f"/run/diavlos-ssh-{os.getuid()}/fwd-h-9001",
        ResourceState.OWNED,
        connect_host=connect_host,
        connect_port=connect_port,
    )


@pytest.mark.parametrize(
    ("recorded", "attrs", "moved"),
    [
        pytest.param(
            ("172.17.0.2", 80),
            _container_attrs(address="172.17.0.3"),
            ("172.17.0.3", 80),
            id="late-forward-to-a-new-address",
        ),
        pytest.param(
            ("127.0.0.1", 49153),
            _container_attrs(published={80: 49160}),
            ("127.0.0.1", 49160),
            id="published-forward-to-a-new-port",
        ),
    ],
)
async def test_reconcile_moves_changed_tunnel(
    monkeypatch: pytest.MonkeyPatch,
    recorded: tuple[str, int],
    attrs: dict[str, Any],
    moved: tuple[str, int],
) -> None:
    """A restarted container can come back elsewhere, while its old tunnel looks healthy."""
    runner = MasterRunner(live=[f"/run/diavlos-ssh-{os.getuid()}/fwd-h-9001"])
    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", lambda: runner)
    session = _active_docker()
    session.registry.update_session_data("h", {"forwards": [_tunnelled(*recorded).to_dict()]})
    session.docker_client.containers.get.return_value = MagicMock(attrs=attrs)

    await session.reconcile_forwards()

    exits = [i for i, c in enumerate(runner.commands) if "-O exit" in c]
    opens = [i for i, c in enumerate(runner.commands) if " -L " in c]
    assert len(exits) == 1
    assert len(opens) == 1
    assert exits[0] < opens[0]
    assert runner.commands[opens[0]].endswith(
        f"-L 127.0.0.1:9001:{moved[0]}:{moved[1]} -- user@host"
    )
    assert session.forwards[0].target == moved
    recorded_forward = session.registry.get_session("h")["data"]["forwards"][0]
    assert (recorded_forward["connect_host"], recorded_forward["connect_port"]) == moved
    assert recorded_forward["state"] == "owned"


async def test_reconcile_keeps_unmoved_tunnel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconcile leaves a tunnel whose target did not move."""
    runner = MasterRunner(live=[f"/run/diavlos-ssh-{os.getuid()}/fwd-h-9001"])
    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", lambda: runner)
    session = _active_docker()
    session.registry.update_session_data(
        "h", {"forwards": [_tunnelled("172.17.0.2", 80).to_dict()]}
    )
    session.docker_client.containers.get.return_value = MagicMock(attrs=_container_attrs())

    await session.reconcile_forwards()

    assert not any("-O exit" in command or " -L " in command for command in runner.commands)


async def test_reconcile_restores_a_late_mount() -> None:
    """A late mount is made under the rslave-bound directory, so a remount reaches inside."""
    manager = _late_mount_manager()
    manager.health_all.side_effect = lambda mounts: [MountHealth.ABSENT for _ in mounts]
    session = _active_docker(mount_manager=manager)
    late = ResolvedMount(
        MountSpec("/src", "/mnt/late/src"),
        "/tmp/diavlos-session-h/mounts/late/src",
        state=ResourceState.OWNED,
    )
    manager.items = [late]

    await session.reconcile_mounts()

    assert manager.health_all.call_args.args[0] == []
    manager.reconcile.assert_called_once_with()


async def test_reconcile_refuses_bound_mount() -> None:
    """Reconcile still refuses to restore a mount bound at start."""
    manager = _late_mount_manager()
    manager.health_all.side_effect = lambda mounts: [MountHealth.STALE for _ in mounts]
    session = _active_docker(mount_manager=manager)
    tag = ResolvedMount.new_tag()
    bound = ResolvedMount(
        MountSpec("/src", "/work"),
        f"/tmp/diavlos-session-h/mounts/{tag}",
        state=ResourceState.OWNED,
        tag=tag,
    )
    manager.items = [bound]

    with pytest.raises(MountRecoveryError, match="cannot be restored"):
        await session.reconcile_mounts()

    manager.reconcile.assert_not_called()


async def test_rebuild_reports_dead_tunnel_of_uninspected_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel that is gone isn't recorded open because its container can't be asked."""
    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", MasterRunner)
    session = _active_docker()
    session.registry.update_session_data(
        "h", {"forwards": [_tunnelled("127.0.0.1", 49153).to_dict()]}
    )
    session.docker_client.containers.get.side_effect = OSError("daemon gone")

    with pytest.raises(ForwardSetupError, match="local port 9001") as raised:
        await session.reconcile_forwards()

    assert "Could not inspect container" in str(raised.value.__cause__)
    assert session.forwards[0].state is ResourceState.ACQUIRING


async def test_reconcile_stopped_container(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A stopped container still exists, but publishes no port and has no address."""
    runner = MasterRunner(live=[f"/run/diavlos-ssh-{os.getuid()}/fwd-h-9001"])
    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", lambda: runner)
    session = _active_docker()
    session.registry.update_session_data(
        "h", {"forwards": [_tunnelled("127.0.0.1", 49153).to_dict()]}
    )
    session.docker_client.containers.get.return_value = MagicMock(
        attrs={"NetworkSettings": {"Networks": {}, "Ports": {}}}
    )

    await session.reconcile_forwards()

    assert session.forwards[0].target == ("127.0.0.1", 49153)
    assert not any("-O exit" in command or " -L " in command for command in runner.commands)
    assert caplog.record_tuples == [
        (
            _LOGGER,
            logging.WARNING,
            (
                "Session 'h': container 'c' reports no target for local port 9001; keeping the "
                "recorded one: The container publishes no host port for its port 80"
            ),
        )
    ]


async def test_reconcile_needs_configuration() -> None:
    """A corrupt record is not a mount the container lost."""
    session = _active_docker()
    tag = ResolvedMount.new_tag()
    bound = ResolvedMount(
        MountSpec("/src", "/work"),
        f"/tmp/diavlos-session-h/mounts/{tag}",
        state=ResourceState.OWNED,
        tag=tag,
    )
    session.registry.update_session_data("h", {"mounts": [bound.to_dict()]})

    with pytest.raises(MountConfigurationError, match="SSHFSConfig"):
        await session.reconcile_mounts()


def _named_container(name: str, labels: dict[str, str] | None = None) -> MagicMock:
    """Return a container as the daemon reports it, named and labelled."""
    container = MagicMock(attrs={"Config": {"Labels": labels}})
    container.name = name
    return container


async def test_rollback_keeps_existing_container(
    mounted_docker,
) -> None:
    """A name conflict must not let rollback stop and remove the container holding it."""
    client, registry = mounted_docker
    client.containers.run.side_effect = docker.errors.APIError("409 Conflict")
    foreign = _named_container("diavlos-new-handle")
    client.containers.get.return_value = foreign

    with pytest.raises(SessionSetupError) as raised:
        await _create_mounted(registry)

    assert raised.value.cleanup_error is None
    foreign.stop.assert_not_called()
    foreign.remove.assert_not_called()
    assert registry.list_sessions(include_incomplete=True) == []


async def test_create_labels_container(mounted_docker) -> None:
    """The label is what proves a container found by name belongs to a session."""
    client, registry = mounted_docker

    await _create_mounted(registry)

    labels = client.containers.run.call_args.kwargs["labels"]
    assert labels == {"diavlos.handle": "new-handle"}


@pytest.mark.parametrize(
    ("actual_name", "labels"),
    [
        ("diavlos-h", {}),
        ("diavlos-h", {"diavlos.handle": "other"}),
        ("unrelated", {"diavlos.handle": "h"}),
    ],
    ids=["unlabelled", "another-handle", "id-prefix-match"],
)
async def test_cleanup_spares_unproven_container(
    mounted_docker, caplog, actual_name: str, labels: dict[str, str]
) -> None:
    """Only a container with the recorded name and the handle's label is removed by name."""
    client, registry = mounted_docker
    record = _creating_record(registry, "diavlos-h")
    foreign = _named_container(actual_name, labels)
    client.containers.get.return_value = foreign

    await DockerSession.cleanup_record("h", record, MagicMock(), registry)

    foreign.stop.assert_not_called()
    foreign.remove.assert_not_called()
    assert registry.get_session("h") is None
    assert caplog.record_tuples == [
        (
            "diavlos.runtime.docker",
            logging.WARNING,
            (
                "Leaving container 'diavlos-h' in place: its ID, name, or label does not match "
                "session 'h'"
            ),
        )
    ]


@pytest.mark.parametrize(
    ("actual_id", "labels", "removed"),
    [
        ("recorded", {"diavlos.handle": "h"}, True),
        ("recorded", {}, False),
        ("recorded", {"diavlos.handle": "other"}, False),
        ("recorded-prefix", {"diavlos.handle": "h"}, False),
    ],
    ids=["own", "unlabelled", "another-handle", "id-prefix-match"],
)
async def test_release_by_id_needs_proof(
    actual_id: str, labels: dict[str, str], *, removed: bool
) -> None:
    """A changed record must not name a container that the session didn't create."""
    container = _named_container("renamed", labels)
    container.id = actual_id
    client = MagicMock()
    client.containers.get.return_value = container
    registry = SessionRegistry()
    data = _creating_record(registry, "diavlos-h")["data"] | {"container_id": "recorded"}

    await DockerRuntime.release(MagicMock(), registry, "h", data, client)

    assert container.remove.called is removed


@pytest.mark.usefixtures("permissive_umask")
async def test_staging_is_private(local_session_root) -> None:
    """Staged copies must not be reachable by other users of the Docker host."""
    root = Path(f"{local_session_root}test-handle")
    staging_root = root / "docker"
    session = _session(transport=LocalTransport())

    async with session._host_staging() as host_temp:
        modes = [stat.S_IMODE(os.lstat(path).st_mode) for path in (root, staging_root, host_temp)]

    assert modes == [0o700, 0o700, 0o700]
    assert list(staging_root.iterdir()) == []


async def test_staging_refuses_symlinked_root(local_session_root) -> None:
    """A root another user planted would let them redirect what a transfer stages."""
    target = local_session_root.parent / "target"
    target.mkdir(mode=0o700)
    Path(f"{local_session_root}test-handle").symlink_to(target)
    session = _session(transport=LocalTransport())

    with pytest.raises(TransportError, match="not a private directory"):
        async with session._host_staging():
            pass

    assert list(target.iterdir()) == []


async def test_staging_after_release(
    local_session_root,
) -> None:
    """Nothing would remove the root again, since the record that named it is gone."""
    session = _session(transport=LocalTransport(), registry=_registry_without_record())

    with pytest.raises(SessionStateError, match="not active"):
        async with session._host_staging():
            pass

    assert not Path(f"{local_session_root}test-handle").exists()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_staging_removes_recreated_root(local_session_root, *, cancelled: bool) -> None:
    """A copy creates missing parents, and no record names them if the removal is cut short."""
    registry = _active_registry()
    transport = LocalTransport()
    session = _session(transport=transport, registry=registry)
    root = Path(f"{local_session_root}test-handle")

    async def copy() -> None:
        async with session._host_staging() as staging:
            shutil.rmtree(root)
            registry.get_session.return_value = None
            Path(staging).mkdir(parents=True)
            if cancelled:
                transport.run = cancelling

    async def cancelling(command: str) -> str:
        transport.run = run
        copying.cancel()
        await asyncio.sleep(0.01)
        return await run(command)

    run = transport.run
    copying = asyncio.create_task(copy())
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await copying
    else:
        await copying

    assert not root.exists()


async def test_staging_failure_removes_directory() -> None:
    """A creation that ran remotely but reported a failure must not leak its directory."""
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = [TransportError("timed out"), ""]
    session = _session(transport=transport)

    with _fixed_staging() as staging, pytest.raises(TransportError):
        async with session._host_staging():
            pass

    transport.run.assert_called_with(_removal_command(staging))


async def test_staging_failure_log(caplog: pytest.LogCaptureFixture) -> None:
    """A failed removal does not fail the copy, so only the log can report what is left."""
    transport = MagicMock(spec=Transport)
    session = _session(transport=transport, registry=(registry := _active_registry()))
    limits: list[float | None] = []

    def fail(_command: str) -> str:
        limits.append(release_time_limit(60))
        msg = "ssh hunter2"
        raise TransportError(msg)

    with _fixed_staging() as staging:
        async with session._host_staging():
            registry.get_session.return_value = None
            transport.run.side_effect = fail

    # A host that stopped answering does not hold the copy either.
    assert limits == [60, 60]

    assert caplog.record_tuples == [
        (
            _LOGGER,
            logging.WARNING,
            (
                f"Session 'test-handle': could not remove the staging directory {staging} on the "
                "Docker host: TransportError"
            ),
        ),
        (
            _LOGGER,
            logging.WARNING,
            "Session 'test-handle': could not remove its root after termination: TransportError",
        ),
    ]
    assert "hunter2" not in caplog.text


@pytest.mark.parametrize(
    ("call", "error"),
    [
        pytest.param(
            lambda client: DockerRuntime.probe(client, "c"), SessionSetupError, id="probe"
        ),
        pytest.param(
            lambda client: ContainerNetwork(client, "c", None, MagicMock()).retarget(),
            ForwardSetupError,
            id="retarget",
        ),
        pytest.param(
            lambda client: _session(docker_client=client).run_cmd("ls"),
            SessionExecutionError,
            id="run_cmd",
        ),
        pytest.param(
            lambda client: _session(docker_client=client).exec_cmd("ls"),
            SessionExecutionError,
            id="exec_cmd",
        ),
        pytest.param(
            lambda client: _session(docker_client=client).capture_output(),
            SessionExecutionError,
            id="capture_output",
        ),
    ],
)
async def test_lost_daemon(
    call: Callable[[docker.DockerClient], object], error: type[DiavlosError]
) -> None:
    """The SDK raises a `requests` exception, not a Docker one, when it cannot connect."""
    # Naming the version keeps the client from connecting when it is built.
    client = docker.DockerClient(base_url="tcp://127.0.0.1:1", version="1.43")
    try:
        with pytest.raises(error):
            await call(client)
    finally:
        client.close()


async def test_context_when_daemon_is_lost() -> None:
    """A guessed home would copy the files of a manifest to the wrong directory."""
    client = docker.DockerClient(base_url="tcp://127.0.0.1:1", version="1.43")
    try:
        with pytest.raises(SessionExecutionError):
            await _session(docker_client=client).get_context()
    finally:
        client.close()


def test_unreachable_host() -> None:
    """The SDK lets paramiko's exception through when the SSH connection fails."""
    with pytest.raises(SessionSetupError, match="Could not reach the Docker daemon"):
        docker_client("user@127.0.0.1:1")


def test_missing_paramiko_names_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote daemon the SDK cannot reach for want of paramiko says how to install it."""

    def unreachable(**_kwargs: Any) -> None:
        msg = "Install paramiko package to enable ssh:// support"
        raise docker.errors.DockerException(msg)

    monkeypatch.setattr("diavlos.runtime.docker.docker.DockerClient", unreachable)
    monkeypatch.setattr("diavlos.runtime.docker.find_spec", lambda _name: None)

    with pytest.raises(SessionSetupError, match=r"diavlos\[docker-ssh\]"):
        docker_client("user@host")


def test_paramiko_keeps_plain_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another failure to reach a remote daemon does not blame a missing extra."""

    def unreachable(**_kwargs: Any) -> None:
        msg = "connection refused"
        raise docker.errors.DockerException(msg)

    monkeypatch.setattr("diavlos.runtime.docker.docker.DockerClient", unreachable)

    with pytest.raises(SessionSetupError) as excinfo:
        docker_client("user@host")

    assert "docker-ssh" not in str(excinfo.value)


async def _create_plain(
    monkeypatch: pytest.MonkeyPatch, registry: SessionRegistry, **kwargs: Any
) -> tuple[DockerSession, MagicMock]:
    """Create a local Docker session over a mocked client, and return both."""
    client = MagicMock()
    container = MagicMock(id="container-id")

    def run(*_args: Any, labels: dict[str, str], **_kwargs: Any) -> MagicMock:
        container.attrs = {"Config": {"Labels": labels}}
        return container

    client.containers.run.side_effect = run
    client.containers.get.return_value = container
    monkeypatch.setattr("diavlos.runtime.docker.docker.from_env", lambda: client)
    session = await DockerSession.create(
        MagicMock(spec=Transport), registry, image="alpine:3.20", **kwargs
    )
    return session, container


@pytest.mark.parametrize(("kwargs", "expected"), [({}, 1), ({"stop_timeout": 4}, 4)])
async def test_terminate_uses_recorded_timeout(
    monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any], expected: int
) -> None:
    """The stop timeout chosen at creation is recorded and used to release the container."""
    registry = SessionRegistry()
    session, container = await _create_plain(monkeypatch, registry, **kwargs)

    assert registry.get_session(session.handle_id)["data"]["stop_timeout"] == expected
    await session.terminate()

    container.stop.assert_called_once_with(timeout=expected)


async def test_later_release_uses_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cleanup from the record alone, as `cleanup_session()` does, uses the same timeout."""
    registry = SessionRegistry()
    session, container = await _create_plain(monkeypatch, registry, stop_timeout=7)
    record = registry.get_session(session.handle_id)

    await DockerRuntime.release(MagicMock(), registry, session.handle_id, record["data"])

    container.stop.assert_called_once_with(timeout=7)


@pytest.mark.parametrize("stop_timeout", [-1, 1.5, True, "3"])
async def test_create_rejects_bad_timeout(
    monkeypatch: pytest.MonkeyPatch, stop_timeout: object
) -> None:
    """A stop timeout is a whole number of seconds, zero or more."""
    registry = SessionRegistry()

    with pytest.raises(ValueError, match="stop_timeout"):
        await _create_plain(monkeypatch, registry, stop_timeout=stop_timeout)

    assert registry.list_sessions(include_incomplete=True) == []


async def test_release_rejects_negative_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tampered timeout is refused before the daemon is asked to stop anything."""
    registry = SessionRegistry()
    session, container = await _create_plain(monkeypatch, registry)
    data = registry.get_session(session.handle_id)["data"] | {"stop_timeout": -1}

    with pytest.raises(SessionSetupError, match="stop_timeout"):
        await DockerRuntime.release(MagicMock(), registry, session.handle_id, data)

    container.stop.assert_not_called()


@pytest.mark.parametrize("paused", ["sh", "rm"])
async def test_copy_during_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, paused: str
) -> None:
    """At any point in one, the other can run: one of them must notice the other.

    A program that one of them starts runs the other first: `sh` in the copy, `rm` in the removal.
    """
    programs = {
        "docker": 'shift\nsleep 0.5\nmkdir -p "$2/data"',
        paused: '/bin/rm -f "$0"\n/bin/sh -c "$OTHER" &\nsleep 0.3\nexec "/bin/${0##*/}" "$@"',
    }
    for name, body in programs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o700)
    monkeypatch.setattr(DockerRuntime, "executable", str(tmp_path / "docker"))
    transport = MagicMock(spec=Transport)
    session = _session(transport=transport, host="far")
    staging = tmp_path / "docker-staging" / "transfer"
    staging.mkdir(parents=True)
    await session._run_docker_cp(PurePosixPath(staging), "c:/data", f"{staging}/")
    copy = transport.run.call_args.args[0]
    removal = session._removal_command(PurePosixPath(staging))
    command, other = (copy, removal) if paused == "sh" else (removal, copy)

    environment = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "OTHER": other}
    await asyncio.to_thread(
        subprocess.run, ["/bin/sh", "-c", command], env=environment, check=False, timeout=20
    )
    await asyncio.sleep(1)

    assert not (tmp_path / paused).exists()
    assert list(staging.parent.iterdir()) == []


_ENDLESS_COPY = """
import itertools, pathlib, sys, time
for number in itertools.count():
    file = pathlib.Path(sys.argv[1], str(number))
    file.parent.mkdir(parents=True, exist_ok=True)
    file.touch()
    time.sleep(0.001)
"""


async def test_cancelled_copy_leaves_no_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_session_root: Path
) -> None:
    """The command runs on at the host without its ssh, and `docker cp` makes what is missing."""
    programs = {
        "ssh": f'for command; do :; done\n{SETSID} sh -c "$command" & wait $!',
        # One process, as the real one is: a child could outlive it and make the directory again.
        "docker": f'exec {sys.executable} -c {shlex.quote(_ENDLESS_COPY)} "$3"',
    }
    for name, body in programs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o700)
    monkeypatch.setattr(SSHTransport, "executable", str(tmp_path / "ssh"))
    monkeypatch.setattr(DockerRuntime, "executable", str(tmp_path / "docker"))
    transport = SSHTransport("far", multiplex=False)
    session = _session(transport=transport, host="far")
    staging = Path(f"{local_session_root}test-handle") / "docker"
    copying = asyncio.create_task(session.sync_remote_to_local("/data", tmp_path / "copy"))
    await wait_until(
        lambda: any(staging.glob("*/data/1*")), description="the copy to begin", timeout=10
    )

    copying.cancel()
    with pytest.raises(asyncio.CancelledError):
        await copying

    await asyncio.sleep(0.2)
    assert list(staging.iterdir()) == []


async def test_interrupt_is_not_supported() -> None:
    """Commands in a container don't wait for each other, so there is no shell to free."""
    with pytest.raises(SessionExecutionError, match="share no shell"):
        await _docker_session(MagicMock()).interrupt()


_DOCKER_FEATURES = frozenset({Feature.ATTACH, Feature.CAPTURE, Feature.JOBS, Feature.ISOLATION})


def _unusable(reason: str) -> ToolStatus:
    return ToolStatus("docker", version=None, features=_DOCKER_FEATURES, reason=reason)


@patch("diavlos.runtime.docker.open_client")
async def test_docker_daemon_absent(mock_open: AsyncMock) -> None:
    mock_open.side_effect = SessionSetupError("Could not reach the Docker daemon for host None")

    status = await DockerRuntime.check_service(None)

    assert status == _unusable("Could not reach the Docker daemon for host None")


@patch("diavlos.runtime.docker.open_client")
async def test_docker_version(mock_open: AsyncMock) -> None:
    client = mock_open.return_value
    client.version = MagicMock(return_value={"Version": "29.1"})
    client.close = MagicMock()

    status = await DockerRuntime.check_service("user@host")

    assert status == ToolStatus("docker", version="29.1", features=_DOCKER_FEATURES, reason=None)
    mock_open.assert_awaited_once_with("user@host")
    client.close.assert_called_once_with()


@patch("diavlos.runtime.docker.open_client")
async def test_docker_version_fails(mock_open: AsyncMock) -> None:
    """The text of an SDK error can hold private values, so the reason is a fixed one."""
    client = mock_open.return_value
    client.version = MagicMock(side_effect=docker.errors.APIError("secret"))
    client.close = MagicMock()

    status = await DockerRuntime.check_service(None)

    assert status == _unusable("the Docker daemon did not answer")
    client.close.assert_called_once_with()


@pytest.mark.parametrize("hangs", ["open", "version"])
@patch("docker.from_env")
async def test_docker_daemon_never_answers(
    mock_from_env: MagicMock, hangs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check gives up, and the client is closed when the call ends at last."""
    monkeypatch.setattr("diavlos.runtime.docker.CHECK_SECONDS", 0.05)
    release = threading.Event()
    closed = threading.Event()
    client = MagicMock()
    client.close.side_effect = closed.set

    def wait(result: object) -> object:
        assert release.wait(10)
        return result

    if hangs == "open":
        mock_from_env.side_effect = lambda: wait(client)
        client.version.return_value = {"Version": "29.1"}
    else:
        mock_from_env.return_value = client
        client.version.side_effect = lambda: wait({"Version": "29.1"})

    status = await DockerRuntime.check_service(None)

    assert status == _unusable("the Docker daemon did not answer")
    assert not closed.is_set()
    release.set()
    assert await asyncio.to_thread(closed.wait, 10)


async def test_exec_cmd_waits_after_the_end_of_the_output() -> None:
    """A command that redirects its own output runs on after Docker has closed the streams."""
    client = exec_client(None)
    client.api.exec_inspect.side_effect = [
        {"Running": True, "ExitCode": None},
        {"Running": True, "ExitCode": None},
        {"Running": False, "ExitCode": 3},
    ]

    result = await _exec_session(client).exec_cmd("exec > log 2>&1; make")

    assert result.exit_code == 3


async def test_run_cmd_error_has_the_exit_code() -> None:
    client = MagicMock()
    client.containers.get.return_value.exec_run.return_value = (7, b"bad")

    with pytest.raises(SessionExecutionError) as caught:
        await _exec_session(client).run_cmd("false")

    assert caught.value.exit_code == 7


def test_requests_over_ssh_share_their_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session for each URL would soon reach the limit of sshd."""
    monkeypatch.setattr(SSHHTTPAdapter, "_create_paramiko_client", MagicMock())
    monkeypatch.setattr(SSHHTTPAdapter, "_connect", MagicMock())
    monkeypatch.setattr(docker.APIClient, "_retrieve_server_version", lambda _self: "1.43")
    client = docker_client("user@host")
    adapter = client.api.get_adapter(client.api.base_url)
    adapter.ssh_client = MagicMock()

    first, second = (
        adapter.get_connection_with_tls_context(
            requests.Request("GET", f"{client.api.base_url}/v1.43/exec/{name}/json").prepare(),
            verify=True,
        )
        for name in ("a", "b")
    )

    assert first is second
