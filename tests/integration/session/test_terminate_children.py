# SPDX-License-Identifier: Apache-2.0
"""What becomes of the processes a tmux, dtach, or screen session started, once it is terminated."""

import contextlib
import shlex
import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import docker
import pytest

from diavlos import Diavlos, JobStatus, SessionStatus
from diavlos.exceptions import SessionCleanupError, TransportError
from diavlos.mount import MountSpec
from diavlos.registry import SessionRegistry
from diavlos.runtime.dtach import DtachRuntime
from diavlos.runtime.process_sessions import ProcessSessions
from diavlos.session import SessionFactory
from diavlos.session.session import Session
from diavlos.session_type import SessionType
from diavlos.transport import SSHTransport, Transport
from tests import processes, waiting

from .. import support
from ..conftest import SSHFSEnvironment

pytestmark = pytest.mark.integration

BACKENDS = [
    pytest.param(
        kind,
        f"{place}_{kind.value}_transport",
        marks=[getattr(pytest.mark, "local" if place == "local" else "ssh"), mark],
        id=f"{kind.value}-{place}",
    )
    for kind, mark in (
        (SessionType.TMUX, pytest.mark.tmux),
        (SessionType.DTACH, pytest.mark.dtach),
        (SessionType.SCREEN, pytest.mark.screen),
    )
    for place in ("local", "ssh")
]

NOHUP = "nohup {} >/dev/null 2>&1 &"
IGNORES_HUP_AND_TERM = "sh -c 'trap \"\" HUP TERM; {}; :' >/dev/null 2>&1 &"
SETSID = f"{processes.SETSID} {{}} >/dev/null 2>&1 &"


class _Child:
    """A process a session started, told apart by its unique sleep duration."""

    def __init__(self, transport: Transport) -> None:
        self.transport = transport
        self.command = f"sleep 9{uuid.uuid4().int % 10**8:08d}"

    async def started(self) -> bool:
        """Return whether the process runs, and not only a program that is about to become it.

        Until Perl, in the place of `setsid`, has its own session, `terminate()` can find it.
        """
        return await self._matches(f"^[s]{self.command[1:]}")

    async def runs(self) -> bool:
        return await self._matches(f"[s]{self.command[1:]}")

    async def _matches(self, pattern: str) -> bool:
        output = await self.transport.run(f"pgrep -f -- {shlex.quote(pattern)} || true")
        return bool(output.strip())

    async def kill(self) -> None:
        with contextlib.suppress(Exception):
            await self.transport.run(f"pkill -KILL -f -- {shlex.quote(f'[s]{self.command[1:]}')}")


async def _start(
    request: pytest.FixtureRequest,
    kind: SessionType,
    transport: Transport,
    registry: SessionRegistry,
    line: str,
    *,
    exact: bool = True,
) -> tuple[Session, _Child]:
    host = transport.host if isinstance(transport, SSHTransport) else None
    named = kind in {SessionType.TMUX, SessionType.SCREEN}
    name = {"session_name": f"diavlos-{uuid.uuid4().hex[:8]}"} if named else {}
    session = await SessionFactory().create(
        kind, transport, registry, host=host, workspace="/tmp", **name
    )
    child = _Child(transport)

    async def cleanup() -> None:
        await child.kill()
        with contextlib.suppress(Exception):
            await session.terminate()

    support.add_finalizer(request, cleanup)
    await session.run_cmd(line.format(child.command))
    started = child.started if exact else child.runs
    await waiting.wait_until(started, description="the child process to start")
    return session, child


@pytest.mark.parametrize(("kind", "transport_fixture"), BACKENDS)
async def test_keep_children(
    request: pytest.FixtureRequest,
    kind: SessionType,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
) -> None:
    """Terminate without kill children leaves a process that ignores the hangup."""
    transport = request.getfixturevalue(transport_fixture)
    session, child = await _start(request, kind, transport, isolated_registry, NOHUP)

    await session.terminate(kill_children=False)

    assert await child.runs()


@pytest.mark.parametrize("line", [NOHUP, IGNORES_HUP_AND_TERM], ids=["nohup", "ignores-term"])
@pytest.mark.parametrize(("kind", "transport_fixture"), BACKENDS)
async def test_terminate_ignoring_hangup(
    request: pytest.FixtureRequest,
    kind: SessionType,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    line: str,
) -> None:
    transport = request.getfixturevalue(transport_fixture)
    session, child = await _start(request, kind, transport, isolated_registry, line)

    await session.terminate()

    assert not await child.runs()
    assert isolated_registry.get_session(session.handle_id) is None


