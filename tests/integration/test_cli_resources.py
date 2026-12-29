# SPDX-License-Identifier: Apache-2.0
"""File copies and forwards of `diavlos-cli`, where each command is a process of its own."""

import json
import shlex
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeAlias

import pytest

from tests import waiting
from tests.integration import support
from tests.integration.conftest import SSHFSEnvironment

pytestmark = pytest.mark.integration

Run: TypeAlias = Callable[..., Awaitable[str]]

TMUX_SSH = pytest.param("tmux", "ssh_tmux_transport", marks=[pytest.mark.tmux, pytest.mark.ssh])
DOCKER_LOCAL = pytest.param(
    "docker", "docker_client", marks=[pytest.mark.docker, pytest.mark.local]
)
DOCKER_SSH = pytest.param(
    "docker", "ssh_docker_client", marks=[pytest.mark.docker, pytest.mark.ssh]
)


@pytest.fixture
def run(tmp_path: Path) -> Run:
    """Run one command that must succeed, and return what it prints."""

    async def run(*arguments: str) -> str:
        status, out, err = await support.run_cli(tmp_path / "sessions.json", *arguments)
        assert status == 0, err
        return out.strip()

    return run


async def _create(
    request: pytest.FixtureRequest, run: Run, kind: str, needs: str, *options: str
) -> str:
    """Create a session, on the SSH host if its fixture is for one, and return its handle."""
    request.getfixturevalue(needs)
    arguments = {
        "tmux": ("tmux", f"diavlos-{uuid.uuid4().hex}", "/tmp"),
        "dtach": ("dtach", "/tmp"),
        "docker": ("docker", request.getfixturevalue("docker_image")),
    }[kind]
    if needs.startswith("ssh"):
        arguments = (*arguments, "--host", request.getfixturevalue("ssh_host"))
    handle = await run("create", *arguments, *options)

    async def terminate() -> None:
        if handle in await run("list"):
            await run("terminate", handle)

    support.add_finalizer(request, terminate)
    return handle


@pytest.mark.parametrize(
    ("kind", "needs"),
    [
        pytest.param("tmux", "local_tmux_transport", marks=[pytest.mark.tmux, pytest.mark.local]),
        pytest.param(
            "dtach", "local_dtach_transport", marks=[pytest.mark.dtach, pytest.mark.local]
        ),
        DOCKER_LOCAL,
        TMUX_SSH,
        pytest.param("dtach", "ssh_dtach_transport", marks=[pytest.mark.dtach, pytest.mark.ssh]),
        DOCKER_SSH,
    ],
)
async def test_copies_in_both_directions(
    request: pytest.FixtureRequest, run: Run, tmp_path: Path, kind: str, needs: str
) -> None:
    handle = await _create(request, run, kind, needs)
    remote = f"/tmp/diavlos-copy-{uuid.uuid4().hex}"
    source = tmp_path / "source"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "a b").write_bytes(b"\0data")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"src": "source/sub/a b", "dest": f"{remote}/listed"}]))

    try:
        await run("push", handle, str(source), remote)
        assert await run("exec", handle, f"wc -c < '{remote}/sub/a b'") == "5"
        await run("push-manifest", handle, str(manifest))
        assert await run("exec", handle, f"wc -c < {remote}/listed") == "5"
        await run("pull", handle, remote, str(tmp_path / "directory"))
        await run("pull", handle, f"{remote}/sub/a b", str(tmp_path / "file"))
    finally:
        await run("exec", handle, f"rm -rf {remote}")

    assert (tmp_path / "directory" / "sub" / "a b").read_bytes() == b"\0data"
    assert (tmp_path / "file").read_bytes() == b"\0data"


@pytest.mark.parametrize(("kind", "needs"), [DOCKER_LOCAL, DOCKER_SSH])
async def test_forward_declared_at_creation(
    request: pytest.FixtureRequest, run: Run, kind: str, needs: str
) -> None:
    named, shared = support.free_port(), support.free_port()
    options = ("--forward", "80", "--forward", f"{named}:81", "--forward", f"{shared}:81")
    handle = await _create(request, run, kind, needs, *options)
    token = uuid.uuid4().hex
    for port in (80, 81):
        serve = f"while true; do echo {token}-{port} | nc -l -p {port}; done"
        await run("start", handle, serve)

    rows = json.loads(await run("forwards", "--json", handle))
    assert [row["remote_port"] for row in rows] == [80, 81, 81]
    assert [row["local_port"] for row in rows[1:]] == [named, shared]
    for row in rows:
        await waiting.wait_until(
            lambda row=row: f"{token}-{row['remote_port']}" in support.fetch(row["local_port"]),
            description="the declared forward answering",
            timeout=15.0,
        )

    await run("terminate", handle)
    assert not support.reachable(named)


