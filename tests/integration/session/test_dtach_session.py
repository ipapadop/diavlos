# SPDX-License-Identifier: Apache-2.0
import asyncio
import contextlib
import dataclasses
import fcntl
import os
import pty
import select
import shlex
import stat
import struct
import subprocess
import sys
import termios
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from diavlos import Diavlos, JobStatus
from diavlos.exceptions import (
    SessionCleanupError,
    SessionExecutionError,
    SessionSetupError,
    SessionTimeoutError,
    TransportError,
)
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.runtime.dtach import DtachRuntime, DtachStartCommand
from diavlos.runtime.runtime import RuntimeStatus
from diavlos.session import DtachSession, SessionFactory
from diavlos.session_root import session_root_path
from diavlos.session_type import SessionType
from diavlos.transport import SSHTransport, Transport
from tests import waiting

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

    support.add_finalizer(request, cleanup)

    async def socket_exists() -> bool:
        return (
            await transport.run(f"test -S {shlex.quote(session.socket_path)} && printf yes")
            == "yes"
        )

    await waiting.wait_until(socket_exists, description="dtach socket creation")
    return session


_ATTACH = """
import asyncio, sys
from diavlos.transport import LocalTransport, SSHTransport
host, command = sys.argv[1:]
asyncio.run((SSHTransport(host) if host else LocalTransport()).interactive(command))
"""


