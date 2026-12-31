# SPDX-License-Identifier: Apache-2.0
"""Sessions whose type Diavlos picks, and the check of the tools, on real hosts."""

import contextlib
import copy
import shlex
import uuid

import docker
import pytest

from diavlos import (
    Diavlos,
    Feature,
    NoUsableToolError,
    Session,
    SessionFactory,
    SessionRegistry,
    SessionSetupError,
)
from diavlos.runtime import Runtime, RuntimeStatus
from diavlos.runtime.dtach import DtachRuntime
from diavlos.runtime.screen import ScreenRuntime
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.session import DockerSession
from diavlos.transport import Transport

from .. import support

pytestmark = pytest.mark.integration

HOSTS = [
    pytest.param("local", marks=pytest.mark.local),
    pytest.param("ssh", marks=pytest.mark.ssh),
]
DOCKER_HOSTS = [
    pytest.param("docker_client", "local_transport", marks=pytest.mark.local, id="local"),
    pytest.param("ssh_docker_client", "ssh_transport", marks=pytest.mark.ssh, id="ssh"),
]
RUNTIMES: dict[str, type[Runtime]] = {
    "tmux": TmuxRuntime,
    "screen": ScreenRuntime,
    "dtach": DtachRuntime,
}
SHELL_TOOLS = [
    pytest.param("tmux", marks=pytest.mark.tmux),
    pytest.param("screen", marks=pytest.mark.screen),
    pytest.param("dtach", marks=pytest.mark.dtach),
]


def _only(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, host: str, tool: str
) -> Transport:
    """Hide every other shell tool, and return the transport to a host that has this one."""
    transport: Transport = request.getfixturevalue(f"{host}_{tool}_transport")
    for other, runtime in RUNTIMES.items():
        if other != tool:
            monkeypatch.setattr(runtime, "executable", "/nonexistent")
    return transport


async def _directory(request: pytest.FixtureRequest, transport: Transport, name: str) -> str:
    """Make a private directory on the host, which is removed after the test."""
    path = f"/tmp/{name}-{uuid.uuid4().hex[:8]}"
    await transport.run(f"mkdir -m 700 -- {shlex.quote(path)}")

    async def remove() -> None:
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf -- {shlex.quote(path)}")

    support.add_finalizer(request, remove)
    return path


async def _create(request: pytest.FixtureRequest, diavlos: Diavlos, **arguments: object) -> Session:
    """Create an automatic session, which is released after the test if the test did not."""
    session = await diavlos.create_auto_session(**arguments)
    # A copy, because the test can release the session through another registry.
    data = copy.deepcopy(diavlos.registry.data)

    async def terminate() -> None:
        registry = SessionRegistry(data)
        await Diavlos(diavlos.transport, SessionFactory(), registry).terminate_session(
            session.handle_id
        )

    support.add_finalizer(request, terminate)
    return session


async def _is_absent(transport: Transport, path: str) -> bool:
    quoted = shlex.quote(path)
    return await transport.run(f"if [ -e {quoted} ]; then echo no; else echo yes; fi") == "yes\n"


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("tool", SHELL_TOOLS)
async def test_starts_in_the_workspace(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    isolated_registry: SessionRegistry,
    host: str,
    tool: str,
) -> None:
    transport = _only(request, monkeypatch, host, tool)
    workspace = await _directory(request, transport, "diavlos it's a $HOME")
    diavlos = Diavlos(transport, SessionFactory(), isolated_registry)

    session = await _create(request, diavlos, workspace=workspace)

    assert session.session_type == tool
    assert (await session.exec_cmd("pwd", timeout=20)).stdout == f"{workspace}\n"


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("tool", SHELL_TOOLS)
async def test_recovered_and_released_by_another_process(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    isolated_registry: SessionRegistry,
    host: str,
    tool: str,
) -> None:
    transport = _only(request, monkeypatch, host, tool)
    workspace = await _directory(request, transport, "diavlos")
    session = await _create(
        request, Diavlos(transport, SessionFactory(), isolated_registry), workspace=workspace
    )
    session.close()

    registry = SessionRegistry(copy.deepcopy(isolated_registry.data))
    later = Diavlos(transport, SessionFactory(), registry)
    record = copy.deepcopy(registry.get_session(session.handle_id))
    assert record is not None
    assert record["type"] == tool
    rebuilt = await later.get_session(session.handle_id)
    assert rebuilt is not None
    with rebuilt:
        assert (await rebuilt.exec_cmd("pwd", timeout=20)).stdout == f"{workspace}\n"
    await later.terminate_session(session.handle_id)

    assert registry.list_sessions(include_incomplete=True) == []
    assert await SessionFactory().runtime_status(record, transport) is RuntimeStatus.ABSENT
    assert await _is_absent(transport, str(session.session_root))