@pytest.mark.parametrize(("kind", "needs"), [TMUX_SSH, DOCKER_SSH])
async def test_forward_outlives_command(
    request: pytest.FixtureRequest, run: Run, kind: str, needs: str
) -> None:
    if kind == "docker" and request.getfixturevalue("docker_in_virtual_machine"):
        pytest.skip("a container in a virtual machine takes forwards only at creation")
    handle = await _create(request, run, kind, needs)
    token = uuid.uuid4().hex
    port = support.free_port()
    serve = {
        "tmux": f"cd $(mktemp -d) && echo {token} > index.html && "
        f"exec python3 -m http.server {port} --bind 127.0.0.1",
        "docker": f"while true; do echo {token} | nc -l -p {port}; done",
    }[kind]
    await run("start", handle, serve)

    async def answers(local_port: int) -> None:
        await waiting.wait_until(
            lambda: token in support.fetch(local_port),
            description="the forward answering",
            timeout=15.0,
        )

    first, second = [int(await run("forward", handle, str(port))) for _ in range(2)]
    await answers(first)
    await answers(second)
    rows = json.loads(await run("forwards", "--json", handle))
    assert [(row["type"], row["local_port"], row["remote_port"]) for row in rows] == [
        ("forward", first, port),
        ("forward", second, port),
    ]

    await run("remove-forward", handle, str(first))
    assert not support.reachable(first)
    await answers(second)

    await run("terminate", handle)
    assert not support.reachable(second)


@pytest.mark.parametrize(("kind", "needs"), [TMUX_SSH, DOCKER_SSH])
async def test_reverse_forward_outlives_command(
    request: pytest.FixtureRequest,
    run: Run,
    caller_service: tuple[int, str],
    kind: str,
    needs: str,
) -> None:
    if kind == "docker":
        request.getfixturevalue("docker_gateway")
    handle = await _create(request, run, kind, needs)
    local_port, token = caller_service

    host, _, port = (await run("reverse-forward", handle, str(local_port))).rpartition(":")
    read = {
        "tmux": "python3 -c "
        + shlex.quote(
            f"import socket; print(socket.create_connection(({host!r}, {port})).recv(99).decode())"
        ),
        "docker": f"nc -w 5 {host} {port} </dev/null",
    }[kind]
    assert await run("exec", "--timeout", "20", handle, read) == token
    (row,) = json.loads(await run("forwards", "--json", handle))
    assert (row["type"], row["remote_host"], row["remote_port"]) == ("reverse", host, int(port))

    await run("remove-reverse-forward", handle, str(local_port))
    assert await run("forwards", "--json", handle) == "[]"
    assert await run("exec", "--timeout", "20", handle, f"{read} 2>/dev/null || true") == ""


@pytest.mark.tmux
@pytest.mark.local
@pytest.mark.sshfs
async def test_mount_outlives_command(
    request: pytest.FixtureRequest, run: Run, sshfs_environment: SSHFSEnvironment, tmp_path: Path
) -> None:
    """A session with no mounts takes one, keeps it between commands, and gives it back."""
    handle = await _create(request, run, "tmux", "local_tmux_transport")
    config, target = sshfs_environment.config, str(tmp_path / "target")
    options = ["--source-host", config.source_host, *support.connection_options(config)]
    for option in config.options:
        options += ["--sshfs-option", option]

    await run("mount", *options, handle, sshfs_environment.source_path, target)

    assert [row["target_path"] for row in json.loads(await run("mounts", "--json", handle))] == [
        target
    ]
    assert await support.mount_is_present(sshfs_environment.transport, target)
    await run("remove-mount", handle, target)
    assert not await support.mount_is_present(sshfs_environment.transport, target)
    assert await run("mounts", "--json", handle) == "[]"
    assert not Path(target).exists()


@pytest.mark.docker
@pytest.mark.local
async def test_container_options(request: pytest.FixtureRequest, run: Run) -> None:
    options = ("--env", "GREETING=hi there", "--workdir", "/tmp", "--user", "65534")
    handle = await _create(
        request, run, "docker", "docker_client", *options, "--network", "none", "--label", "mine"
    )

    assert await run("exec", handle, 'echo "$GREETING"; pwd; id -u') == "hi there\n/tmp\n65534"
    assert json.loads(await run("list", "--json"))[0]["label"] == "mine"


@pytest.mark.tmux
@pytest.mark.local
async def test_interrupt_and_capture(
    request: pytest.FixtureRequest, run: Run, tmp_path: Path
) -> None:
    handle = await _create(request, run, "tmux", "local_tmux_transport")

    status, out, err = await support.run_cli(
        tmp_path / "sessions.json", "exec", "--timeout", "1", handle, "echo partial; sleep 60"
    )
    assert (status, out) == (1, "partial\n")
    assert "did not finish within" in err

    await run("interrupt", handle)
    assert await run("exec", "--timeout", "10", handle, "echo free; echo seen >/dev/tty") == "free"
    assert "seen" in await run("capture", "--lines", "10", handle)
