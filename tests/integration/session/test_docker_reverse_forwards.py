# SPDX-License-Identifier: Apache-2.0
"""Tests that a real container reaches a caller's service through its gateway."""

import contextlib
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

import docker
import pytest

from diavlos import ReverseForwardSpec
from diavlos.forward import ResolvedReverseForward
from diavlos.registry import SessionRegistry
from diavlos.session import DockerSession, SessionFactory
from diavlos.session_type import SessionType
from diavlos.transport import SSHTransport
from tests.integration import support

pytestmark = [pytest.mark.integration, pytest.mark.docker, pytest.mark.ssh]


@pytest.fixture
async def create_session(
    ssh_transport: SSHTransport,
    docker_image: str,
    docker_gateway: str,
    isolated_registry: SessionRegistry,
) -> AsyncIterator[Callable[..., Awaitable[DockerSession]]]:
    """Create Docker sessions over SSH that are terminated after the test."""
    sessions: list[DockerSession] = []

    async def create(reverse_forwards: Sequence[ReverseForwardSpec] = ()) -> DockerSession:
        session = await SessionFactory().create(
            SessionType.DOCKER,
            ssh_transport,
            isolated_registry,
            image=docker_image,
            host=ssh_transport.host,
            name=f"diavlos-integration-{uuid.uuid4().hex}",
            reverse_forwards=reverse_forwards,
        )
        assert isinstance(session, DockerSession)
        sessions.append(session)
        return session

    yield create
    for session in sessions:
        with contextlib.suppress(Exception):
            await session.terminate()


async def _read_from_container(session: DockerSession, forward: ResolvedReverseForward) -> str:
    """Connect to a reverse forward from inside the container and read the reply."""
    return (
        await session.exec_cmd(
            f"nc -w 5 {forward.remote_host} {forward.remote_port} </dev/null", timeout=15
        )
    ).stdout


async def _listeners(transport: SSHTransport, port: int | None) -> set[str]:
    """Return the addresses the Docker host listens on at a port."""
    output = await transport.run("if command -v ss >/dev/null; then ss -ltn; else netstat -an; fi")
    rows = (line.split() for line in output.splitlines())
    # macOS puts a dot before the port.
    found = (re.fullmatch(r"(.*)[.:](\d+)", row[3]) for row in rows if "LISTEN" in row)
    return {f"{match[1]}:{port}" for match in found if match and match[2] == str(port)}


async def test_container_reaches_caller(
    create_session: Callable[..., DockerSession],
    ssh_transport: SSHTransport,
    docker_gateway: str,
    isolated_registry: SessionRegistry,
    caller_service: tuple[int, str],
) -> None:
    """A container reaches a caller service through its gateway."""
    local_port, token = caller_service
    session = await create_session([ReverseForwardSpec(local_port=local_port)])
    forward = session.reverse_forwards[0]

    assert forward.remote_host == docker_gateway
    assert await _listeners(ssh_transport, forward.remote_port) == {
        f"{forward.listen_host}:{forward.remote_port}"
    }
    assert token in await _read_from_container(session, forward)

    # A rebuild restores a dead tunnel on the port the container was told to connect to.
    support.close_master(forward.control_path, ssh_transport.host)
    assert token not in await _read_from_container(session, forward)
    stored = isolated_registry.get_session(session.handle_id)
    assert stored is not None
    rebuilt = await SessionFactory().rebuild(
        stored["type"], stored["data"], ssh_transport, isolated_registry
    )
    assert isinstance(rebuilt, DockerSession)
    assert rebuilt.reverse_forwards[0].remote_port == forward.remote_port
    assert token in await _read_from_container(rebuilt, forward)

    await rebuilt.terminate()

    assert isolated_registry.get_session(session.handle_id) is None
    assert await _listeners(ssh_transport, forward.remote_port) == set()


async def test_add_remove_while_running(
    create_session: Callable[..., DockerSession],
    ssh_transport: SSHTransport,
    docker_gateway: str,
    caller_service: tuple[int, str],
) -> None:
    """A reverse forward is added to and removed from a running container."""
    local_port, token = caller_service
    session = await create_session()

    forward = (await session.add_reverse_forwards([ReverseForwardSpec(local_port=local_port)]))[0]

    assert forward.remote_host == docker_gateway
    assert token in await _read_from_container(session, forward)
    await session.remove_reverse_forward(local_port)
    assert token not in await _read_from_container(session, forward)
    assert await _listeners(ssh_transport, forward.remote_port) == set()


async def test_follows_network_change(
    request: pytest.FixtureRequest,
    create_session: Callable[..., DockerSession],
    ssh_transport: SSHTransport,
    ssh_docker_client: docker.DockerClient,
    docker_gateway: str,
    caller_service: tuple[int, str],
    *,
    docker_in_virtual_machine: bool,
) -> None:
    """The old tunnel still looks healthy after the move, but the container has a new gateway."""
    if docker_in_virtual_machine:
        pytest.skip("a container in a virtual machine has one name for its host on every network")
    local_port, token = caller_service
    session = await create_session([ReverseForwardSpec(local_port=local_port)])
    before = session.reverse_forwards[0]
    network = ssh_docker_client.networks.create(f"diavlos-integration-{uuid.uuid4().hex}")

    async def cleanup() -> None:
        # Docker removes a network only once no container is attached to it.
        with contextlib.suppress(Exception):
            await session.terminate()
        network.remove()

    support.add_finalizer(request, cleanup)
    network.connect(session.container_id)
    ssh_docker_client.networks.get("bridge").disconnect(session.container_id)
    network.reload()

    await session.reconcile_reverse_forwards()

    after = session.reverse_forwards[0]
    assert after.remote_host == network.attrs["IPAM"]["Config"][0]["Gateway"]
    assert after.remote_host != docker_gateway
    assert after.remote_port == before.remote_port
    assert await _listeners(ssh_transport, after.remote_port) == {
        f"{after.remote_host}:{after.remote_port}"
    }
    assert token in await _read_from_container(session, after)
