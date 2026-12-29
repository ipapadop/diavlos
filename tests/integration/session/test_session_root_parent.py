# SPDX-License-Identifier: Apache-2.0
"""Real sessions whose root is below a directory that the caller chose."""

import asyncio
import json
import shlex
import uuid
from pathlib import Path

import pytest

from diavlos import Diavlos, SessionFactory, SessionRegistry
from diavlos.exceptions import SessionSetupError, TransportError
from diavlos.runtime.tmux import MAX_SESSION_ROOT_PARENT_BYTES
from diavlos.transport import SSHTransport, Transport

from .. import support

pytestmark = [pytest.mark.integration]

BACKENDS = [
    pytest.param("tmux", "local_tmux_transport", marks=[pytest.mark.local, pytest.mark.tmux]),
    pytest.param("dtach", "local_dtach_transport", marks=[pytest.mark.local, pytest.mark.dtach]),
    pytest.param("docker", "local_transport", marks=[pytest.mark.local, pytest.mark.docker]),
    pytest.param("tmux", "ssh_tmux_transport", marks=[pytest.mark.ssh, pytest.mark.tmux]),
    pytest.param("dtach", "ssh_dtach_transport", marks=[pytest.mark.ssh, pytest.mark.dtach]),
]


async def _parent(request: pytest.FixtureRequest, transport: Transport, mode: str) -> str:
    """Make a directory on the session host, with a space and short enough for dtach."""
    parent = f"/tmp/diavlos parent-{uuid.uuid4().hex[:8]}"
    await transport.run(f"mkdir -m {mode} -- {shlex.quote(parent)}")

    async def remove() -> None:
        await transport.run(f"rm -rf -- {shlex.quote(parent)}")

    support.add_finalizer(request, remove)
    return parent


async def _list(transport: Transport, directory: str) -> list[str]:
    return (await transport.run(f"ls -A -- {shlex.quote(directory)}")).split()


@pytest.mark.parametrize(("backend", "transport_fixture"), BACKENDS)
async def test_session_below_another_parent(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    host = transport.host if isinstance(transport, SSHTransport) else None
    parent = await _parent(request, transport, "0700")
    saved: list[str] = []
    registry = SessionRegistry(on_change=lambda data: saved.append(json.dumps(data)))
    diavlos = Diavlos(transport, SessionFactory(), registry, host)
    options = {"workspace": "/tmp"}
    if backend == "docker":
        request.getfixturevalue("docker_client")
        options = {"image": request.getfixturevalue("docker_image")}
    elif backend == "tmux":
        options["session_name"] = f"diavlos-{uuid.uuid4().hex}"

    session = await diavlos.create_session(backend, session_root_parent=parent, **options)

    async def terminate() -> None:
        if diavlos.registry.get_session(session.handle_id) is not None:
            await diavlos.terminate_session(session.handle_id)

    support.add_finalizer(request, terminate)
    name = f"diavlos-session-{session.handle_id}"
    assert await _list(transport, parent) == [name]
    assert (await session.exec_cmd("printf first", timeout=20)).stdout == "first"
    job = await session.start_job("sleep 1; printf job")

    # Another process has only the saved registry.
    later = Diavlos(transport, SessionFactory(), SessionRegistry(json.loads(saved[-1])), host)
    rebuilt = await later.get_session(session.handle_id)
    assert rebuilt is not None
    assert (await rebuilt.exec_cmd("printf second", timeout=20)).stdout == "second"
    found = await rebuilt.get_job(job.id)
    assert found is not None
    assert (await found.wait(timeout=20)).stdout == "job"
    source = tmp_path / "source"
    source.write_text("copied")
    target = "/tmp/copied" if backend == "docker" else f"{parent}/{name}/exec/copied"
    await rebuilt.sync_local_to_remote(str(source), target)
    assert (await rebuilt.exec_cmd(f"cat {shlex.quote(target)}", timeout=20)).stdout == "copied"
    with pytest.raises(TransportError):
        await transport.run(f"test -e /tmp/{name}")

    await rebuilt.terminate()

    assert await _list(transport, parent) == []
    diavlos.registry.delete_session(session.handle_id)


@pytest.mark.parametrize(
    "transport_fixture",
    [
        pytest.param("local_dtach_transport", marks=pytest.mark.local),
        pytest.param("ssh_dtach_transport", marks=pytest.mark.ssh),
    ],
)
@pytest.mark.dtach
async def test_unsafe_parent_is_refused(
    request: pytest.FixtureRequest, transport_fixture: str
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    host = transport.host if isinstance(transport, SSHTransport) else None
    parent = await _parent(request, transport, "0777")
    diavlos = Diavlos(transport, SessionFactory(), SessionRegistry(), host)

    with pytest.raises(SessionSetupError, match="sticky bit"):
        await diavlos.create_session("dtach", workspace="/tmp", session_root_parent=parent)

    assert await _list(transport, parent) == []
    assert diavlos.list_sessions(include_incomplete=True) == []


@pytest.mark.local
@pytest.mark.tmux
async def test_busy_tmux_shell_with_the_longest_parent(
    request: pytest.FixtureRequest, local_tmux_transport: Transport
) -> None:
    """While a command runs, a terminal drops the end of a line that is too long."""
    parent = f"/tmp/diavlos-{uuid.uuid4().hex}".ljust(MAX_SESSION_ROOT_PARENT_BYTES, "p")
    await local_tmux_transport.run(f"mkdir -m 0700 -- {parent}")

    async def remove() -> None:
        await local_tmux_transport.run(f"rm -rf -- {parent}")

    support.add_finalizer(request, remove)
    diavlos = Diavlos(local_tmux_transport, SessionFactory(), SessionRegistry())
    session = await diavlos.create_session(
        "tmux",
        session_name=f"diavlos-{uuid.uuid4().hex}",
        workspace="/tmp",
        session_root_parent=parent,
    )
    support.add_finalizer(request, session.terminate)
    await session.exec_cmd("true", timeout=20)

    await session.run_cmd("sleep 3")
    await asyncio.sleep(1)
    result = await session.exec_cmd("pwd", cwd="/", timeout=20)

    assert result.stdout.strip() == "/"
