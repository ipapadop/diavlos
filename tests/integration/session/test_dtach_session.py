# SPDX-License-Identifier: MIT
import asyncio
import contextlib
import shlex
import stat
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest

from diavlos import Diavlos
from diavlos.exceptions import (
    SessionCleanupError,
    SessionExecutionError,
    SessionTimeoutError,
    TransportError,
)
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.runtime.dtach import DtachRuntime
from diavlos.runtime.runtime import RuntimeStatus
from diavlos.session import DtachSession, SessionFactory
from diavlos.session_root import session_root_path
from diavlos.session_type import SessionType
from diavlos.transport import SSHTransport, Transport

from .. import support

pytestmark = [pytest.mark.integration, pytest.mark.dtach]

TRANSPORTS = [
    pytest.param("local_dtach_transport", marks=pytest.mark.local, id="local"),
    pytest.param("ssh_dtach_transport", marks=pytest.mark.ssh, id="ssh"),
]


async def _create(
    request: pytest.FixtureRequest,
    transport: Transport,
    registry: SessionRegistry,
    wait_until: Callable[..., None],
    workspace: str,
    **kwargs: object,
) -> DtachSession:
    """Create a dtach session, wait for its socket, and clean up what it leaves behind."""
    host = transport.host if isinstance(transport, SSHTransport) else None
    session = await SessionFactory().create(
        SessionType.DTACH, transport, registry, host=host, workspace=workspace, **kwargs
    )
    assert isinstance(session, DtachSession)
    handle_id = session.handle_id

    async def cleanup() -> None:
        # Only this session's process and its own session root, which holds no mount.
        with contextlib.suppress(Exception):
            await transport.run(DtachRuntime._kill_command(session.socket_path))
        with contextlib.suppress(Exception):
            session_root = session_root_path(handle_id)
            await transport.run(f"rm -rf -- {shlex.quote(str(session_root))}")
        with contextlib.suppress(Exception):
            registry.delete_session(handle_id)

    support.add_finalizer(request, cleanup)

    async def socket_exists() -> bool:
        return (
            await transport.run(f"test -S {shlex.quote(session.socket_path)} && printf yes")
            == "yes"
        )

    await wait_until(socket_exists, description="dtach socket creation")
    return session


