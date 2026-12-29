# SPDX-License-Identifier: Apache-2.0
import contextlib
import shlex
import uuid

import docker
import pytest

from diavlos import ForwardSetupError, ForwardSpec
from diavlos.registry import SessionRegistry
from diavlos.session import DockerSession, SessionFactory
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, SSHTransport
from tests import waiting
from tests.integration import support

pytestmark = [pytest.mark.integration, pytest.mark.docker, pytest.mark.local]


async def test_published_port_locally(
    docker_client: docker.DockerClient,
    docker_image: str,
    local_transport: LocalTransport,
    isolated_registry: SessionRegistry,
) -> None:
    """A local Docker session needs no tunnel: publishing the port is the whole job."""
    token = uuid.uuid4().hex
    session = await SessionFactory().create(
        SessionType.DOCKER,
        local_transport,
        isolated_registry,
        image=docker_image,
        name=f"diavlos-integration-{token}",
        forwards=[ForwardSpec(remote_port=80)],
    )
    assert isinstance(session, DockerSession)

    try:
        forward = session.forwards[0]
        assert forward.tunnelled is False

        # busybox nc answers one request at a time, which is all this needs.
        server = (
            f"while true; do printf 'HTTP/1.0 200 OK\r\n\r\nserved-{token}' | nc -l -p 80; done"
        )
        (await session.exec_cmd(f"nohup sh -c {shlex.quote(server)} >/dev/null 2>&1 &")).check()
        await waiting.wait_until(
            lambda: f"served-{token}" in support.fetch(forward.local_port),
            description="the published port answering",
            timeout=15.0,
        )
    finally:
        with contextlib.suppress(Exception):
            await session.terminate()

    assert not support.reachable(forward.local_port)


@pytest.mark.ssh
async def test_forward_added_to_remote(
    ssh_host: str,
    ssh_transport: SSHTransport,
    ssh_docker_client: docker.DockerClient,
    docker_image: str,
    isolated_registry: SessionRegistry,
    *,
    docker_in_virtual_machine: bool,
) -> None:
    """A running container cannot publish a port, so the tunnel goes to its address."""
    token = uuid.uuid4().hex
    session = await SessionFactory().create(
        SessionType.DOCKER,
        ssh_transport,
        isolated_registry,
        image=docker_image,
        host=ssh_host,
        name=f"diavlos-integration-{token}",
    )
    assert isinstance(session, DockerSession)

    try:
        server = (
            f"while true; do printf 'HTTP/1.0 200 OK\r\n\r\nserved-{token}' | nc -l -p 80; done"
        )
        (await session.exec_cmd(f"nohup sh -c {shlex.quote(server)} >/dev/null 2>&1 &")).check()
        if docker_in_virtual_machine:
            with pytest.raises(ForwardSetupError, match="virtual machine"):
                await session.add_forwards([ForwardSpec(remote_port=80)])
            return
        forward = (await session.add_forwards([ForwardSpec(remote_port=80)]))[0]
        await waiting.wait_until(
            lambda: f"served-{token}" in support.fetch(forward.local_port),
            description="the added forward answering",
            timeout=15.0,
        )
        await session.remove_forward(forward.local_port)
        assert not support.reachable(forward.local_port)
    finally:
        with contextlib.suppress(Exception):
            await session.terminate()

    assert isolated_registry.list_sessions(include_incomplete=True) == []
