# SPDX-License-Identifier: Apache-2.0
"""Tests for sessions that own reverse port forwards back to the caller's machine."""

import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from diavlos import DockerSession, ReverseForwardSpec, TmuxSession
from diavlos.exceptions import (
    ForwardConfigurationError,
    ForwardSetupError,
    SessionSetupError,
    TransportError,
)
from diavlos.forward import ResolvedReverseForward, ReverseForwardManager
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.runtime.docker import DockerRuntime
from diavlos.session_type import SessionType
from diavlos.transport import Transport
from tests.unit.fakes import tmux_data
from tests.unit.forward.fakes import MasterRunner

GATEWAY = "172.17.0.1"

pytestmark = pytest.mark.usefixtures("shared_kernel")


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> MasterRunner:
    recording = MasterRunner()
    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", lambda: recording)
    return recording


def _tmux_run(command: Any) -> str:
    rendered = str(command)
    # A rollback probes the tmux session the creation started before killing it.
    if "__DIAVLOS_TMUX_PRESENT__" in rendered:
        return "__DIAVLOS_TMUX_PRESENT__"
    return "1" if "has-session" in rendered else ""


def _tmux_transport() -> MagicMock:
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = _tmux_run
    return transport


async def _create_tmux(registry: SessionRegistry, **kwargs: Any) -> TmuxSession:
    return await TmuxSession.create(
        _tmux_transport(),
        registry,
        session_name="diavlos-new",
        workspace="/tmp/diavlos-new",
        **kwargs,
    )


def _docker_attrs(gateway: str = GATEWAY) -> dict[str, Any]:
    network = {"IPAddress": "172.17.0.2", "Gateway": gateway}
    return {"NetworkSettings": {"Networks": {"default": network}, "Ports": {}}}


def _listening(address: str) -> MagicMock:
    """A Docker-host transport whose `ss` reports one listener at `address`."""
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = lambda command: (
        f"LISTEN 0 128 {address}:40621 0.0.0.0:*\n" if "; then ss " in str(command) else ""
    )
    return transport


async def test_local_tmux_needs_no_tunnel() -> None:
    """A local tmux session reaches the caller's port without a tunnel."""
    registry = SessionRegistry()

    session = await _create_tmux(registry, reverse_forwards=[ReverseForwardSpec(local_port=1883)])

    assert [(f.remote_host, f.remote_port) for f in session.reverse_forwards] == [
        ("127.0.0.1", 1883)
    ]
    assert session.reverse_forwards[0].tunnelled is False


async def test_remote_tmux_records_port(runner: MasterRunner) -> None:
    """A remote tmux session records the port its host chose."""
    registry = SessionRegistry()

    session = await _create_tmux(
        registry, host="user@host", reverse_forwards=[ReverseForwardSpec(local_port=1883)]
    )

    forward = session.reverse_forwards[0]
    assert (forward.remote_host, forward.remote_port, forward.state) == (
        "127.0.0.1",
        40621,
        ResourceState.OWNED,
    )
    assert runner.matching("-O forward -R 127.0.0.1:0:127.0.0.1:1883 -- user@host")


async def test_terminate_closes_forward(runner: MasterRunner) -> None:
    registry = SessionRegistry()
    session = await _create_tmux(
        registry, host="user@host", reverse_forwards=[ReverseForwardSpec(local_port=1883)]
    )
    session.transport.run.side_effect = lambda command: (
        "__DIAVLOS_TMUX_ABSENT__" if "__DIAVLOS_TMUX_PRESENT__" in str(command) else ""
    )

    await session.terminate()

    assert runner.alive == set()
    assert registry.get_session(session.handle_id) is None