@pytest.mark.parametrize("host", HOSTS)
async def test_missing_workspace_leaves_nothing(
    request: pytest.FixtureRequest, isolated_registry: SessionRegistry, host: str
) -> None:
    transport: Transport = request.getfixturevalue(f"{host}_transport")
    parent = await _directory(request, transport, "diavlos")
    diavlos = Diavlos(transport, SessionFactory(), isolated_registry)

    with pytest.raises(SessionSetupError, match="not a directory that can be entered") as caught:
        await _create(request, diavlos, workspace=f"{parent}/absent", session_root_parent=parent)

    # No tool is blamed for the mistake of the caller.
    assert not isinstance(caught.value, NoUsableToolError)
    assert isolated_registry.list_sessions(include_incomplete=True) == []
    # Every session root of the call would be in this directory.
    assert await transport.run(f"ls -A {parent}") == ""


@pytest.mark.docker
@pytest.mark.parametrize(("client_fixture", "transport_fixture"), DOCKER_HOSTS)
async def test_isolation_uses_docker(
    request: pytest.FixtureRequest,
    isolated_registry: SessionRegistry,
    docker_image: str,
    client_fixture: str,
    transport_fixture: str,
) -> None:
    client: docker.DockerClient = request.getfixturevalue(client_fixture)
    transport: Transport = request.getfixturevalue(transport_fixture)
    diavlos = Diavlos(transport, SessionFactory(), isolated_registry)
    workspace = f"/diavlos-{uuid.uuid4().hex[:8]}"

    session = await _create(
        request, diavlos, workspace=workspace, needs={Feature.ISOLATION}, image=docker_image
    )

    assert isinstance(session, DockerSession)
    assert session.session_type == "docker"
    with session:
        assert (await session.exec_cmd("pwd", timeout=20)).stdout == f"{workspace}\n"
        # The directory is in the container only.
        assert await _is_absent(transport, workspace)
    await diavlos.terminate_session(session.handle_id)
    with pytest.raises(docker.errors.NotFound):
        client.containers.get(session.container_id)
    assert isolated_registry.list_sessions(include_incomplete=True) == []


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("tool", SHELL_TOOLS)
async def test_check_tools_agrees_with_the_host(
    request: pytest.FixtureRequest, host: str, tool: str
) -> None:
    transport: Transport = request.getfixturevalue(f"{host}_{tool}_transport")

    statuses = {s.session_type: s for s in await Diavlos(transport, SessionFactory()).check_tools()}

    assert (statuses[tool].usable, statuses[tool].reason) == (True, None)
    assert statuses[tool].version is not None


@pytest.mark.docker
@pytest.mark.parametrize(("client_fixture", "transport_fixture"), DOCKER_HOSTS)
async def test_check_tools_agrees_with_the_docker_daemon(
    request: pytest.FixtureRequest, client_fixture: str, transport_fixture: str
) -> None:
    client: docker.DockerClient = request.getfixturevalue(client_fixture)
    transport: Transport = request.getfixturevalue(transport_fixture)

    statuses = {s.session_type: s for s in await Diavlos(transport, SessionFactory()).check_tools()}

    assert (statuses["docker"].usable, statuses["docker"].reason) == (True, None)
    assert statuses["docker"].version == client.version()["Version"]
