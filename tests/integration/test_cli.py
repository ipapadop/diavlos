# SPDX-License-Identifier: Apache-2.0
import asyncio
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from diavlos import FileSessionRegistry, cli
from diavlos.transport import LocalTransport, SSHTransport, Transport
from tests import waiting
from tests.processes import is_running
from tests.unit.fakes import tmux_data

from . import support

pytestmark = [pytest.mark.integration, pytest.mark.local]


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("tmux", marks=pytest.mark.tmux),
        pytest.param("screen", marks=pytest.mark.screen),
        pytest.param("dtach", marks=pytest.mark.dtach),
        pytest.param("docker", marks=pytest.mark.docker),
    ],
)
async def test_exec_preserves_file_when_input_is_piped(
    request: pytest.FixtureRequest, backend: str, tmp_path: Path
) -> None:
    name = f"diavlos-{uuid.uuid4().hex[:16]}"
    if backend == "docker":
        request.getfixturevalue("docker_client")
        args = [request.getfixturevalue("docker_image"), "--name", name]
    else:
        request.getfixturevalue(f"local_{backend}_transport")
        args = ([name] if backend != "dtach" else []) + [str(tmp_path)]
    registry = tmp_path / "sessions.json"
    run = support.run_cli
    status, output, error = await run(registry, "create", backend, *args)
    assert status == 0, error
    handle = output.strip()
    target = f"/tmp/{name}-keep" if backend == "docker" else str(tmp_path / "keep")
    target = shlex.quote(target)
    try:
        assert (
            await run(registry, "exec", handle, f"printf important > {target}", input_data=b"")
        )[0] == 0
        status, output, error = await run(
            registry, "exec", handle, f"cat > {target}", input_data=b"new"
        )
        assert status == cli.FAILURE
        assert output == ""
        assert "standard input" in error
        assert "push" in error
        assert await run(registry, "exec", handle, f"cat {target}", input_data=b"") == (
            0,
            "important",
            "",
        )
    finally:
        await run(registry, "terminate", handle)


