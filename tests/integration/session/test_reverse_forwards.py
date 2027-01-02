# SPDX-License-Identifier: Apache-2.0
import contextlib
import shlex
import socket

import pytest

from diavlos import ReverseForwardSpec
from diavlos.registry import SessionRegistry
from diavlos.session import SessionFactory, TmuxSession
from diavlos.session_type import SessionType
from diavlos.transport import SSHTransport
from tests import waiting
from tests.integration import support

pytestmark = [pytest.mark.integration, pytest.mark.ssh, pytest.mark.tmux]


async def _read_from_session_host(transport: SSHTransport, port: int) -> str:
    """Connect to a port of the session's host from the host itself and read the reply."""
    script = (
        "import socket\n"
        f"with socket.create_connection(('127.0.0.1', {port}), timeout=5) as client:\n"
        "    print(client.recv(4096).decode())\n"
    )
    return await transport.run(f"python3 -c {shlex.quote(script)}")


async def _reaches(transport: SSHTransport, port: int, token: str) -> bool:
    with contextlib.suppress(Exception):
        return token in await _read_from_session_host(transport, port)
    return False


async def test_reaches_caller_service(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
    caller_service: tuple[int, str],
) -> None:
    """A reverse forward reaches a caller service from the session host."""
    transport = ssh_tmux_transport
    support.require_command(transport.host, "python3", "reverse forward client over SSH")
    caller_port, token = caller_service
    name, _ = support.tmux_names(request, transport)

    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        name=name,
        workspace="/tmp",
        reverse_forwards=[ReverseForwardSpec(caller_port=caller_port)],
    )
    assert isinstance(session, TmuxSession)
    forward = session.reverse_forwards[0]
    assert forward.tunnelled is True
    assert forward.session_port is not None
    assert token in await _read_from_session_host(transport, forward.session_port)

    # Kill the tunnel out from under the session; a rebuild restores it on the same port,
    # so whatever the session was told to connect to keeps working.
    support.close_master(forward.control_path, transport.host)
    assert not await _reaches(transport, forward.session_port, token)
    stored = isolated_registry.get_record(session.handle_id)
    rebuilt = await SessionFactory().rebuild(
        stored["type"], stored["data"], transport, isolated_registry
    )
    assert isinstance(rebuilt, TmuxSession)
    assert rebuilt.reverse_forwards[0].session_port == forward.session_port
    await waiting.wait_until(
        lambda: _reaches(transport, forward.session_port, token),
        description="the restored reverse forward answering",
        timeout=15.0,
    )

    await rebuilt.terminate()

    assert isolated_registry.get_record(session.handle_id) is None
    assert not await _reaches(transport, forward.session_port, token)


async def test_add_remove_while_running(
    request: pytest.FixtureRequest,
    ssh_tmux_transport: SSHTransport,
    isolated_registry: SessionRegistry,
    caller_service: tuple[int, str],
) -> None:
    """Reverse forwards added and removed while the session runs."""
    transport = ssh_tmux_transport
    support.require_command(transport.host, "python3", "reverse forward client over SSH")
    caller_port, token = caller_service
    name, _ = support.tmux_names(request, transport)
    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        name=name,
        workspace="/tmp",
    )
    session_port = support.free_port()

    added = await session.add_reverse_forwards(
        [ReverseForwardSpec(caller_port=caller_port, session_port=session_port)]
    )

    assert added[0].session_port == session_port
    assert token in await _read_from_session_host(transport, session_port)
    await session.remove_reverse_forward(caller_port)
    assert not await _reaches(transport, session_port, token)
    await session.terminate()


async def test_ignores_ssh_config_forwards(
    request: pytest.FixtureRequest,
    ssh_config_forward: tuple[SSHTransport, int],
    isolated_registry: SessionRegistry,
    caller_service: tuple[int, str],
) -> None:
    """`ssh -O forward` would otherwise send ssh_config's forwardings along with its own."""
    transport, config_port = ssh_config_forward
    support.require_command(transport.host, "python3", "reverse forward client over SSH")
    caller_port, token = caller_service
    name, _ = support.tmux_names(request, transport)
    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=transport.host,
        name=name,
        workspace="/tmp",
        reverse_forwards=[ReverseForwardSpec(caller_port=caller_port)],
    )
    assert isinstance(session, TmuxSession)
    support.add_finalizer(request, session.terminate)
    forward = session.reverse_forwards[0]
    assert forward.session_port is not None
    assert token in await _read_from_session_host(transport, forward.session_port)

    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", config_port), timeout=2).close()
