# SPDX-License-Identifier: MIT
import asyncio
import contextlib
import shlex
import shutil
import socket
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest

from diavlos import ForwardSpec
from diavlos.exceptions import TransportError
from diavlos.forward import ForwardManager
from diavlos.registry import SessionRegistry
from diavlos.session import SessionFactory, TmuxSession
from diavlos.session_type import SessionType
from diavlos.transport import SSHTransport
from tests.diavlos.forward.fakes import tmux_registry
from tests.integration import support

pytestmark = [pytest.mark.integration, pytest.mark.ssh, pytest.mark.tmux]


def _free_port() -> int:
    """Return a port nothing is listening on right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def test_forwarded_port_reaches_a_server_inside_the_session(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
) -> None:
    transport = ssh_tmux_transport
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    workspace = f"/tmp/diavlos-integration-{token}"
    remote_port = _free_port()

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await transport.run(f"tmux kill-session -t {shlex.quote(session_name)}")
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{token}' > {shlex.quote(workspace)}/index.html")

    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        session_name=session_name,
        workspace=workspace,
        forwards=[ForwardSpec(remote_port=remote_port)],
    )
    assert isinstance(session, TmuxSession)

    forward = session.forwards[0]
    assert forward.spec.remote_port == remote_port
    assert forward.tunnelled is True

    await session.run_cmd(f"python3 -m http.server {remote_port} --bind 127.0.0.1")
    await wait_until(
        lambda: f"served-{token}" in support.fetch(forward.local_port),
        description="the forwarded port answering",
        timeout=15.0,
    )

    # The record names the forward, so another process could release it after a crash.
    stored = isolated_registry.get_session(session.handle_id)
    assert stored["data"]["forwards"][0]["state"] == "owned"
    assert stored["data"]["forwards"][0]["local_port"] == forward.local_port

    await session.terminate()

    assert isolated_registry.get_session(session.handle_id) is None
    assert not support.reachable(forward.local_port)
    with pytest.raises(TransportError):
        await transport.run(f"test -e {shlex.quote(forward.control_path)}")


async def test_a_forward_is_restored_when_its_tunnel_dies(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
) -> None:
    """A forward holds no state, so a rebuilt session simply starts it again."""
    transport = ssh_tmux_transport
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    workspace = f"/tmp/diavlos-integration-{token}"
    remote_port = _free_port()

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await transport.run(f"tmux kill-session -t {shlex.quote(session_name)}")
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{token}' > {shlex.quote(workspace)}/index.html")

    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        session_name=session_name,
        workspace=workspace,
        forwards=[ForwardSpec(remote_port=remote_port)],
    )
    assert isinstance(session, TmuxSession)
    forward = session.forwards[0]
    await session.run_cmd(f"python3 -m http.server {remote_port} --bind 127.0.0.1")
    await wait_until(
        lambda: f"served-{token}" in support.fetch(forward.local_port),
        description="the forwarded port answering",
        timeout=15.0,
    )

    # Kill the tunnel out from under the session, as a restart of the caller would.
    _close_master(forward.control_path, transport.host)
    assert not support.reachable(forward.local_port)

    stored = isolated_registry.get_session(session.handle_id)
    rebuilt = await SessionFactory().rebuild(
        stored["type"], stored["data"], transport, isolated_registry
    )
    assert isinstance(rebuilt, TmuxSession)

    await wait_until(
        lambda: f"served-{token}" in support.fetch(rebuilt.forwards[0].local_port),
        description="the restored forward answering",
        timeout=15.0,
    )
    await rebuilt.terminate()


async def test_one_forward_carries_concurrent_connections(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
) -> None:
    """A forward is a listener, not a connection: every client shares one SSH master."""
    transport = ssh_tmux_transport
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    workspace = f"/tmp/diavlos-integration-{token}"
    remote_port = _free_port()
    connections = 10

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await transport.run(f"tmux kill-session -t {shlex.quote(session_name)}")
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{token}' > {shlex.quote(workspace)}/index.html")

    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        session_name=session_name,
        workspace=workspace,
        forwards=[ForwardSpec(remote_port=remote_port)],
    )
    assert isinstance(session, TmuxSession)
    forward = session.forwards[0]
    # http.server handles each connection on its own thread, so held connections do not queue.
    await session.run_cmd(f"python3 -m http.server {remote_port} --bind 127.0.0.1")
    await wait_until(
        lambda: f"served-{token}" in support.fetch(forward.local_port),
        description="the forwarded port answering",
        timeout=15.0,
    )

    # Open every connection before sending on any, so all are in flight at once.
    with contextlib.ExitStack() as stack:
        clients = [
            stack.enter_context(socket.create_connection(("127.0.0.1", forward.local_port), 5))
            for _ in range(connections)
        ]
        for client in clients:
            client.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
        responses = []
        for client in clients:
            chunks = []
            while chunk := client.recv(4096):
                chunks.append(chunk)
            responses.append(b"".join(chunks).decode(errors="replace"))

    assert all(f"served-{token}" in response for response in responses)
    stored = isolated_registry.get_session(session.handle_id)
    assert len(stored["data"]["forwards"]) == 1
    check = subprocess.run(
        ["ssh", "-S", forward.control_path, "-O", "check", transport.host],
        check=False,
        timeout=10,
    )
    assert check.returncode == 0

    await session.terminate()


async def test_a_forward_added_to_a_running_session_is_reachable_and_removable(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
) -> None:
    """A session created without forwards can open one later, and close it again."""
    transport = ssh_tmux_transport
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    workspace = f"/tmp/diavlos-integration-{token}"
    remote_port = _free_port()

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await transport.run(f"tmux kill-session -t {shlex.quote(session_name)}")
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{token}' > {shlex.quote(workspace)}/index.html")

    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        session_name=session_name,
        workspace=workspace,
    )
    assert isinstance(session, TmuxSession)
    await session.run_cmd(f"python3 -m http.server {remote_port} --bind 127.0.0.1")

    forward = (await session.add_forwards([ForwardSpec(remote_port=remote_port)]))[0]
    await wait_until(
        lambda: f"served-{token}" in support.fetch(forward.local_port),
        description="the added forward answering",
        timeout=15.0,
    )

    await session.remove_forward(forward.local_port)

    assert not support.reachable(forward.local_port)
    assert session.forwards == []
    assert isolated_registry.get_session(session.handle_id)["data"]["forwards"] == []
    await session.terminate()


async def test_a_forward_opens_none_of_the_forwardings_in_the_callers_ssh_config(
    request: pytest.FixtureRequest,
    ssh_config_forward: tuple[SSHTransport, int],
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
) -> None:
    """Each master would otherwise reopen every LocalForward ssh_config sets for the host."""
    transport, config_port = ssh_config_forward
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    workspace = f"/tmp/diavlos-integration-{token}"
    remote_port = _free_port()

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await transport.run(f"tmux kill-session -t {shlex.quote(session_name)}")
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{token}' > {shlex.quote(workspace)}/index.html")

    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        session_name=session_name,
        workspace=workspace,
        forwards=[ForwardSpec(remote_port=remote_port)],
    )
    assert isinstance(session, TmuxSession)
    support.add_finalizer(request, session.terminate)
    forward = session.forwards[0]
    await session.run_cmd(f"python3 -m http.server {remote_port} --bind 127.0.0.1")
    await wait_until(
        lambda: f"served-{token}" in support.fetch(forward.local_port),
        description="the forwarded port answering",
        timeout=15.0,
    )

    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", config_port), timeout=2).close()


async def test_a_forward_opens_through_a_proxy_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ssh_tmux_transport: SSHTransport,
) -> None:
    """The proxy runs as long as the master, and must not hold the output of its start."""
    if shutil.which("nc") is None:
        pytest.skip("needs nc as the proxy command")
    config = tmp_path / "ssh_config"
    config.write_text("Host *\n    ProxyCommand nc %h %p\n    Include ~/.ssh/config\n")
    wrapper = tmp_path / "ssh"
    wrapper.write_text(f'#!/bin/sh\nexec ssh -F {shlex.quote(str(config))} "$@"\n')
    wrapper.chmod(0o700)
    monkeypatch.setattr(SSHTransport, "executable", str(wrapper))
    manager = ForwardManager(ssh_tmux_transport.host, tmux_registry(), "h")

    try:
        async with asyncio.timeout(20):
            [forward] = await manager.start(manager.resolve([ForwardSpec(remote_port=22)]))
        with socket.create_connection(("127.0.0.1", forward.local_port), timeout=5) as client:
            assert client.recv(4) == b"SSH-"
    finally:
        await manager.release_all()


def _close_master(control_path: str, host: str) -> None:
    """Ask one forward's SSH master to exit, as a caller-side restart would."""
    subprocess.run(["ssh", "-S", control_path, "-O", "exit", host], check=False, timeout=10)