@pytest.mark.tmux
async def test_sessions_outlive_each_command(
    request: pytest.FixtureRequest,
    local_tmux_transport: LocalTransport,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every call loads the registry file again, as a separate process does."""
    names = [support.tmux_names(request, local_tmux_transport)[0] for _ in range(2)]

    async def run(*arguments: str) -> tuple[int, str]:
        # Each command starts an event loop of its own, which a thread lets it do here.
        status = await asyncio.to_thread(
            cli.main, ["--registry", str(tmp_path / "sessions.json"), *arguments]
        )
        return status, capsys.readouterr().out

    first, second = [
        (await run("create", "tmux", name, str(tmp_path)))[1].strip() for name in names
    ]

    assert await run("exec", first, "pwd; (exit 3)") == (3, f"{tmp_path}\n")
    assert json.loads((await run("inspect", first))[1])["status"] == "active"

    await local_tmux_transport.run(f"tmux kill-session -t ={names[1]}")
    assert await run("reconcile") == (0, f"{first}: active, kept\n{second}: vanished, released\n")

    assert await run("terminate", first) == (0, "")
    assert await run("list", "--json") == (0, "[]\n")


@pytest.mark.tmux
async def test_job_outlives_command(
    request: pytest.FixtureRequest, local_tmux_transport: LocalTransport, tmp_path: Path
) -> None:
    """Each command is a process of its own, as in a shell."""
    name = support.tmux_names(request, local_tmux_transport)[0]

    async def run(*arguments: str) -> tuple[int | None, str, str]:
        return await support.run_cli(tmp_path / "sessions.json", *arguments)

    handle = (await run("create", "tmux", name, str(tmp_path)))[1].strip()
    job = (await run("start", handle, "sleep 1; echo out; echo err >&2; exit 3"))[1].strip()

    assert [row["id"] for row in json.loads((await run("jobs", "--json", handle))[1])] == [job]
    assert await run("wait", "--timeout", "20", handle, job) == (3, "out\n", "err\n")
    assert await run("logs", handle, job) == (0, "out\n", "err\n")
    assert await run("remove-job", handle, job) == (0, "", "")
    assert await run("wait", handle, job) == (1, "", f"diavlos-cli: No job has the ID '{job}'\n")
    assert await run("terminate", handle) == (0, "", "")


@pytest.mark.parametrize(
    "transport_fixture",
    [
        pytest.param("local_tmux_transport", id="local"),
        pytest.param("ssh_tmux_transport", marks=pytest.mark.ssh, id="ssh"),
    ],
)
@pytest.mark.tmux
async def test_an_automatic_session(
    request: pytest.FixtureRequest, transport_fixture: str, tmp_path: Path
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = support.tmux_names(request, transport)[1]
    await transport.run(f"mkdir {workspace}")
    where = ["--host", transport.host] if isinstance(transport, SSHTransport) else []
    file = tmp_path / "sessions.json"

    status, output, error = await support.run_cli(file, "create", "auto", workspace, *where)
    assert (status, error) == (0, "Picked tmux\n")
    handle = output.strip()

    assert await support.run_cli(file, "exec", handle, "pwd") == (0, f"{workspace}\n", "")
    assert await support.run_cli(file, "terminate", handle) == (0, "", "")
    assert await support.run_cli(file, "list", "--json") == (0, "[]\n", "")


@pytest.mark.parametrize(
    "backend",
    [pytest.param("tmux", marks=pytest.mark.tmux), pytest.param("dtach", marks=pytest.mark.dtach)],
)
async def test_jobs_outlive_the_shell(
    request: pytest.FixtureRequest, backend: str, tmp_path: Path
) -> None:
    transport: LocalTransport = request.getfixturevalue(f"local_{backend}_transport")

    async def run(*arguments: str) -> tuple[int | None, str, str]:
        return await support.run_cli(tmp_path / "sessions.json", *arguments)

    names = [support.tmux_names(request, transport)[0]] if backend == "tmux" else []
    handle = (await run("create", backend, *names, str(tmp_path)))[1].strip()
    finished = (await run("start", handle, "echo finished-output"))[1].strip()
    running = (await run("start", handle, "sleep 60"))[1].strip()
    assert (await run("wait", "--timeout", "20", handle, finished))[0] == 0

    command = "set -e; echo building; ls /nonexistent"
    status, output, error = await run("exec", "--timeout", "30", handle, command)
    assert (status, output) == (1, "building\n")
    assert "/nonexistent" in error.splitlines()[0]
    assert "Session ended before reporting" in error

    assert await run("logs", handle, finished) == (0, "finished-output\n", "")
    assert await run("wait", handle, finished) == (0, "finished-output\n", "")
    rows = json.loads((await run("jobs", "--json", handle))[1])
    assert [(row["id"], row["status"]) for row in rows] == [
        (finished, "finished"),
        (running, "running"),
    ]
    assert await run("cancel", handle, running) == (0, "", "")
    assert json.loads((await run("jobs", "--json", handle))[1])[1]["status"] == "cancelled"

    async def vanished() -> bool:
        return [row["status"] for row in json.loads((await run("list", "--json"))[1])] == [
            "vanished"
        ]

    await waiting.wait_until(vanished, description="the end of the session", timeout=10)
    assert (await run("exec", handle, "true"))[0] == 1
    assert await run("logs", handle, finished) == (0, "finished-output\n", "")
    assert await run("remove-job", handle, finished) == (0, "", "")

    assert await run("terminate", handle) == (0, "", "")
    assert not Path(f"/tmp/diavlos-session-{handle}").exists()
    assert await run("list", "--json") == (0, "[]\n", "")


@pytest.mark.tmux
async def test_a_stalled_host_delays_only_its_own_sessions(
    request: pytest.FixtureRequest,
    local_tmux_transport: LocalTransport,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host accepts the connection of `ssh`, but never answers."""
    ssh = shutil.which("ssh")
    if ssh is None:
        pytest.skip("ssh integration unavailable: ssh executable not found")
    file = tmp_path / "sessions.json"
    name = support.tmux_names(request, local_tmux_transport)[0]
    near = (await support.run_cli(file, "create", "tmux", name, str(tmp_path)))[1].strip()

    connected = asyncio.Event()

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.set()
        while await reader.read(1024):
            pass
        writer.close()

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
        # A host cannot name a port, so the `ssh` that the command finds first adds it.
        wrapper = tmp_path / "bin" / "ssh"
        wrapper.parent.mkdir()
        port = server.sockets[0].getsockname()[1]
        wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(ssh)} -F /dev/null -p {port} "$@"\n')
        wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{wrapper.parent}:{os.environ['PATH']}")
        data = tmux_data("far", runtime={"session_name": "diavlos-far", "state": "owned"})
        FileSessionRegistry(file).set_session("far", {**data, "host": "nobody@127.0.0.1"}, "tmux")

        started = time.monotonic()
        stalled = asyncio.create_task(support.run_cli(file, "exec", "--timeout", "6", "far", ":"))
        await asyncio.wait_for(connected.wait(), 5)

        assert await support.run_cli(file, "exec", near, "echo hi") == (0, "hi\n", "")
        assert (await support.run_cli(file, "terminate", "far"))[0] == cli.FAILURE
        assert await support.run_cli(file, "terminate", near) == (0, "", "")
        assert not stalled.done()

        status, _, error = await stalled
        assert (status, "the command was not started" in error) == (cli.FAILURE, True)
        # `ssh` itself gives up only after `CONNECT_TIMEOUT_SECONDS`.
        assert time.monotonic() - started < cli.CONNECT_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("tmux", marks=pytest.mark.tmux),
        pytest.param("screen", marks=pytest.mark.screen),
        pytest.param("dtach", marks=pytest.mark.dtach),
        pytest.param("docker", marks=pytest.mark.docker),
    ],
)
async def test_session_is_ended_after_its_registry_is_lost(
    request: pytest.FixtureRequest, backend: str, tmp_path: Path
) -> None:
    name = f"diavlos-{uuid.uuid4().hex[:16]}"
    if backend == "docker":
        request.getfixturevalue("docker_client")
        args = [request.getfixturevalue("docker_image"), "--name", name]
    else:
        request.getfixturevalue(f"local_{backend}_transport")
        args = ([name] if backend != "dtach" else []) + [str(tmp_path)]
    registry, lost = tmp_path / "sessions.json", tmp_path / "other.json"
    run = support.run_cli
    status, output, error = await run(registry, "create", backend, *args)
    assert status == 0, error
    handle = output.strip()
    try:
        status, output, error = await run(registry, "start", handle, "sleep 300")
        assert status == 0, error
        status, output, error = await run(lost, "list", "--unrecorded", "--json")
        assert status == 0, error
        rows = {row["handle_id"]: row for row in json.loads(output)}
        assert rows[handle]["type"] == backend
        assert rows[handle]["status"] == "active"
        assert rows[handle]["name"] == (None if backend == "dtach" else name)

        status, output, error = await run(lost, "terminate", "--unrecorded", handle)
        assert status == 0, error
        assert not Path(f"/tmp/diavlos-session-{handle}").exists()
        _, output, _ = await run(lost, "list", "--unrecorded", "--json")
        assert handle not in output
    finally:
        # The record is still there, and its release does nothing if all is gone.
        status, _, error = await run(registry, "terminate", handle)
        assert status == 0, error