async def _workspace(request: pytest.FixtureRequest, transport: Transport) -> str:
    workspace = f"/tmp/diavlos-integration-{uuid.uuid4().hex}"
    await transport.run(f"mkdir -p -- {shlex.quote(workspace)}")

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf -- {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    return workspace


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_dtach_lifecycle(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    host = transport.host if isinstance(transport, SSHTransport) else None
    token = uuid.uuid4().hex
    workspace = await _workspace(request, transport)
    result_path = f"{workspace}/result.txt"

    created = await _create(request, transport, isolated_registry, wait_until, workspace)
    session_root = str(session_root_path(created.handle_id))
    assert created.socket_path == f"{session_root}/dtach/socket"
    quoted_root = shlex.quote(session_root)
    assert (
        await transport.run(f'find {quoted_root} -prune -type d -user "$(id -u)" -perm 700')
    ).strip() == session_root
    assert created.handle_id in isolated_registry.list_sessions()

    await created.run_cmd(f"printf {token} > {result_path}")

    async def wrote_result() -> bool:
        return await transport.run(f"test -f {shlex.quote(result_path)} && printf yes") == "yes"

    await wait_until(wrote_result, description="dtach command output")
    assert await transport.run(f"cat {shlex.quote(result_path)}") == token

    stored = isolated_registry.get_session(created.handle_id)
    assert stored is not None
    assert stored["data"]["host"] == host
    rebuilt = await SessionFactory().rebuild(
        stored["type"], stored["data"], transport, isolated_registry
    )
    assert isinstance(rebuilt, DtachSession)
    assert rebuilt.socket_path == created.socket_path
    assert rebuilt.host == host

    await rebuilt.terminate()

    async def gone() -> bool:
        status = await rebuilt.record_runtime_status(rebuilt.runtime_data(), transport)
        return status is RuntimeStatus.ABSENT

    await wait_until(gone, description="dtach process termination")
    assert rebuilt.handle_id not in isolated_registry.list_sessions()
    with pytest.raises(TransportError):
        await transport.run(f"test -e {shlex.quote(session_root)}")


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
@pytest.mark.parametrize(
    ("timeout", "error"), [(1, SessionTimeoutError), (None, SessionExecutionError)]
)
async def test_exec_cmd_in_ended_session(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
    timeout: float | None,
    error: type[Exception],
) -> None:
    """Its FIFO is still there, and opening it waits for a reader that never comes."""
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = await _workspace(request, transport)
    session = await _create(request, transport, isolated_registry, wait_until, workspace)
    await transport.run(DtachRuntime._kill_command(session.socket_path))

    async with asyncio.timeout(20):
        with pytest.raises(error, match=r"take the command|took the command"):
            await session.exec_cmd("true", timeout=timeout)

    if isinstance(transport, SSHTransport):
        # The write still waits on the host, where only a reader ends it.
        await transport.run(f"timeout 5 cat -- {shlex.quote(session.fifo_path)} >/dev/null")


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_dtach_exec_cmd_against_a_real_session(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = await _workspace(request, transport)
    session = await _create(request, transport, isolated_registry, wait_until, workspace)

    # `exit` in a sourced command would end the session's shell, as typing it would, so a
    # subshell is how a test asks for a specific non-zero status.
    result = await session.exec_cmd("printf out; printf err >&2; (exit 3)")
    assert (result.exit_code, result.stdout, result.stderr) == (3, "out", "err")

    await session.exec_cmd(f"cd {shlex.quote(workspace)}")
    assert (await session.exec_cmd("pwd")).stdout.strip() == workspace

    # A directory or environment of its own is the command's alone, and so is its `exit`.
    scoped = await session.exec_cmd('pwd; echo "$A"; exit 3', cwd="/", env={"A": "it's $HOME"})
    assert (scoped.exit_code, scoped.stdout) == (3, "/\nit's $HOME\n")
    assert (await session.exec_cmd('pwd; echo "${A-unset}"')).stdout == f"{workspace}\nunset\n"
    missing = await session.exec_cmd("echo ran", cwd=f"{workspace}/missing")
    assert (missing.ok, missing.stdout) == (False, "")

    # A command that asks for input gets none, so it can't take the next command as its answer.
    prompt = await session.exec_cmd('read answer; echo "[$answer]"', timeout=10)
    assert prompt.stdout == "[]\n"
    assert (await session.exec_cmd("echo next", timeout=10)).stdout == "next\n"

    with pytest.raises(SessionTimeoutError):
        await session.exec_cmd("sleep 30", timeout=0.5)

    await session.terminate()
    with pytest.raises(TransportError):
        await transport.run(f"test -e {shlex.quote(str(session_root_path(session.handle_id)))}")


@pytest.mark.local
async def test_dtach_capture_output_against_a_real_session(
    request: pytest.FixtureRequest,
    local_dtach_transport: Transport,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
) -> None:
    transport = local_dtach_transport
    token = uuid.uuid4().hex
    workspace = await _workspace(request, transport)
    session = await _create(
        request, transport, isolated_registry, wait_until, workspace, keep_log=True
    )
    directory = DtachRuntime.session_directory(session.handle_id)

    for path, mode in (
        (session_root_path(session.handle_id), 0o700),
        (directory, 0o700),
        (directory / "fifo", 0o600),
        (directory / "log", 0o600),
    ):
        assert stat.S_IMODE(Path(path).stat().st_mode) == mode, path

    await session.run_cmd(f"printf 'captured-{token}\\n'")

    async def captured() -> bool:
        return f"captured-{token}" in await session.capture_output()

    await wait_until(captured, description="dtach session output")

    await session.terminate()
    # The root, log included, is owned by the session, so none of it outlives it.
    assert not Path(session_root_path(session.handle_id)).exists()


@pytest.mark.local
async def test_releasing_an_older_dtach_record_leaves_a_newer_session_running(
    request: pytest.FixtureRequest,
    local_dtach_transport: Transport,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
) -> None:
    """An older record whose runtime vanished is released without touching a newer one."""
    transport = local_dtach_transport
    workspace = await _workspace(request, transport)
    older = await _create(
        request, transport, isolated_registry, wait_until, workspace, keep_log=True
    )
    newer = await _create(
        request, transport, isolated_registry, wait_until, workspace, keep_log=True
    )
    newer_directory = Path(DtachRuntime.session_directory(newer.handle_id))
    assert DtachRuntime.session_directory(older.handle_id) != newer_directory

    # The older runtime vanishes on its own; its record is released afterwards.
    await transport.run(DtachRuntime._kill_command(older.socket_path))

    async def older_gone() -> bool:
        return await older.runtime_status() is RuntimeStatus.ABSENT

    await wait_until(older_gone, description="older dtach process exit")
    await older.terminate()

    assert isolated_registry.get_session(older.handle_id) is None
    assert not Path(session_root_path(older.handle_id)).exists()
    assert await newer.runtime_status() is RuntimeStatus.PRESENT
    assert sorted(path.name for path in newer_directory.iterdir()) == ["fifo", "log", "socket"]
    assert (await newer.exec_cmd("printf alive")).stdout == "alive"

    await newer.terminate()
    assert not newer_directory.exists()


async def _dtach_pid(transport: Transport, socket: str) -> str:
    """Return the PID of the one dtach process serving a socket."""
    pattern = shlex.quote(DtachRuntime._process_pattern(socket))
    [pid] = (await transport.run(f"pgrep -f -- {pattern}")).split()
    return pid


async def _is_running(transport: Transport, pid: str) -> bool:
    """Return whether a process exists and has not exited, so a zombie counts as gone."""
    state = (await transport.run(f"ps -o stat= -p {pid}; true")).strip()
    return state != "" and not state.startswith("Z")


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_a_dtach_process_that_does_not_heed_sigterm_is_released(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stopped process cannot act on SIGTERM; release escalates and removes its files."""
    monkeypatch.setattr(DtachRuntime, "_stop_polls", 3)
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = await _workspace(request, transport)
    session = await _create(request, transport, isolated_registry, wait_until, workspace)
    pid = await _dtach_pid(transport, session.socket_path)
    await transport.run(f"kill -STOP {pid}")

    await session.terminate()

    assert not await _is_running(transport, pid)
    assert session.handle_id not in isolated_registry.list_sessions(include_incomplete=True)
    with pytest.raises(TransportError):
        await transport.run(f"test -e {shlex.quote(str(session_root_path(session.handle_id)))}")


@pytest.mark.local
async def test_a_dtach_process_that_outlives_release_keeps_its_files_and_record(
    request: pytest.FixtureRequest,
    local_dtach_transport: Transport,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no signal delivered, release fails and leaves the session for a retry."""
    transport = local_dtach_transport
    workspace = await _workspace(request, transport)
    session = await _create(request, transport, isolated_registry, wait_until, workspace)
    pid = await _dtach_pid(transport, session.socket_path)
    monkeypatch.setattr(DtachRuntime, "signal_command", lambda *_: "true")
    monkeypatch.setattr(DtachRuntime, "_stop_polls", 3)

    with pytest.raises(SessionCleanupError):
        await session.terminate()

    assert await _is_running(transport, pid)
    assert Path(session.socket_path).is_socket()
    assert Path(session.fifo_path).is_fifo()
    record = isolated_registry.get_session(session.handle_id)
    assert record is not None
    assert record["state"] == SessionRecordState.CLEANUP_PENDING

    monkeypatch.undo()
    await Diavlos(transport, SessionFactory(), isolated_registry).cleanup_session(session.handle_id)

    assert not await _is_running(transport, pid)
    assert isolated_registry.get_session(session.handle_id) is None
    assert not Path(session_root_path(session.handle_id)).exists()