async def test_create_failure_rolls_back(
    monkeypatch: pytest.MonkeyPatch, runner: MasterRunner
) -> None:
    """Create rolls back when a reverse forward cannot open."""

    async def refuse(command: Any) -> str:
        if "-O forward" in str(command):
            msg = "remote port forwarding failed"
            raise TransportError(msg)
        return await MasterRunner.run(runner, command)

    monkeypatch.setattr(runner, "run", refuse)
    registry = SessionRegistry()

    with pytest.raises(SessionSetupError) as caught:
        await _create_tmux(
            registry, host="user@host", reverse_forwards=[ReverseForwardSpec(local_port=1883)]
        )

    assert isinstance(caught.value.__cause__, ForwardSetupError)
    assert runner.alive == set()
    assert registry.list_sessions(include_incomplete=True) == []


async def test_add_and_remove(runner: MasterRunner) -> None:
    """Add and remove reverse forwards while the session runs."""
    session = await _create_tmux(SessionRegistry(), host="user@host")

    added = await session.add_reverse_forwards(
        [ReverseForwardSpec(local_port=1883, remote_port=2883)]
    )

    assert added[0].remote_port == 2883
    assert len(runner.alive) == 1
    await session.remove_reverse_forward(1883)
    assert session.reverse_forwards == []
    assert runner.alive == set()


async def test_remove_rejects_unknown_port(
    runner: MasterRunner,
) -> None:
    """`remove_reverse_forward` rejects a port no reverse forward reaches."""
    session = await _create_tmux(SessionRegistry(), host="user@host")

    with pytest.raises(ForwardConfigurationError, match="No reverse forward"):
        await session.remove_reverse_forward(1883)


async def test_rebuild_restarts_tunnel(runner: MasterRunner) -> None:
    """Rebuilding restarts a dead tunnel on the recorded port."""
    registry = SessionRegistry()
    session = await _create_tmux(
        registry, host="user@host", reverse_forwards=[ReverseForwardSpec(local_port=1883)]
    )
    runner.alive.clear()
    runner.commands.clear()

    rebuilt = await TmuxSession.from_registry_data(
        registry.get_session(session.handle_id)["data"], session.transport, registry
    )

    assert rebuilt.reverse_forwards[0].remote_port == 40621
    assert runner.matching("-R 127.0.0.1:40621:127.0.0.1:1883")


def _remote_docker(monkeypatch: pytest.MonkeyPatch, attrs: dict[str, Any]) -> MagicMock:
    client = MagicMock()
    container = MagicMock(id="container-id", attrs=dict(attrs))

    def run(*_args: Any, labels: dict[str, str], **_kwargs: Any) -> MagicMock:
        container.attrs["Config"] = {"Labels": labels}
        return container

    client.containers.run.side_effect = run
    client.containers.get.return_value = container
    monkeypatch.setattr("diavlos.runtime.docker.docker.DockerClient", lambda **_kwargs: client)
    return client


async def test_docker_listens_on_gateway(
    monkeypatch: pytest.MonkeyPatch, runner: MasterRunner
) -> None:
    """A remote Docker session listens on the container gateway."""
    _remote_docker(monkeypatch, _docker_attrs())

    session = await DockerSession.create(
        _listening(GATEWAY),
        SessionRegistry(),
        image="alpine:3.20",
        host="user@host",
        reverse_forwards=[ReverseForwardSpec(local_port=1883)],
    )

    forward = session.reverse_forwards[0]
    assert (forward.remote_host, forward.remote_port) == (GATEWAY, 40621)
    assert runner.matching(f"-R {GATEWAY}:0:127.0.0.1:1883")


async def test_docker_loopback_fails(monkeypatch: pytest.MonkeyPatch, runner: MasterRunner) -> None:
    """Without GatewayPorts, sshd binds loopback silently, out of the container's reach."""
    client = _remote_docker(monkeypatch, _docker_attrs())
    registry = SessionRegistry()

    with pytest.raises(SessionSetupError) as caught:
        await DockerSession.create(
            _listening("127.0.0.1"),
            registry,
            image="alpine:3.20",
            host="user@host",
            reverse_forwards=[ReverseForwardSpec(local_port=1883)],
        )

    assert "GatewayPorts" in str(caught.value.__cause__.__cause__)
    assert runner.alive == set()
    client.containers.get.return_value.remove.assert_called()
    assert registry.list_sessions(include_incomplete=True) == []


