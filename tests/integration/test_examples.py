# SPDX-License-Identifier: MIT
import re
import sys
import uuid
from pathlib import Path
from types import ModuleType

import pytest

from diavlos import DockerSession
from diavlos.transport import LocalTransport, SSHTransport
from examples import commands as example_commands
from examples import container as example_container
from examples import files as example_files
from examples import interactive as example_interactive
from examples import jobs as example_jobs
from examples import mounts as example_mounts
from examples import parallel as example_parallel
from examples import registry as example_registry
from examples import reverse_forward as example_reverse_forward

from . import support
from .conftest import SSHFSEnvironment

pytestmark = pytest.mark.integration


async def run_example(monkeypatch: pytest.MonkeyPatch, module: ModuleType, *args: str) -> None:
    """Run an example as the command line does."""
    monkeypatch.setattr(sys, "argv", [module.__name__, *args])
    await module.main()


@pytest.mark.docker
@pytest.mark.local
@pytest.mark.usefixtures("docker_client")
async def test_interactive_example_runs_in_a_container(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], docker_image: str
) -> None:
    shells: list[str] = []

    async def record_shell(session: DockerSession) -> None:
        """Stand in for the interactive shell, which needs a terminal."""
        shells.append(session.handle_id)

    monkeypatch.setattr(DockerSession, "interactive_shell", record_shell)
    await run_example(monkeypatch, example_interactive, "--type", "docker", "--image", docker_image)

    out = capsys.readouterr().out
    assert len(shells) == 1
    assert "Found the session on this machine" in out


@pytest.mark.local
@pytest.mark.tmux
@pytest.mark.usefixtures("local_tmux_transport")
@pytest.mark.parametrize(
    ("module", "expected"),
    [
        (
            example_commands,
            [
                "\n42\n",
                "Exit code 3, ok=False",
                "stdout: to-stdout, stderr: to-stderr",
                "check() raised: Command failed",
                "hello from /\n",
                "blue in /",
                "is still running",
            ],
        ),
        (
            example_jobs,
            [
                "the shell is free",
                "[stdout] step 3 of the count",
                "[stderr] done",
                "Exit code 4, 3 lines on stdout",
                "was cancelled",
                "Jobs left: 0",
            ],
        ),
        (
            example_files,
            ["report.sh", "Could not copy missing.txt", "Sorted numbers: ['1', '2', '3']"],
        ),
        (
            example_parallel,
            ["result of worker 1\nresult of worker 2\nresult of worker 3", "registry: 0"],
        ),
    ],
)
async def test_local_tmux_example(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module: ModuleType,
    expected: list[str],
) -> None:
    await run_example(monkeypatch, module)

    out = capsys.readouterr().out
    assert [text for text in expected if text not in out] == []


@pytest.mark.local
@pytest.mark.tmux
async def test_registry_example_resumes_from_the_file(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
    local_tmux_transport: LocalTransport,
    tmp_path: Path,
) -> None:
    """The second run has only the registry file of the first one."""
    registry = tmp_path / "registry.json"

    async def cleanup() -> None:
        diavlos = example_registry.Diavlos(
            local_tmux_transport,
            example_registry.SessionFactory(),
            example_registry.open_registry(registry),
        )
        for handle_id in diavlos.list_sessions(include_incomplete=True):
            await diavlos.terminate_session(handle_id)

    support.add_finalizer(request, cleanup)

    await run_example(monkeypatch, example_registry, "start", "--registry", str(registry))
    started = re.search(r"Session (\S+) runs job (\S+)", capsys.readouterr().out)
    assert started is not None
    await run_example(monkeypatch, example_registry, "resume", "--registry", str(registry))

    out = capsys.readouterr().out
    assert f"Session {started[1]}: {{'task': 'count to five'}}" in out
    assert f"Job {started[2]} ended with exit code 0:\nstep 1\n" in out
    assert example_registry.open_registry(registry).list_sessions(include_incomplete=True) == []


@pytest.mark.docker
@pytest.mark.local
@pytest.mark.usefixtures("docker_client")
async def test_container_example_applies_its_options(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], docker_image: str
) -> None:
    await run_example(monkeypatch, example_container, "--image", docker_image)

    assert "Copied: hello from /tmp as user 1000" in capsys.readouterr().out


@pytest.mark.ssh
@pytest.mark.tmux
async def test_reverse_forward_example_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ssh_tmux_transport: SSHTransport,
) -> None:
    support.require_command(ssh_tmux_transport.host, "python3", "reverse forward example")

    await run_example(
        monkeypatch,
        example_reverse_forward,
        ssh_tmux_transport.host,
        f"diavlos-{uuid.uuid4().hex}",
        "/tmp",
    )

    assert "The session received: hello from the caller" in capsys.readouterr().out


@pytest.mark.ssh
@pytest.mark.sshfs
@pytest.mark.tmux
async def test_mounts_example_mounts_and_unmounts(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ssh_tmux_transport: SSHTransport,
    sshfs_environment: SSHFSEnvironment,
) -> None:
    config = sshfs_environment.config
    options = ["--source-port", str(config.port)]
    if config.identity_file is not None:
        options += ["--identity-file", config.identity_file]
    if config.known_hosts_file is not None:
        options += ["--known-hosts-file", config.known_hosts_file]

    await run_example(
        monkeypatch,
        example_mounts,
        ssh_tmux_transport.host,
        f"diavlos-{uuid.uuid4().hex}",
        "/tmp",
        config.source_host,
        *options,
    )

    out = capsys.readouterr().out
    assert "Read: a file of the caller" in out
    assert "Write refused: True" in out
    assert "The caller received: from the session" in out
    assert "Mounts left: 1" in out
