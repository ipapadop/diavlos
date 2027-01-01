# SPDX-License-Identifier: Apache-2.0
"""Jobs in real sessions of each type."""

import asyncio
import json
import shlex
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

import docker.types
import pytest

from diavlos import (
    ContainerOptions,
    Diavlos,
    Job,
    JobStatus,
    Session,
    SessionFactory,
    SessionRegistry,
    SessionStatus,
    SessionType,
)
from diavlos.exceptions import SessionExecutionError
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.session.job_files import write_job_command
from diavlos.transport import SSHTransport, Transport
from tests import processes, waiting

from .. import support

pytestmark = [pytest.mark.integration]

LOCAL_TMUX = pytest.param(
    "tmux", "local_tmux_transport", marks=[pytest.mark.local, pytest.mark.tmux]
)
LOCAL_DTACH = pytest.param(
    "dtach", "local_dtach_transport", marks=[pytest.mark.local, pytest.mark.dtach]
)
LOCAL_DOCKER = pytest.param(
    "docker", "local_transport", marks=[pytest.mark.local, pytest.mark.docker]
)
LOCAL_SCREEN = pytest.param(
    "screen", "local_screen_transport", marks=[pytest.mark.local, pytest.mark.screen]
)
SSH_TMUX = pytest.param("tmux", "ssh_tmux_transport", marks=[pytest.mark.ssh, pytest.mark.tmux])
SSH_DOCKER = pytest.param("docker", "ssh_transport", marks=[pytest.mark.ssh, pytest.mark.docker])

SHELL_BACKENDS = [LOCAL_TMUX, LOCAL_DTACH]
LOCAL_BACKENDS = [*SHELL_BACKENDS, LOCAL_DOCKER]


async def _create(
    request: pytest.FixtureRequest,
    backend: str,
    transport_fixture: str,
    workspace: Path,
    **overrides: Any,
) -> tuple[Diavlos, Session]:
    transport: Transport = request.getfixturevalue(transport_fixture)
    host = transport.host if isinstance(transport, SSHTransport) else None
    diavlos = Diavlos(transport, SessionFactory(), SessionRegistry(), host)
    if backend == "docker":
        request.getfixturevalue("docker_client" if host is None else "ssh_docker_client")
        options = {"image": request.getfixturevalue("docker_image"), "stop_timeout": 0}
    elif backend in {"tmux", "screen"}:
        options = {"session_name": f"diavlos-{uuid.uuid4().hex[:8]}", "workspace": str(workspace)}
    else:
        options = {"workspace": str(workspace)}
    session = await diavlos.create_session(SessionType(backend), **options, **overrides)

    async def terminate() -> None:
        if diavlos.registry.get_session(session.handle_id) is not None:
            await diavlos.terminate_session(session.handle_id)

    support.add_finalizer(request, terminate)
    return diavlos, session