async def test_gateway_listener() -> None:
    """`require_gateway_listener` accepts a listener on the gateway."""
    forward = ResolvedReverseForward(
        ReverseForwardSpec(local_port=1883), 40621, "/run/c", remote_host=GATEWAY
    )

    await DockerRuntime.check_reverse_forward(_listening(GATEWAY), forward)


@pytest.mark.parametrize(
    "listeners",
    [
        ["0.0.0.0", "[::]"],  # noqa: S104 -- ss output under `GatewayPorts yes`
        ["*"],
        ["127.0.0.1", "[::1]"],
        [GATEWAY, "0.0.0.0"],  # noqa: S104 -- ss output
    ],
)
async def test_listener_off_gateway(
    listeners: list[str],
) -> None:
    """A wildcard bind would expose the caller's port to the Docker host's whole network."""
    forward = ResolvedReverseForward(
        ReverseForwardSpec(local_port=1883), 40621, "/run/c", remote_host=GATEWAY
    )
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "".join(
        f"LISTEN 0 128 {address}:40621 0.0.0.0:*\n" for address in listeners
    )

    with pytest.raises(ForwardSetupError, match="GatewayPorts clientspecified"):
        await DockerRuntime.check_reverse_forward(transport, forward)


async def test_missing_listener() -> None:
    """`require_gateway_listener` reports a port nothing listens on."""
    forward = ResolvedReverseForward(
        ReverseForwardSpec(local_port=1883), 40621, "/run/c", remote_host=GATEWAY
    )
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""

    with pytest.raises(ForwardSetupError, match="listens on no address"):
        await DockerRuntime.check_reverse_forward(transport, forward)


async def test_listener_check_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(DockerRuntime, "ss_executable", "/usr/sbin/ss")
    forward = ResolvedReverseForward(
        ReverseForwardSpec(local_port=1883), 40621, "/run/c", remote_host=GATEWAY
    )
    transport = MagicMock(spec=Transport)
    transport.run.return_value = f"LISTEN 0 128 {GATEWAY}:40621 0.0.0.0:*\n"

    await DockerRuntime.check_reverse_forward(transport, forward)

    transport.run.assert_called_once()
    assert "; then /usr/sbin/ss -ltnH 'sport = :40621'; else" in transport.run.call_args.args[0]


async def test_local_docker_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local Docker session rejects reverse forwards before creating anything."""
    client = MagicMock()
    monkeypatch.setattr("diavlos.runtime.docker.docker.from_env", lambda: client)

    with pytest.raises(ForwardConfigurationError, match="no SSH connection"):
        await DockerSession.create(
            MagicMock(spec=Transport),
            SessionRegistry(),
            image="alpine:3.20",
            reverse_forwards=[ReverseForwardSpec(local_port=1883)],
        )

    client.containers.run.assert_not_called()


def _active_docker(host: str | None, transport: MagicMock, attrs: dict[str, Any]) -> DockerSession:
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
    client = MagicMock()
    client.containers.get.return_value = MagicMock(attrs=attrs)
    return DockerSession(
        transport,
        handle_id="h",
        host=host,
        container_id="c",
        image="alpine",
        docker_client=client,
        registry=registry,
    )


async def test_add_to_running_container(
    runner: MasterRunner,
) -> None:
    """`add_reverse_forwards` to a running container listens on its gateway."""
    session = _active_docker("user@host", _listening(GATEWAY), _docker_attrs())

    added = await session.add_reverse_forwards([ReverseForwardSpec(local_port=1883)])

    assert (added[0].remote_host, added[0].remote_port) == (GATEWAY, 40621)


async def test_local_running_container(runner: MasterRunner) -> None:
    session = _active_docker(None, MagicMock(), _docker_attrs())

    with pytest.raises(ForwardConfigurationError, match="no SSH connection"):
        await session.add_reverse_forwards([ReverseForwardSpec(local_port=1883)])

    assert runner.commands == []


async def test_rebuild_moves_to_new_gateway(
    runner: MasterRunner,
) -> None:
    """Rebuilding a Docker session moves a tunnel to a new gateway."""
    session = _active_docker("user@host", _listening(GATEWAY), _docker_attrs())
    await session.add_reverse_forwards([ReverseForwardSpec(local_port=1883)])
    runner.commands.clear()
    session.docker_client.containers.get.return_value = MagicMock(attrs=_docker_attrs("172.18.0.1"))
    session.transport.run.side_effect = lambda command: (
        "LISTEN 0 128 172.18.0.1:40621 0.0.0.0:*\n" if "; then ss " in str(command) else ""
    )

    await session.reconcile_reverse_forwards()

    assert session.reverse_forwards[0].remote_host == "172.18.0.1"
    assert runner.matching("-R 172.18.0.1:40621:127.0.0.1:1883")


async def test_reconcile_in_virtual_machine(runner: MasterRunner, shared_kernel: AsyncMock) -> None:
    """The recorded name stays right, so the Docker host isn't asked again."""
    shared_kernel.return_value = True
    session = _active_docker("user@host", _listening("127.0.0.1"), _docker_attrs())
    await session.add_reverse_forwards([ReverseForwardSpec(local_port=1883)])
    shared_kernel.reset_mock()
    session.docker_client.reset_mock()

    await session.reconcile_reverse_forwards()

    assert session.reverse_forwards[0].remote_host == "host.docker.internal"
    shared_kernel.assert_not_called()
    session.docker_client.containers.get.assert_not_called()