@pytest.mark.tmux
async def test_lost_session_without_its_first_pane_is_ended(
    local_tmux_transport: LocalTransport, tmp_path: Path
) -> None:
    """Another window keeps the tmux session, which then counts as vanished."""
    name = f"diavlos-{uuid.uuid4().hex[:16]}"
    registry, lost = tmp_path / "sessions.json", tmp_path / "other.json"
    run = support.run_cli
    status, output, error = await run(registry, "create", "tmux", name, str(tmp_path))
    assert status == 0, error
    handle = output.strip()
    try:
        await local_tmux_transport.run(f"tmux new-window -d -t '={name}:'")
        pane = await local_tmux_transport.run(f"tmux show-options -qv -t '={name}:' @diavlos-pane")
        await local_tmux_transport.run(f"tmux kill-pane -t '{pane.strip()}'")

        _, output, _ = await run(lost, "list", "--unrecorded", "--json")
        rows = {row["handle_id"]: row for row in json.loads(output)}
        assert (rows[handle]["type"], rows[handle]["status"]) == ("tmux", "vanished")

        status, _, error = await run(lost, "terminate", "--unrecorded", handle)
        assert status == 0, error
        assert name not in await local_tmux_transport.run("tmux list-sessions 2>/dev/null || true")
    finally:
        status, _, error = await run(registry, "terminate", handle)
        assert status == 0, error


