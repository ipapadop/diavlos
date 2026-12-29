# SPDX-License-Identifier: Apache-2.0
import asyncio
import contextlib
import shlex
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest

from diavlos import ForwardSpec, ReverseForwardSpec
from diavlos.exceptions import ForwardSetupError, TransportError
from diavlos.forward import ForwardHealth, ForwardManager
from diavlos.registry import SessionRegistry
from diavlos.session import Session, SessionFactory, TmuxSession
from diavlos.session_type import SessionType
from diavlos.transport import SSHTransport
from tests import waiting
from tests.integration import support
from tests.unit.forward.fakes import tmux_registry

pytestmark = [pytest.mark.integration, pytest.mark.ssh, pytest.mark.tmux]


async def test_forwarded_port_is_reachable(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
) -> None:
    transport = ssh_tmux_transport
    session_name, workspace = support.tmux_names(request, transport)
    remote_port = support.free_port()
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{session_name}' > {shlex.quote(workspace)}/index.html")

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

    await session.run_cmd(support.http_server(remote_port))
    await waiting.wait_until(
        lambda: f"served-{session_name}" in support.fetch(forward.local_port),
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


async def test_dead_tunnel_is_restored(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
) -> None:
    """A forward holds no state, so a rebuilt session simply starts it again."""
    transport = ssh_tmux_transport
    session_name, workspace = support.tmux_names(request, transport)
    remote_port = support.free_port()
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{session_name}' > {shlex.quote(workspace)}/index.html")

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
    await session.run_cmd(support.http_server(remote_port))
    await waiting.wait_until(
        lambda: f"served-{session_name}" in support.fetch(forward.local_port),
        description="the forwarded port answering",
        timeout=15.0,
    )

    # Kill the tunnel out from under the session, as a restart of the caller would.
    support.close_master(forward.control_path, transport.host)
    assert not support.reachable(forward.local_port)

    stored = isolated_registry.get_session(session.handle_id)
    rebuilt = await SessionFactory().rebuild(
        stored["type"], stored["data"], transport, isolated_registry
    )
    assert isinstance(rebuilt, TmuxSession)

    await waiting.wait_until(
        lambda: f"served-{session_name}" in support.fetch(rebuilt.forwards[0].local_port),
        description="the restored forward answering",
        timeout=15.0,
    )
    await rebuilt.terminate()


async def test_tunnel_is_restored_without_its_directory(
    ssh_tmux_transport: SSHTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart of the caller can delete the directory of the control sockets."""
    # The path of `tmp_path` is too long for a socket.
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime_dir:
        monkeypatch.setenv("XDG_RUNTIME_DIR", runtime_dir)
        manager = ForwardManager(ssh_tmux_transport.host, tmux_registry(), "h")
        [forward] = await manager.start(
            manager.resolve([ForwardSpec(remote_port=support.free_port())])
        )
        support.close_master(forward.control_path, ssh_tmux_transport.host)
        shutil.rmtree(Path(forward.control_path).parent)

        restored = await manager.reconcile()
        try:
            assert await manager.health_all(restored) == [ForwardHealth.HEALTHY]
        finally:
            await manager.release_all()


async def test_taken_port_does_not_block_session(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
) -> None:
    """A session whose forward can't be restored still runs commands, and can remove it."""
    transport = ssh_tmux_transport
    session_name, workspace = support.tmux_names(request, transport)
    await transport.run(f"mkdir -p {workspace}")
    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        session_name=session_name,
        workspace=workspace,
        forwards=[ForwardSpec(remote_port=22), ForwardSpec(remote_port=22)],
    )
    support.add_finalizer(request, session.terminate)
    broken, other = session.forwards
    for forward in (broken, other):
        support.close_master(forward.control_path, transport.host)

    async def rebuild() -> Session:
        stored = isolated_registry.get_session(session.handle_id)
        return await SessionFactory().rebuild(
            stored["type"], stored["data"], transport, isolated_registry
        )

    with socket.create_server(("127.0.0.1", broken.local_port)):
        rebuilt = await rebuild()

        assert [forward.state.value for forward in rebuilt.forwards] == ["acquiring", "owned"]
        assert (await rebuilt.exec_cmd("echo works", timeout=10)).stdout == "works\n"

    rebuilt = await rebuild()  # The port is free again.
    assert [forward.state.value for forward in rebuilt.forwards] == ["owned", "owned"]
    assert support.reachable(broken.local_port)

    await rebuilt.remove_forward(broken.local_port)
    assert [forward.local_port for forward in rebuilt.forwards] == [other.local_port]


async def test_tunnel_without_its_socket_is_closed(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleanup of `/tmp` or a logout removes the socket of a tunnel, which stays open."""
    # The path of `tmp_path` is too long for a socket.
    runtime_directory = Path(tempfile.mkdtemp(dir="/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(runtime_directory, ignore_errors=True))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_directory))
    transport = ssh_tmux_transport
    session_name, workspace = support.tmux_names(request, transport)
    await transport.run(f"mkdir -p {workspace}")
    with socket.create_server(("127.0.0.1", 0)) as service:
        session = await SessionFactory().create(
            SessionType.TMUX,
            transport,
            isolated_registry,
            host=transport.host,
            session_name=session_name,
            workspace=workspace,
            forwards=[ForwardSpec(remote_port=22)],
            reverse_forwards=[ReverseForwardSpec(local_port=service.getsockname()[1])],
        )
        support.add_finalizer(request, session.terminate)
        [forward], [reverse] = session.forwards, session.reverse_forwards
        listening = f"bash -c 'exec 3<>/dev/tcp/127.0.0.1/{reverse.remote_port}'"

        shutil.rmtree(runtime_directory)
        await session.reconcile_forwards()
        assert support.reachable(forward.local_port)
        assert Path(forward.control_path).is_socket()

        Path(forward.control_path).unlink()
        assert support.reachable(forward.local_port)
        await transport.run(listening)
        # Version 0.1.0 could start another master at the path of one that lost its socket.
        options = ["-o", "ControlPersist=yes", "-o", "BatchMode=yes"]
        subprocess.run(
            ["ssh", "-M", "-S", reverse.control_path, "-f", "-N", *options, transport.host],
            check=True,
            stderr=subprocess.DEVNULL,
        )

        await session.terminate()

        assert not support.reachable(forward.local_port)
        with pytest.raises(TransportError):
            await transport.run(listening)


async def test_silent_host_is_given_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host that accepts the connection and then says nothing leaves no `ssh` behind."""
    monkeypatch.setattr("diavlos.forward.tunnel.SSH_TIMEOUT_SECONDS", 1)
    manager = ForwardManager("127.0.0.1", tmux_registry(), "h")
    [forward] = manager.resolve([ForwardSpec(remote_port=22)])
    with socket.create_server(("127.0.0.1", 0)) as server:
        wrapper = tmp_path / "ssh"
        wrapper.write_text(f'#!/bin/sh\nexec ssh -o Port={server.getsockname()[1]} "$@"\n')
        wrapper.chmod(0o700)
        monkeypatch.setattr(SSHTransport, "executable", str(wrapper))

        with pytest.raises(ForwardSetupError) as raised:
            await manager.start([forward])

    assert "did not end within 1 seconds" in str(raised.value.__cause__)
    assert manager.items == []
    left = subprocess.run(["pgrep", "-f", forward.control_path], check=False, capture_output=True)
    assert left.stdout == b""


async def test_concurrent_connections(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
) -> None:
    """A forward is a listener, not a connection: every client shares one SSH master."""
    transport = ssh_tmux_transport
    session_name, workspace = support.tmux_names(request, transport)
    remote_port = support.free_port()
    connections = 10
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{session_name}' > {shlex.quote(workspace)}/index.html")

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
    # The server handles each connection on its own thread, so held connections do not queue.
    await session.run_cmd(support.http_server(remote_port))
    await waiting.wait_until(
        lambda: f"served-{session_name}" in support.fetch(forward.local_port),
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

    assert all(f"served-{session_name}" in response for response in responses)
    stored = isolated_registry.get_session(session.handle_id)
    assert len(stored["data"]["forwards"]) == 1
    check = subprocess.run(
        ["ssh", "-S", forward.control_path, "-O", "check", transport.host],
        check=False,
        timeout=10,
    )
    assert check.returncode == 0

    await session.terminate()


async def test_add_remove_while_running(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
) -> None:
    """A session created without forwards can open one later, and close it again."""
    transport = ssh_tmux_transport
    session_name, workspace = support.tmux_names(request, transport)
    remote_port = support.free_port()
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{session_name}' > {shlex.quote(workspace)}/index.html")

    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        session_name=session_name,
        workspace=workspace,
    )
    assert isinstance(session, TmuxSession)
    await session.run_cmd(support.http_server(remote_port))

    forward = (await session.add_forwards([ForwardSpec(remote_port=remote_port)]))[0]
    await waiting.wait_until(
        lambda: f"served-{session_name}" in support.fetch(forward.local_port),
        description="the added forward answering",
        timeout=15.0,
    )

    await session.remove_forward(forward.local_port)

    assert not support.reachable(forward.local_port)
    assert session.forwards == []
    assert isolated_registry.get_session(session.handle_id)["data"]["forwards"] == []
    await session.terminate()


async def test_ignores_ssh_config_forwards(
    request: pytest.FixtureRequest,
    ssh_config_forward: tuple[SSHTransport, int],
    isolated_registry: SessionRegistry,
) -> None:
    """Each master would otherwise reopen every LocalForward ssh_config sets for the host."""
    transport, config_port = ssh_config_forward
    session_name, workspace = support.tmux_names(request, transport)
    remote_port = support.free_port()
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    await transport.run(f"printf 'served-{session_name}' > {shlex.quote(workspace)}/index.html")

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
    await session.run_cmd(support.http_server(remote_port))
    await waiting.wait_until(
        lambda: f"served-{session_name}" in support.fetch(forward.local_port),
        description="the forwarded port answering",
        timeout=15.0,
    )

    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", config_port), timeout=2).close()


async def test_proxy_command(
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