async def test_interrupted_creation_cleanup(
    runner: MasterRunner,
) -> None:
    """A crash after a reverse forward started leaves only the record to find it by."""
    registry = SessionRegistry()
    forward = ResolvedReverseForward(
        ReverseForwardSpec(local_port=1883),
        40621,
        f"/run/diavlos-ssh-{os.getuid()}/rfwd-h-1883",
        ResourceState.OWNED,
    )
    registry.set_session(
        "h",
        tmux_data(host="user@host", reverse_forwards=[forward.to_dict()]),
        SessionType.TMUX,
        state=SessionRecordState.CREATING,
    )
    runner.alive.add(f"/run/diavlos-ssh-{os.getuid()}/rfwd-h-1883")

    await TmuxSession.cleanup_record("h", registry.get_session("h"), _tmux_transport(), registry)

    assert runner.matching(f"-S /run/diavlos-ssh-{os.getuid()}/rfwd-h-1883 -O exit -- user@host")
    assert registry.get_session("h") is None


async def test_bracketed_ipv6_gateway() -> None:
    """`require_gateway_listener` matches an IPv6 gateway ss prints in brackets."""
    forward = ResolvedReverseForward(
        ReverseForwardSpec(local_port=1883), 40621, "/run/c", remote_host="fd00::1"
    )

    await DockerRuntime.check_reverse_forward(_listening("[fd00::1]"), forward)


async def test_injected_manager_checks_gateway(
    runner: MasterRunner,
) -> None:
    """The reachability check belongs to the session, whoever built its manager."""
    registry = SessionRegistry()
    registry.set_session(
        "h",
        {
            "handle_id": "h",
            "host": "user@host",
            "container_id": "c",
            "image": "alpine",
            "stop_timeout": 1,
            "session_root": {"path": "/tmp/diavlos-session-h", "state": "planned"},
        },
        SessionType.DOCKER,
    )
    client = MagicMock()
    client.containers.get.return_value = MagicMock(attrs=_docker_attrs())
    session = DockerSession(
        _listening("127.0.0.1"),
        handle_id="h",
        host="user@host",
        container_id="c",
        image="alpine",
        docker_client=client,
        registry=registry,
        reverse_forward_manager=ReverseForwardManager("user@host", registry, "h"),
    )

    with pytest.raises(ForwardSetupError) as excinfo:
        await session.add_reverse_forwards([ReverseForwardSpec(local_port=1883)])

    assert "GatewayPorts clientspecified" in str(excinfo.value.__cause__)