def _attach_once(host: str | None, command: str, expected: bytes) -> bytes:
    """Attach from a new terminal of a fixed size, and detach once the output is there."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    caller = subprocess.Popen(
        [sys.executable, "-c", _ATTACH, host or "", command],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        env={**os.environ, "TERM": "xterm"},
    )
    os.close(slave)
    shown = b""
    try:
        deadline = time.monotonic() + 10
        while expected not in shown and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                shown += os.read(master, 65536)
        os.write(master, b"\x1c")
        # Read on, because a process on macOS ends only once its output is read.
        while caller.poll() is None and time.monotonic() < deadline + 10:
            if select.select([master], [], [], 0.1)[0]:
                with contextlib.suppress(OSError):
                    os.read(master, 65536)
        assert caller.poll() == 0
    finally:
        caller.kill()
        os.close(master)
        caller.wait()
    return shown


@pytest.mark.parametrize(
    "program",
    [
        pytest.param("trap 'echo DRAWN' WINCH; while :; do sleep 0.1; done", id="on-signal"),
        # Ignores the signal if the size is the same, but takes Ctrl+L.
        pytest.param("PS1=DRAWN exec bash --norc --noprofile -i </dev/tty", id="prompt"),
    ],
)
@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_every_attach_shows_the_screen(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    monkeypatch: pytest.MonkeyPatch,
    isolated_registry: SessionRegistry,
    program: str,
) -> None:
    """A second terminal of the same size shows what the program had drawn."""
    transport: Transport = request.getfixturevalue(transport_fixture)
    session = await _create(request, transport, isolated_registry, "/tmp")
    await session.run_cmd(program)
    interactive = AsyncMock()
    monkeypatch.setattr(transport, "interactive", interactive)
    await session.interactive_shell()
    command = interactive.call_args.args[0]

    for _ in range(2):
        shown = await asyncio.to_thread(_attach_once, session.host, command, b"DRAWN")
        assert b"DRAWN" in shown


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_dtach_lifecycle(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    host = transport.host if isinstance(transport, SSHTransport) else None
    token = uuid.uuid4().hex
    workspace = await support.make_directory(request, transport)
    result_path = f"{workspace}/result.txt"

    created = await _create(request, transport, isolated_registry, workspace)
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

    await waiting.wait_until(wrote_result, description="dtach command output")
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
        status = await rebuilt.runtime_status()
        return status is RuntimeStatus.ABSENT

    await waiting.wait_until(gone, description="dtach process termination")
    assert rebuilt.handle_id not in isolated_registry.list_sessions()
    with pytest.raises(TransportError):
        await transport.run(f"test -e {shlex.quote(session_root)}")


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
@pytest.mark.parametrize(
    ("call", "arguments", "error"),
    [
        ("exec_cmd", {"timeout": 1}, SessionTimeoutError),
        ("exec_cmd", {}, SessionExecutionError),
        ("run_cmd", {}, SessionExecutionError),
        ("start_job", {}, SessionExecutionError),
    ],
)
async def test_ended_session_takes_nothing(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    call: str,
    arguments: dict[str, float],
    error: type[Exception],
) -> None:
    """Its FIFO is still there, but no process may keep waiting for a reader on the host."""
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = await support.make_directory(request, transport)
    session = await _create(request, transport, isolated_registry, workspace)
    await transport.run(DtachRuntime._kill_command(session.socket_path))

    async with asyncio.timeout(20):
        with pytest.raises(error, match=r"take a line|took (a line|the command|job)"):
            await getattr(session, call)("true", **arguments)

    # Bracketed, so that the pattern doesn't match the shell that runs pgrep.
    pattern = shlex.quote(f"{session.fifo_path[:-4]}[f]ifo")

    async def nothing_waits() -> bool:
        return await transport.run(f"pgrep -f -- {pattern} || :") == ""

    await waiting.wait_until(nothing_waits, description="the end of the write", timeout=10)


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_exec_cmd(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = await support.make_directory(request, transport)
    session = await _create(request, transport, isolated_registry, workspace)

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


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_enter_workspace(
    request: pytest.FixtureRequest, transport_fixture: str, isolated_registry: SessionRegistry
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = await support.make_directory(request, transport)

    session = await _create(request, transport, isolated_registry, workspace, enter_workspace=True)

    assert (await session.exec_cmd("pwd", timeout=10)).stdout == f"{workspace}\n"
    # Only the dtach process matches, not a shell that ran `cd` in front of it.
    await _dtach_pid(transport, session.socket_path)
    await session.terminate()
    assert isolated_registry.list_sessions(include_incomplete=True) == []


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_enter_missing_workspace(
    request: pytest.FixtureRequest, transport_fixture: str, isolated_registry: SessionRegistry
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    missing = f"/tmp/diavlos-integration-{uuid.uuid4().hex}"

    with pytest.raises(SessionSetupError) as caught:
        await _create(request, transport, isolated_registry, missing, enter_workspace=True)

    assert caught.value.failed_step == "runtime"
    assert caught.value.cleanup_error is None
    assert isolated_registry.list_sessions(include_incomplete=True) == []
    assert caught.value.handle_id is not None
    root = session_root_path(caught.value.handle_id)
    with pytest.raises(TransportError):
        await transport.run(f"test -e {shlex.quote(str(root))}")


@pytest.mark.local
async def test_capture_output(
    request: pytest.FixtureRequest,
    local_dtach_transport: Transport,
    isolated_registry: SessionRegistry,
) -> None:
    transport = local_dtach_transport
    token = uuid.uuid4().hex
    workspace = await support.make_directory(request, transport)
    session = await _create(request, transport, isolated_registry, workspace, keep_log=True)
    directory = DtachRuntime.session_directory(session_root_path(session.handle_id))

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

    await waiting.wait_until(captured, description="dtach session output")

    await session.terminate()
    # The root, log included, is owned by the session, so none of it outlives it.
    assert not Path(session_root_path(session.handle_id)).exists()


@pytest.mark.local
async def test_old_record_spares_new_session(
    request: pytest.FixtureRequest,
    local_dtach_transport: Transport,
    isolated_registry: SessionRegistry,
) -> None:
    """An older record whose runtime vanished is released without touching a newer one."""
    transport = local_dtach_transport
    workspace = await support.make_directory(request, transport)
    older = await _create(request, transport, isolated_registry, workspace, keep_log=True)
    newer = await _create(request, transport, isolated_registry, workspace, keep_log=True)
    newer_directory = Path(DtachRuntime.session_directory(session_root_path(newer.handle_id)))
    assert DtachRuntime.session_directory(session_root_path(older.handle_id)) != newer_directory

    # The older runtime vanishes on its own; its record is released afterwards.
    await transport.run(DtachRuntime._kill_command(older.socket_path))

    async def older_gone() -> bool:
        return await older.runtime_status() is RuntimeStatus.ABSENT

    await waiting.wait_until(older_gone, description="older dtach process exit")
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
async def test_release_ignoring_sigterm(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stopped process cannot act on SIGTERM; release escalates and removes its files."""
    monkeypatch.setattr(DtachRuntime, "_stop_polls", 3)
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = await support.make_directory(request, transport)
    session = await _create(request, transport, isolated_registry, workspace)
    pid = await _dtach_pid(transport, session.socket_path)
    await transport.run(f"kill -STOP {pid}")

    await session.terminate()

    assert not await _is_running(transport, pid)
    assert session.handle_id not in isolated_registry.list_sessions(include_incomplete=True)
    with pytest.raises(TransportError):
        await transport.run(f"test -e {shlex.quote(str(session_root_path(session.handle_id)))}")