@pytest.mark.parametrize(("backend", "transport_fixture"), [*LOCAL_BACKENDS, SSH_TMUX, SSH_DOCKER])
async def test_job_is_read_from_a_rebuilt_session(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    diavlos, session = await _create(request, backend, transport_fixture, tmp_path)
    job = await session.start_job(
        'echo "$PWD $A"; echo é >&2; sleep 1; exit 3', cwd="/usr", env={"A": "it's"}
    )
    session.close()

    stored = SessionRegistry(json.loads(json.dumps(diavlos.registry.data)))
    later = Diavlos(diavlos.transport, SessionFactory(), stored, diavlos.host)
    rebuilt = await later.get_session(session.handle_id)
    assert rebuilt is not None
    with rebuilt:
        found = await rebuilt.get_job(job.id)
        assert found is not None
        result = await found.wait(timeout=20)
        assert (result.exit_code, result.stdout, result.stderr) == (3, "/usr it's\n", "é\n")
        assert await found.wait() == result
        assert [listed.id for listed in await rebuilt.list_jobs()] == [job.id]
        await found.remove()
        assert await rebuilt.get_job(job.id) is None


@pytest.mark.parametrize(("backend", "transport_fixture"), [*LOCAL_BACKENDS, SSH_TMUX, SSH_DOCKER])
async def test_limited_output(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    """A command and a job report the end of a long output in the same way."""
    _, session = await _create(request, backend, transport_fixture, tmp_path)
    command = "seq 1 200000; printf 'aé' >&2; (exit 3)"
    size = len("".join(f"{number}\n" for number in range(1, 200_001)))

    executed = await session.exec_cmd(command, timeout=20, max_output_bytes=8)
    job = await session.start_job(command)
    waited = await job.wait(timeout=20, max_output_bytes=8)
    tail = [part async for part in job.stream(follow=False, tail_bytes=1)]

    for result in (executed, waited):
        assert (result.exit_code, result.stdout, result.stderr) == (3, "\n200000\n", "aé")
        assert (result.stdout_size, result.stderr_size, result.truncated) == (size, 3, True)
    assert [(part.stream, part.text) for part in tail] == [("stdout", "\n")]
    everything = await session.exec_cmd(command, timeout=20)
    assert (len(everything.stdout), everything.truncated) == (size, False)


@pytest.mark.parametrize(("backend", "transport_fixture"), LOCAL_BACKENDS)
async def test_session_stays_free(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    _, session = await _create(request, backend, transport_fixture, tmp_path)
    job = await session.start_job("sleep 30")

    assert (await session.exec_cmd("echo hi", timeout=5)).stdout == "hi\n"
    await waiting.wait_for_status(job, JobStatus.RUNNING)


@pytest.mark.parametrize(("backend", "transport_fixture"), LOCAL_BACKENDS)
async def test_exit_leaves_the_session_alive(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    _, session = await _create(request, backend, transport_fixture, tmp_path)

    assert (await (await session.start_job("exit 5")).wait(timeout=10)).exit_code == 5
    assert (await (await session.start_job("exec false")).wait(timeout=10)).exit_code == 1

    assert (await session.exec_cmd("echo hi", timeout=5)).ok


@pytest.mark.parametrize(("backend", "transport_fixture"), SHELL_BACKENDS)
async def test_pending_then_cancelled_never_runs(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    _, session = await _create(request, backend, transport_fixture, tmp_path)
    await session.run_cmd("sleep 2")
    job = await session.start_job(f"touch {tmp_path}/ran")
    assert await job.status() is JobStatus.PENDING

    await job.cancel()

    assert (await session.exec_cmd("true", timeout=10)).ok
    await asyncio.sleep(0.5)
    assert await job.status() is JobStatus.CANCELLED
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize(("backend", "transport_fixture"), LOCAL_BACKENDS)
async def test_cancel_leaves_the_session_alive(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    _, session = await _create(request, backend, transport_fixture, tmp_path)
    job = await session.start_job("echo kept; sleep 30 | cat")
    await waiting.wait_for_status(job, JobStatus.RUNNING)
    await asyncio.sleep(0.3)

    await job.cancel()

    assert await job.status() is JobStatus.CANCELLED
    assert "".join([chunk.text async for chunk in job.stream()]) == "kept\n"
    assert (await session.exec_cmd("echo hi", timeout=5)).stdout == "hi\n"


@pytest.mark.local
@pytest.mark.dtach
async def test_cancel_spares_shell_in_group(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """The shell gets no job control from the pipe that a dtach session feeds it through."""
    support.require_local_commands(("dash",), "dash integration")
    dash = shutil.which("dash")
    _, session = await _create(request, "dtach", "local_dtach_transport", tmp_path, shell=dash)
    job = await session.start_job("sleep 30")
    await waiting.wait_for_status(job, JobStatus.RUNNING)

    with pytest.raises(SessionExecutionError, match="process group"):
        await job.cancel()

    assert await job.status() is JobStatus.RUNNING
    assert (await session.exec_cmd("echo hi", timeout=5)).stdout == "hi\n"


@pytest.mark.parametrize(("backend", "transport_fixture"), LOCAL_BACKENDS)
async def test_cancel_ends_what_timeout_runs(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    """`timeout` moves to a process group of its own."""
    _, session = await _create(request, backend, transport_fixture, tmp_path)
    beat = "/tmp/beat" if backend == "docker" else str(tmp_path / "beat")
    own_group = "timeout 60" if backend == "docker" else processes.OWN_GROUP
    job = await session.start_job(
        f"{own_group} sh -c 'while :; do echo x >>{beat}; sleep 0.1; done'"
    )

    async def beats() -> int:
        return int((await session.exec_cmd(f"cat {beat} 2>/dev/null | wc -l", timeout=5)).stdout)

    async def started() -> bool:
        return await beats() > 0

    await waiting.wait_until(started, description="the command under timeout")
    await job.cancel()

    after = await beats()
    await asyncio.sleep(0.5)
    assert await beats() == after
    assert await job.status() is JobStatus.CANCELLED


@pytest.mark.local
@pytest.mark.docker
async def test_full_disk(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    small_tmp = ContainerOptions(extra={"tmpfs": {"/tmp": "size=256k"}})
    _, session = await _create(request, "docker", "local_transport", tmp_path, options=small_tmp)
    job = await session.start_job("echo first; cat /dev/zero")
    await waiting.wait_for_status(job, JobStatus.LOST)

    with pytest.raises(SessionExecutionError, match="without an exit code"):
        await job.wait()
    first = await anext(job.stream())
    assert first.text.startswith("first\n")

    await job.remove()
    assert (await (await session.start_job("exit 3")).wait(timeout=10)).exit_code == 3


@pytest.mark.local
@pytest.mark.docker
async def test_host_hides_its_uptime(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """Android lets no app read `/proc/uptime`, and a stop timeout must still hold."""
    hidden = ContainerOptions(
        extra={"mounts": [docker.types.Mount("/proc/uptime", "/dev/null", type="bind")]}
    )
    _, session = await _create(request, "docker", "local_transport", tmp_path, options=hidden)
    assert (await session.exec_cmd("cat /proc/uptime")).check().stdout == ""
    stubborn = "trap '' TERM; echo ready; while :; do sleep 0.1; done"

    job = await session.start_job(stubborn)
    assert (await anext(job.stream())).text == "ready\n"
    started = time.monotonic()
    await job.cancel()
    assert await job.status() is JobStatus.CANCELLED
    assert 2 <= time.monotonic() - started < 10

    leader = (
        await session.exec_cmd(
            f"setsid sh -c {shlex.quote('echo $$ >/tmp/leader; ' + stubborn)} >/dev/null 2>&1 & "
            "until [ -s /tmp/leader ]; do sleep 0.1; done; cat /tmp/leader"
        )
    ).stdout.strip()
    started = time.monotonic()
    await TmuxRuntime.kill_process_sessions(session._job_host(), [int(leader)], 1)
    assert 1 <= time.monotonic() - started < 10
    state = f"sed 's/.*) //; s/ .*//' /proc/{leader}/stat 2>/dev/null"
    assert (await session.exec_cmd(state)).stdout.strip() in {"", "Z"}


@pytest.mark.local
@pytest.mark.docker
async def test_never_started_job_is_lost(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """The process of the caller can end after it wrote a job. Nothing starts it later."""
    _, session = await _create(request, "docker", "local_transport", tmp_path)
    host = session._job_host()
    job = Job(host, uuid.uuid4().hex, "true")
    await host.run(write_job_command(job.paths, job.command, None, None))
    assert await job.status() is JobStatus.PENDING

    await host.run(f"touch -t 202001010000 {job.paths.script}")

    assert await job.status() is JobStatus.LOST
    await job.remove()


@pytest.mark.parametrize(("backend", "transport_fixture"), SHELL_BACKENDS)
async def test_terminate_kills_the_job(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    _, session = await _create(request, backend, transport_fixture, tmp_path)
    child = tmp_path / "child"
    await session.start_job(f"sleep 30 & echo $! > {child}; wait")
    await waiting.wait_until(
        lambda: child.exists() and bool(child.read_text()), description="the child"
    )

    await session.terminate()

    assert not processes.is_running(int(child.read_text()))
    assert not Path(f"/tmp/diavlos-session-{session.handle_id}").exists()


@pytest.mark.parametrize("release", ["terminate", "reconcile"])
@pytest.mark.parametrize(("backend", "transport_fixture"), [LOCAL_DTACH, LOCAL_SCREEN])
async def test_release_after_the_shell_ended(
    request: pytest.FixtureRequest,
    backend: str,
    transport_fixture: str,
    tmp_path: Path,
    release: str,
) -> None:
    """The job keeps the dtach or screen process, so a release still finds both."""
    diavlos, session = await _create(request, backend, transport_fixture, tmp_path)
    seconds = 10**6 + uuid.uuid4().int % 10**6  # names the process of this test
    job = await session.start_job(f"exec sleep {seconds}")
    await waiting.wait_for_status(job, JobStatus.RUNNING)

    with pytest.raises(SessionExecutionError, match="Session ended before reporting") as caught:
        await session.exec_cmd("echo partial; exit", timeout=30)
    assert caught.value.stdout == "partial\n"

    assert await diavlos.session_status(session.handle_id) is SessionStatus.VANISHED
    with pytest.raises(SessionExecutionError, match="Session ended before"):
        await session.exec_cmd("true", timeout=30)
    assert await job.status() is JobStatus.RUNNING
    # screen gives up a window about 10 seconds after its shell has ended, so it may be gone.
    if backend == "dtach":
        expected = {2}
        runtime = f"[d]tach -n .*{session.handle_id}"
    else:
        expected = {1, 2}
        runtime = f"SCREE[N] -S {session.runtime_data()['session_name']} "
    processes_left = f"pgrep -f -- '{runtime}|[s]leep {seconds}' || :"
    assert len((await diavlos.transport.run(processes_left)).split()) in expected

    if release == "terminate":
        await diavlos.terminate_session(session.handle_id)
    else:
        assert (await diavlos.reconcile()).released == [session.handle_id]

    assert await diavlos.transport.run(processes_left) == ""
    assert not Path(session.session_root).exists()


@pytest.mark.parametrize(
    ("backend", "transport_fixture"), [*SHELL_BACKENDS, LOCAL_SCREEN, SSH_TMUX]
)
async def test_a_pending_job_is_lost_with_the_shell(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    diavlos, session = await _create(request, backend, transport_fixture, tmp_path)
    await session.run_cmd("sleep 1; exit")
    job = await session.start_job("true")
    assert await diavlos.get_ended_session(session.handle_id) is None

    async def ended() -> bool:
        return await diavlos.get_ended_session(session.handle_id) is not None

    await waiting.wait_until(ended, description="the end of the session", timeout=10)

    assert await diavlos.get_session(session.handle_id) is None
    left = await diavlos.get_ended_session(session.handle_id)
    assert left is not None
    found = await left.get_job(job.id)
    assert found is not None
    assert await found.status() is JobStatus.LOST


@pytest.mark.parametrize(("backend", "transport_fixture"), SHELL_BACKENDS)
async def test_job_inherits_cd_and_exports(
    request: pytest.FixtureRequest, backend: str, transport_fixture: str, tmp_path: Path
) -> None:
    _, session = await _create(request, backend, transport_fixture, tmp_path)
    await session.exec_cmd("cd /usr; export A=inherited", timeout=10)

    job = await session.start_job('echo "$PWD $A"; cd /; export A=changed')

    assert (await job.wait(timeout=10)).stdout == "/usr inherited\n"
    assert (await session.exec_cmd('echo "$PWD $A"', timeout=5)).stdout == "/usr inherited\n"
