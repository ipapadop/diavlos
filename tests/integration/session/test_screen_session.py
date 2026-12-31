# SPDX-License-Identifier: Apache-2.0
"""Real GNU Screen sessions."""

import contextlib
import shlex
import uuid
from pathlib import Path

import pytest

from diavlos import Diavlos, Session, SessionFactory, SessionRegistry, SessionType
from diavlos.exceptions import SessionSetupError
from diavlos.session_root import session_root_path
from diavlos.transport import SSHTransport, Transport
from tests import waiting

from .. import support

pytestmark = [pytest.mark.integration, pytest.mark.screen]

TRANSPORTS = [
    pytest.param("local_screen_transport", marks=pytest.mark.local, id="local"),
    pytest.param("ssh_screen_transport", marks=pytest.mark.ssh, id="ssh"),
]


def _diavlos(transport: Transport, registry: SessionRegistry) -> Diavlos:
    host = transport.host if isinstance(transport, SSHTransport) else None
    return Diavlos(transport, SessionFactory(), registry, host)


async def _create(request: pytest.FixtureRequest, diavlos: Diavlos, workspace: str) -> Session:
    session = await diavlos.create_session(
        SessionType.SCREEN, session_name=f"diavlos-{uuid.uuid4().hex[:8]}", workspace=workspace
    )

    async def terminate() -> None:
        if diavlos.registry.get_session(session.handle_id) is not None:
            await diavlos.terminate_session(session.handle_id)

    support.add_finalizer(request, terminate)
    return session


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_create_exec_and_terminate(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = tmp_path / "work space"
    workspace.mkdir()
    diavlos = _diavlos(transport, isolated_registry)
    session = await _create(request, diavlos, str(workspace))

    assert (await session.exec_cmd("pwd", timeout=20)).stdout == f"{workspace}\n"
    assert (await session.exec_cmd("(exit 3)", timeout=20)).exit_code == 3
    await session.terminate()

    assert not Path(session_root_path(session.handle_id)).exists()
    assert isolated_registry.list_sessions(include_incomplete=True) == []


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_terminate_ends_the_jobs(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    """A job, and a background process of the shell that ignores the hangup, both end."""
    transport: Transport = request.getfixturevalue(transport_fixture)
    session = await _create(request, _diavlos(transport, isolated_registry), str(tmp_path))
    numbers = [f"9{uuid.uuid4().int % 10**8:08d}" for _ in range(2)]
    # The brackets keep the pattern from matching the shell that runs pgrep.
    patterns = [shlex.quote(f"[s]leep {number}") for number in numbers]

    async def running(pattern: str) -> bool:
        return bool((await transport.run(f"pgrep -f -- {pattern} || true")).strip())

    async def kill_leftovers() -> None:
        for pattern in patterns:
            with contextlib.suppress(Exception):
                await transport.run(f"pkill -KILL -f -- {pattern}")

    support.add_finalizer(request, kill_leftovers)
    await session.start_job(f"sleep {numbers[0]}")
    await session.exec_cmd(f"nohup sleep {numbers[1]} >/dev/null 2>&1 &", timeout=20)
    for pattern in patterns:
        await waiting.wait_until(lambda p=pattern: running(p), description="the sleep to start")

    await session.terminate()

    assert [await running(pattern) for pattern in patterns] == [False, False]


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_missing_workspace_fails(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    diavlos = _diavlos(transport, isolated_registry)

    with pytest.raises(SessionSetupError) as caught:
        await _create(request, diavlos, str(tmp_path / "absent"))

    assert (caught.value.failed_step, caught.value.cleanup_error) == ("runtime", None)
    assert isolated_registry.list_sessions(include_incomplete=True) == []


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_recovery_from_the_record(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    session = await _create(request, _diavlos(transport, isolated_registry), str(tmp_path))
    session.close()

    stored = SessionRegistry(isolated_registry.data)
    later = _diavlos(transport, stored)
    rebuilt = await later.get_session(session.handle_id)
    assert rebuilt is not None
    with rebuilt:
        assert (await rebuilt.exec_cmd("echo again", timeout=20)).stdout == "again\n"
    await later.terminate_session(session.handle_id)

    assert stored.list_sessions(include_incomplete=True) == []
    assert not Path(session_root_path(session.handle_id)).exists()