class _LostConnection:
    """Fails the commands of a transport that hold a text, until it is restored."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, transport: Transport, text: str) -> None:
        self.lost = True
        run = transport.run

        async def failing(command: str) -> str:
            if self.lost and text in str(command):
                msg = "connection lost"
                raise TransportError(msg)
            return await run(command)

        monkeypatch.setattr(transport, "run", failing)


@pytest.mark.parametrize("text", ["child_end", "pgrep"], ids=["at-the-kill", "at-the-lookup"])
@pytest.mark.parametrize(("kind", "transport_fixture"), BACKENDS)
async def test_retry_kills_leftovers(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    kind: SessionType,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    text: str,
) -> None:
    """A retry stops the processes that a failed release left."""
    transport = request.getfixturevalue(transport_fixture)
    session, child = await _start(request, kind, transport, isolated_registry, NOHUP)
    connection = _LostConnection(monkeypatch, transport, text)
    with pytest.raises(SessionCleanupError):
        await session.terminate()
    connection.lost = False
    assert await child.runs()

    await Diavlos(transport, SessionFactory(), isolated_registry).terminate_session(
        session.handle_id
    )

    assert not await child.runs()
    assert isolated_registry.get_session(session.handle_id) is None


@pytest.mark.parametrize(("kind", "transport_fixture"), BACKENDS)
async def test_retry_can_keep_processes(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    kind: SessionType,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
) -> None:
    transport = request.getfixturevalue(transport_fixture)
    session, child = await _start(request, kind, transport, isolated_registry, NOHUP)
    connection = _LostConnection(monkeypatch, transport, "child_end")
    with pytest.raises(SessionCleanupError):
        await session.terminate()
    connection.lost = False

    await session.terminate(kill_children=False)

    assert await child.runs()


@pytest.mark.parametrize(("kind", "transport_fixture"), BACKENDS)
async def test_separate_session_is_spared(
    request: pytest.FixtureRequest,
    kind: SessionType,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
) -> None:
    """Nothing ties a `setsid` process to the terminal, so it cannot be found."""
    transport = request.getfixturevalue(transport_fixture)
    session, child = await _start(request, kind, transport, isolated_registry, SETSID)

    await session.terminate()

    assert await child.runs()


@pytest.mark.parametrize(("kind", "transport_fixture"), BACKENDS)
async def test_terminate_session_ignoring_hangup(
    request: pytest.FixtureRequest,
    kind: SessionType,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
) -> None:
    """Ending a session by its handle does what `terminate()` does by default."""
    transport = request.getfixturevalue(transport_fixture)
    session, child = await _start(request, kind, transport, isolated_registry, NOHUP)

    await Diavlos(transport, SessionFactory(), isolated_registry).terminate_session(
        session.handle_id
    )

    assert not await child.runs()


@pytest.mark.local
@pytest.mark.docker
async def test_the_commands_work_with_busybox(
    docker_client: docker.DockerClient, docker_image: str
) -> None:
    """BusyBox reports an option it does not support with the status that means "no match"."""
    container = docker_client.containers.run(
        docker_image, ["sleep", "60"], detach=True, init=True, auto_remove=True
    )

    def run(command: str) -> str:
        status, output = container.exec_run(["sh", "-c", command])
        if status:
            raise TransportError(output.decode())
        return output.decode()

    transport = MagicMock(spec=Transport)
    transport.run.side_effect = run
    root = {"path": "/tmp/diavlos-session-busybox", "state": "owned"}
    data = {"handle_id": "busybox", "session_root": root}
    socket = DtachRuntime.recorded_locator(data)
    child = "trap '' HUP TERM; while :; do sleep 1; done"
    try:
        # A script named dtach stands in for the program, with its child in its own session.
        script = f"setsid sh -c {shlex.quote(child)} & wait"
        run(f"printf '%s\\n' {shlex.quote(script)} > /tmp/dtach")
        container.exec_run(["sh", "/tmp/dtach", "-n", socket], detach=True)

        async def started() -> bool:
            return bool(await DtachRuntime.process_sessions(data, transport))

        await waiting.wait_until(started, description="the stand-in to start")
        [session_id] = await DtachRuntime.process_sessions(data, transport)
        assert run(f"pgrep -s {session_id}")

        seen = await ProcessSessions.seen_now(transport, [session_id])
        assert await seen.still_running(transport, "pgrep") == ([session_id], [])
        younger = seen._replace(seen_at=1)
        assert await younger.still_running(transport, "pgrep") == ([], [session_id])

        await DtachRuntime.kill_process_sessions(transport, [session_id], 1)

        assert run(f"pgrep -s {session_id} || true") == ""
    finally:
        container.remove(force=True)


@pytest.mark.local
@pytest.mark.tmux
@pytest.mark.sshfs
async def test_busy_mount_is_released(
    request: pytest.FixtureRequest,
    local_tmux_transport: Transport,
    sshfs_environment: SSHFSEnvironment,
    isolated_registry: SessionRegistry,
) -> None:
    transport = local_tmux_transport
    diavlos = Diavlos(transport, SessionFactory(), isolated_registry)
    target = f"/tmp/diavlos-sshfs-target-{uuid.uuid4().hex}"

    async def start() -> tuple[Session, _Child]:
        session = await diavlos.create_session(
            SessionType.TMUX,
            session_name=f"diavlos-{uuid.uuid4().hex}",
            workspace="/tmp",
            mounts=[MountSpec(sshfs_environment.source_path, target)],
            mount_config=sshfs_environment.config,
        )
        child = _Child(transport)

        async def cleanup() -> None:
            await child.kill()
            with contextlib.suppress(Exception):
                await diavlos.cleanup_session(session.handle_id)

        support.add_finalizer(request, cleanup)
        await session.run_cmd(f"cd {shlex.quote(target)}; {NOHUP.format(child.command)}")
        await waiting.wait_until(child.started, description="the child process to start")
        return session, child

    session, child = await start()
    with pytest.raises(SessionCleanupError):
        await session.terminate(kill_children=False)
    assert await child.runs()
    await child.kill()
    await diavlos.cleanup_session(session.handle_id)

    session, child = await start()
    await session.terminate()

    assert not await child.runs()
    assert not Path(target).exists()


async def _end_shell(diavlos: Diavlos, session: Session) -> None:
    """Kill the shell of a session, as a crash does."""
    await session.run_cmd('kill -9 "$$"')

    async def vanished() -> bool:
        return await diavlos.session_status(session.handle_id) is SessionStatus.VANISHED

    await waiting.wait_until(vanished, description="the end of the session")


@pytest.mark.parametrize("release", ["terminate", "reconcile", "keep"])
@pytest.mark.parametrize(("kind", "transport_fixture"), BACKENDS)
async def test_job_of_an_ended_session(
    request: pytest.FixtureRequest,
    kind: SessionType,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    release: str,
) -> None:
    """The files of a job that runs lead to the processes of the terminal."""
    transport = request.getfixturevalue(transport_fixture)
    session, child = await _start(request, kind, transport, isolated_registry, NOHUP)
    host = transport.host if isinstance(transport, SSHTransport) else None
    diavlos = Diavlos(transport, SessionFactory(), isolated_registry, host=host)
    job = await session.start_job("exec sleep 600")
    await waiting.wait_for_status(job, JobStatus.RUNNING)
    await _end_shell(diavlos, session)
    assert await child.runs()

    if release == "reconcile":
        report = await diavlos.reconcile()
        assert report.failed == {}
        assert report.released == [session.handle_id]
    else:
        await diavlos.terminate_session(session.handle_id, kill_children=release == "terminate")

    assert await child.runs() == (release == "keep")
    assert isolated_registry.get_session(session.handle_id) is None


@pytest.mark.parametrize(
    ("kind", "transport_fixture"), [backend for backend in BACKENDS if "local" in str(backend.id)]
)
async def test_leftover_of_an_ended_session(
    request: pytest.FixtureRequest,
    kind: SessionType,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
) -> None:
    """Without a job, only the environment of a process leads to it."""
    transport = request.getfixturevalue(transport_fixture)
    diavlos = Diavlos(transport, SessionFactory(), isolated_registry)
    # Python, because macOS hides the environment of the programs that it includes.
    python = f"{sys.executable} -c 'import time; time.sleep(600)' {{}} >/dev/null 2>&1 &"
    session, child = await _start(
        request, kind, transport, isolated_registry, f"nohup {python}", exact=False
    )
    await _end_shell(diavlos, session)
    assert await child.runs()

    await diavlos.terminate_session(session.handle_id)

    assert not await child.runs()


@pytest.mark.local
@pytest.mark.tmux
async def test_job_of_an_ended_window(
    request: pytest.FixtureRequest,
    local_tmux_transport: Transport,
    isolated_registry: SessionRegistry,
) -> None:
    """The window that still runs doesn't lead to the job, and must not hide it."""
    session, child = await _start(
        request, SessionType.TMUX, local_tmux_transport, isolated_registry, NOHUP
    )
    # As if the host hid the environment, so that only the files of the job lead to the terminal.
    record = isolated_registry.get_session(session.handle_id)
    assert record is not None
    terminal = record["data"]["terminal"] | {"seen_at": 1, "mark": "TMUX=*,0,0"}
    isolated_registry.update_session_data(session.handle_id, {"terminal": terminal})
    job = await session.start_job("exec sleep 600")
    await waiting.wait_for_status(job, JobStatus.RUNNING)
    target = shlex.quote(f"={session.runtime_data()['session_name']}:")
    await local_tmux_transport.run(f"tmux new-window -d -t {target}")
    await session.run_cmd('kill -9 "$$"')

    async def ended() -> bool:
        panes = await local_tmux_transport.run(f"tmux list-panes -s -t {target}")
        return len(panes.splitlines()) == 1

    await waiting.wait_until(ended, description="the end of the first window")
    assert await child.runs()

    await session.terminate()

    assert not await child.runs()