@pytest.mark.local
async def test_failed_kill_keeps_record(
    request: pytest.FixtureRequest,
    local_dtach_transport: Transport,
    isolated_registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no signal delivered, release fails and leaves the session for a retry."""
    transport = local_dtach_transport
    workspace = await support.make_directory(request, transport)
    session = await _create(request, transport, isolated_registry, workspace)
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


@pytest.mark.parametrize("shell", ["/bin/bash", "/bin/sh"])
@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_interrupt(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    shell: str,
) -> None:
    """An interrupt frees the shell, runs nothing after the command, and spares the jobs."""
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = await support.make_directory(request, transport)
    session = await _create(request, transport, isolated_registry, workspace, shell=shell)

    await support.check_interrupt(session, workspace, unwinds=shell == "/bin/bash")


@pytest.mark.local
@pytest.mark.parametrize("command", ["exit", "kill 0", "kill -INT 0", 'kill -9 "$$"'])
@pytest.mark.parametrize("shell", ["/bin/bash", "/bin/sh"])
async def test_the_end_of_the_shell_ends_the_session(
    request: pytest.FixtureRequest,
    local_dtach_transport: Transport,
    isolated_registry: SessionRegistry,
    shell: str,
    command: str,
) -> None:
    """A signal to the whole process group must not end what marks the end of the shell."""
    transport = local_dtach_transport
    workspace = await support.make_directory(request, transport)
    session = await _create(request, transport, isolated_registry, workspace, shell=shell)
    job = await session.start_job("sleep 60")
    await waiting.wait_for_status(job, JobStatus.RUNNING)

    await session.run_cmd(command)

    async def ended() -> bool:
        return await session.runtime_status() is RuntimeStatus.ABSENT

    await waiting.wait_until(ended, description="the end of the session", timeout=10)
    await session.terminate()


@pytest.mark.local
async def test_no_signal_without_the_subshell(
    request: pytest.FixtureRequest,
    local_dtach_transport: Transport,
    isolated_registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a session of an earlier version, an interrupt would run the rest of the command."""
    transport = local_dtach_transport
    workspace = await support.make_directory(request, transport)
    with monkeypatch.context() as patch:
        render = DtachStartCommand.render
        patch.setattr(
            DtachStartCommand, "render", lambda self: render(dataclasses.replace(self, ended=None))
        )
        session = await _create(request, transport, isolated_registry, workspace)
    started, release = Path(workspace, "started"), Path(workspace, "release")
    # Busy until the test has seen the interrupt fail, however slow the host is.
    program = (
        "import pathlib, time; print('up', flush=True); pathlib.Path('started').touch()\n"
        "while not pathlib.Path('release').exists(): time.sleep(0.05)"
    )
    command = f"cd {shlex.quote(str(workspace))} && python3 -c {shlex.quote(program)}; echo $?"
    running = asyncio.create_task(session.exec_cmd(command))
    try:
        await waiting.wait_until(started.exists, description="the start of the program", timeout=20)

        with pytest.raises(SessionTimeoutError, match="still busy"):
            await session.interrupt(timeout=1)
    finally:
        release.touch()

    assert (await running).stdout == "up\n0\n"