@pytest.mark.tmux
async def test_lost_session_with_a_name_that_the_locale_cannot_show(
    local_tmux_transport: LocalTransport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LC_ALL", "C")
    name = f"naïve-{uuid.uuid4().hex[:16]}"
    registry, lost = tmp_path / "sessions.json", tmp_path / "other.json"
    status, output, error = await support.run_cli(registry, "create", "tmux", name, str(tmp_path))
    assert status == 0, error
    handle = output.strip()
    try:
        status, _, error = await support.run_cli(lost, "terminate", "--unrecorded", handle)
        assert status == 0, error
        listed = await local_tmux_transport.run("tmux -u list-sessions 2>/dev/null || true")
        assert name not in listed
    finally:
        status, _, error = await support.run_cli(registry, "terminate", handle)
        assert status == 0, error


@pytest.mark.tmux
async def test_jobs_are_ended_if_only_the_session_root_is_left(
    local_tmux_transport: LocalTransport, tmp_path: Path
) -> None:
    name = f"diavlos-{uuid.uuid4().hex[:16]}"
    registry, lost, pid = tmp_path / "sessions.json", tmp_path / "other.json", tmp_path / "pid"
    run = support.run_cli
    status, output, error = await run(registry, "create", "tmux", name, str(tmp_path))
    assert status == 0, error
    handle = output.strip()
    try:
        status, _, error = await run(
            registry, "start", handle, f"sleep 300 & echo $! > {pid}.new; mv {pid}.new {pid}; wait"
        )
        assert status == 0, error
        await waiting.wait_until(pid.exists, description="the start of the job", timeout=10)
        await local_tmux_transport.run(f"tmux kill-session -t '={name}'")
        assert is_running(int(pid.read_text()))

        status, _, error = await run(lost, "terminate", "--unrecorded", handle)
        assert status == 0, error
        assert not is_running(int(pid.read_text()))
    finally:
        status, _, error = await run(registry, "terminate", handle)
        assert status == 0, error


@pytest.mark.screen
async def test_lost_screen_session_with_a_quote_in_its_name_is_ended(
    local_screen_transport: LocalTransport, tmp_path: Path
) -> None:
    name = f"diavlos-{uuid.uuid4().hex[:16]}"
    registry, lost = tmp_path / "sessions.json", tmp_path / "other.json"
    run = support.run_cli
    status, output, error = await run(registry, "create", "screen", name, str(tmp_path))
    assert status == 0, error
    handle = output.strip()
    try:
        directory = f"/tmp/diavlos-session-{handle}/screen"
        await local_screen_transport.run(
            f'SCREENDIR={directory} screen -S {name} -X sessionname "bob\'s"'
        )
        status, _, error = await run(lost, "terminate", "--unrecorded", handle)
        assert status == 0, error
        assert not Path(directory).exists()
    finally:
        status, _, error = await run(registry, "terminate", handle)
        assert status == 0, error


@pytest.mark.dtach
@pytest.mark.usefixtures("local_dtach_transport")
async def test_lost_dtach_session_is_found_by_the_real_path_of_its_directory(
    tmp_path: Path,
) -> None:
    registry, lost = tmp_path / "sessions.json", tmp_path / "other.json"
    run = support.run_cli
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="dv-") as name:
        real, link = Path(name, "r"), Path(name, "l")
        real.mkdir(mode=0o700)
        link.symlink_to(real)
        status, output, error = await run(
            registry, "create", "dtach", "--session-root-parent", str(link), str(tmp_path)
        )
        assert status == 0, error
        handle = output.strip()
        try:
            options = ("--unrecorded", "--session-root-parent", str(real))
            _, output, _ = await run(lost, "list", "--json", *options)
            rows = {row["handle_id"]: row for row in json.loads(output)}
            assert rows[handle]["status"] == "active"
            status, _, error = await run(lost, "terminate", *options, handle)
            assert status == 0, error
            found = subprocess.run(
                ["pgrep", "-f", f"diavlos-session-{handle}/"], check=False, capture_output=True
            )
            assert found.returncode == 1
            assert list(real.iterdir()) == []
        finally:
            status, _, error = await run(registry, "terminate", handle)
            assert status == 0, error
