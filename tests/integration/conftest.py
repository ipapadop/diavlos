# SPDX-License-Identifier: Apache-2.0
import contextlib
import os
import shlex
import shutil
import socketserver
import subprocess
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import docker
import pytest

from diavlos.forward.models import DOCKER_HOST_NAME
from diavlos.mount import SSHFSConfig
from diavlos.registry import SessionRegistry
from diavlos.transport import LocalTransport, SSHTransport

from . import support


@pytest.fixture(autouse=True)
async def await_finalizers() -> AsyncIterator[list[Callable[[], Awaitable[object]]]]:
    """Await what `support.add_finalizer()` registered, last first, in the loop of the test."""
    finalizers: list[Callable[[], Awaitable[object]]] = []
    yield finalizers
    async with contextlib.AsyncExitStack() as stack:
        for finalizer in finalizers:
            stack.push_async_callback(finalizer)


@pytest.fixture
def local_transport() -> LocalTransport:
    # Not a coroutine: tests look this fixture up by name while their event loop runs.
    try:
        subprocess.run(["sh", "-c", "printf diavlos-local-probe"], check=True, capture_output=True)
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"local integration unavailable: shell probe failed: {exc}")
    return LocalTransport()


@pytest.fixture
def isolated_registry() -> SessionRegistry:
    return SessionRegistry()


@pytest.fixture
def local_tmux_transport(local_transport: LocalTransport) -> LocalTransport:
    if shutil.which("tmux") is None:
        pytest.skip("tmux integration unavailable: executable not found")
    return local_transport


@pytest.fixture
def local_screen_transport(local_transport: LocalTransport) -> LocalTransport:
    support.require_local_commands(("screen", "pkill", "pgrep"), "screen integration")
    return local_transport


@pytest.fixture
def local_dtach_transport(local_transport: LocalTransport) -> LocalTransport:
    support.require_local_commands(("dtach", "pkill", "pgrep"), "dtach integration")
    return local_transport


@pytest.fixture(scope="session")
def ssh_host() -> str:
    return os.environ.get("DIAVLOS_TEST_SSH_HOST", "localhost")


@pytest.fixture(scope="session")
def ssh_transport(ssh_host: str) -> SSHTransport:
    if shutil.which("ssh") is None:
        pytest.skip("ssh integration unavailable: ssh executable not found")
    if shutil.which("scp") is None:
        pytest.skip("ssh integration unavailable: scp executable not found")

    transport = SSHTransport(
        ssh_host,
        batch_mode=True,
        connect_timeout=5,
        timeout=10,
    )
    support.probe_ssh(ssh_host)
    return transport


@pytest.fixture
def ssh_tmux_transport(ssh_transport: SSHTransport) -> SSHTransport:
    support.require_command(ssh_transport.host, "tmux", "tmux over SSH")
    return ssh_transport


@pytest.fixture
def ssh_screen_transport(ssh_transport: SSHTransport) -> SSHTransport:
    support.require_commands(
        ssh_transport.host,
        ("screen", "pkill", "pgrep"),
        "screen over SSH",
    )
    return ssh_transport


@pytest.fixture
def ssh_config_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ssh_tmux_transport: SSHTransport
) -> tuple[SSHTransport, int]:
    """Point tunnel masters at an ssh_config that also opens a `LocalForward` of its own.

    Returns a transport for the session, and the caller's port the configured forward uses.

    The session's own transport keeps the plain `ssh`, so only Diavlos's tunnels read the
    test config; `~/.ssh/config` is included, never edited.
    """
    port = support.free_port()
    config = tmp_path / "ssh_config"
    config.write_text(
        f"Host *\n    LocalForward 127.0.0.1:{port} 127.0.0.1:22\n    Include ~/.ssh/config\n"
    )
    wrapper = tmp_path / "ssh"
    wrapper.write_text(
        f'#!/bin/sh\nexec ssh -F {shlex.quote(str(config))} -o ConnectTimeout=5 "$@"\n'
    )
    wrapper.chmod(0o700)
    transport = SSHTransport(
        ssh_tmux_transport.host, batch_mode=True, connect_timeout=5, timeout=10
    )
    transport.executable = "ssh"  # type: ignore[misc]
    monkeypatch.setattr(SSHTransport, "executable", str(wrapper))
    return transport, port


@pytest.fixture
def caller_service() -> Iterator[tuple[int, str]]:
    """A TCP service on the caller's machine that answers each connection with a token."""
    token = f"reached-{uuid.uuid4().hex}"

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            self.request.sendall(token.encode())

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1]), token
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def ssh_dtach_transport(ssh_transport: SSHTransport) -> SSHTransport:
    support.require_commands(
        ssh_transport.host,
        ("dtach", "pkill", "pgrep"),
        "dtach over SSH",
    )
    return ssh_transport


@pytest.fixture(scope="session")
def docker_image() -> str:
    return os.environ.get("DIAVLOS_TEST_DOCKER_IMAGE", "alpine:3.20")


@pytest.fixture(scope="session")
def docker_client(docker_image: str) -> Iterator[docker.DockerClient]:
    yield from support.docker_client_lifecycle(docker.from_env, docker_image, "docker integration")


@pytest.fixture(scope="session")
def ssh_docker_client(
    ssh_host: str, ssh_transport: SSHTransport, docker_image: str
) -> Iterator[docker.DockerClient]:
    yield from support.docker_client_lifecycle(
        lambda: docker.DockerClient(base_url=f"ssh://{ssh_host}"),
        docker_image,
        "docker over SSH integration",
    )


@dataclass(frozen=True)
class SSHFSEnvironment:
    """A destination proven able to mount a caller directory over SSHFS."""

    transport: LocalTransport
    config: SSHFSConfig
    source_path: str


@pytest.fixture
async def sshfs_environment(local_transport: LocalTransport) -> SSHFSEnvironment:
    """Skip unless this host can really mount the configured caller directory."""
    capability = "sshfs integration"
    config = support.sshfs_config(capability)
    source_path = support.sshfs_source_path(capability)
    await support.probe_sshfs(local_transport, config, source_path, capability)
    return SSHFSEnvironment(local_transport, config, source_path)


@pytest.fixture(scope="session")
def docker_in_virtual_machine(ssh_host: str, ssh_docker_client: docker.DockerClient) -> bool:
    """Return whether the containers of the Docker host run in a virtual machine."""
    return support.runs_in_virtual_machine(ssh_docker_client, ssh_host)


@pytest.fixture(scope="session")
def docker_gateway(
    ssh_host: str, ssh_docker_client: docker.DockerClient, *, docker_in_virtual_machine: bool
) -> str:
    """Return the Docker host's default gateway, skipping unless sshd can listen on it alone."""
    if docker_in_virtual_machine:
        return DOCKER_HOST_NAME
    gateway = str(ssh_docker_client.networks.get("bridge").attrs["IPAM"]["Config"][0]["Gateway"])
    support.probe_gateway_ports(ssh_host, gateway, "docker reverse forward integration")
    return gateway
