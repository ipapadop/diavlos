# SPDX-License-Identifier: MIT
import asyncio
import contextlib
import json
import sys
import uuid
from pathlib import Path

import pytest

from diavlos import cli
from diavlos.transport import LocalTransport

from . import support

pytestmark = [pytest.mark.integration, pytest.mark.local, pytest.mark.tmux]


def _tmux_name(request: pytest.FixtureRequest, transport: LocalTransport) -> str:
    """Return a new session name, whose session is killed after the test if it still runs."""
    name = f"diavlos-{uuid.uuid4().hex}"

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await transport.run(f"tmux kill-session -t ={name}")

    support.add_finalizer(request, cleanup)
    return name


async def test_sessions_outlive_each_command(
    request: pytest.FixtureRequest,
    local_tmux_transport: LocalTransport,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every call loads the registry file again, as a separate process does."""
    names = [_tmux_name(request, local_tmux_transport) for _ in range(2)]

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


async def test_a_job_outlives_the_command_that_starts_it(
    request: pytest.FixtureRequest, local_tmux_transport: LocalTransport, tmp_path: Path
) -> None:
    """Each command is a process of its own, as in a shell."""
    name = _tmux_name(request, local_tmux_transport)

    async def run(*arguments: str) -> tuple[int | None, str, str]:
        process = await asyncio.create_subprocess_exec(
            *(sys.executable, "-m", "diavlos.cli", "--registry", str(tmp_path / "sessions.json")),
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await process.communicate()
        return process.returncode, out.decode(), err.decode()

    handle = (await run("create", "tmux", name, str(tmp_path)))[1].strip()
    job = (await run("start", handle, "sleep 1; echo out; echo err >&2; exit 3"))[1].strip()

    assert [row["id"] for row in json.loads((await run("jobs", "--json", handle))[1])] == [job]
    assert await run("wait", "--timeout", "20", handle, job) == (3, "out\n", "err\n")
    assert await run("logs", handle, job) == (0, "out\n", "err\n")
    assert await run("remove-job", handle, job) == (0, "", "")
    assert await run("wait", handle, job) == (1, "", f"diavlos-cli: No job has the ID '{job}'\n")
    assert await run("terminate", handle) == (0, "", "")
