# SPDX-License-Identifier: Apache-2.0
"""Tests of a job that runs in a real shell on this machine."""

import asyncio
import shutil
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path, PurePosixPath

import pytest

from diavlos.exceptions import SessionExecutionError, SessionStateError, SessionTimeoutError
from diavlos.session import job as job_module
from diavlos.session.job import Job, JobHost, JobOutput, JobStatus, find_jobs
from diavlos.session.job_files import JobPaths, write_job_command
from diavlos.transport import LocalTransport
from tests.processes import end_session
from tests.waiting import wait_for_status, wait_until


class LocalJobHost(JobHost):
    """Runs a job as a program of its own, as a Docker session does."""

    def __init__(self, root: Path) -> None:
        self.root = PurePosixPath(root)
        self.parent = self.root / "jobs"
        self.alive = True
        self.commands: list[str] = []
        self._transport = LocalTransport()
        self._jobs: list[asyncio.subprocess.Process] = []

    async def run(self, command: str) -> str:
        self.commands.append(command)
        return await self._transport.run(command)

    async def launch(self, paths: JobPaths) -> None:
        self._jobs.append(
            await asyncio.create_subprocess_exec("sh", paths.run, start_new_session=True)
        )

    async def can_start(self, paths: JobPaths) -> bool:
        return self.alive

    async def close(self) -> None:
        for process in self._jobs:
            if process.returncode is None:
                end_session(process.pid)
            await process.wait()


@pytest.fixture
async def host(tmp_path: Path) -> AsyncGenerator[LocalJobHost]:
    host = LocalJobHost(tmp_path / "root")
    yield host
    await host.close()


async def _start(host: LocalJobHost, command: str, *, launch: bool = True) -> Job:
    job = Job(host, uuid.uuid4().hex, command)
    await host.run(write_job_command(job.paths, command, None, None))
    if launch:
        await host.launch(job.paths)
    return job


async def _wrote(job: Job, text: str) -> bool:
    return (await _text(job, follow=False))["stdout"] == text


async def _text(job: Job, *, follow: bool = True) -> dict[str, str]:
    text = {"stdout": "", "stderr": ""}
    async for chunk in job.stream(follow=follow):
        text[chunk.stream] += chunk.text
    return text


async def test_wait_twice_returns_the_same_result(host: LocalJobHost) -> None:
    job = await _start(host, "echo out; echo err >&2; exit 3")

    first = await job.wait(timeout=5)

    assert (first.command, first.exit_code) == (job.command, 3)
    assert (first.stdout, first.stderr) == ("out\n", "err\n")
    assert await job.wait() == first
    assert await job.status() is JobStatus.FINISHED


async def test_stream_keeps_a_split_character(
    host: LocalJobHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_module, "READ_LIMIT_BYTES", 1)
    job = await _start(host, "printf 'é€'")
    await job.wait(timeout=5)

    chunks = [chunk async for chunk in job.stream()]

    assert chunks == [JobOutput("stdout", "é"), JobOutput("stdout", "€")]


async def test_stream_unfinished_character(host: LocalJobHost) -> None:
    job = await _start(host, "printf 'a\\303'")

    assert (await _text(job))["stdout"] == "a\N{REPLACEMENT CHARACTER}"
    assert (await job.wait()).stdout == "a\N{REPLACEMENT CHARACTER}"


async def test_stream_follows_until_the_end(host: LocalJobHost, tmp_path: Path) -> None:
    go = tmp_path / "go"
    job = await _start(host, f"echo first; while [ ! -e {go} ]; do sleep 0.02; done; echo last")
    stream = job.stream()
    async with asyncio.timeout(5):
        assert await anext(stream) == JobOutput("stdout", "first\n")
        go.touch()
        assert [chunk async for chunk in stream] == [JobOutput("stdout", "last\n")]


async def test_stream_without_follow_ends(host: LocalJobHost) -> None:
    job = await _start(host, "echo now; sleep 30")

    await wait_until(lambda: _wrote(job, "now\n"), description="the output")

    assert await job.status() is JobStatus.RUNNING


async def test_large_output_is_complete(host: LocalJobHost) -> None:
    job = await _start(host, "head -c 3000000 /dev/zero | tr '\\0' x")

    assert (await job.wait(timeout=20)).stdout == "x" * 3_000_000


@pytest.mark.parametrize("read_limit", [1, 1024])
@pytest.mark.parametrize(
    ("limit", "stdout", "truncated"),
    [(7, "é€ab", False), (6, "€ab", True), (4, "ab", True), (0, "", True)],
)
async def test_wait_returns_the_end(
    host: LocalJobHost,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
    stdout: str,
    read_limit: int,
    *,
    truncated: bool,
) -> None:
    monkeypatch.setattr(job_module, "READ_LIMIT_BYTES", read_limit)
    job = await _start(host, "printf 'é€ab'; exit 3")

    result = await job.wait(timeout=5, max_output_bytes=limit)

    assert (result.exit_code, result.stdout, result.stderr) == (3, stdout, "")
    assert (result.stdout_size, result.stderr_size, result.truncated) == (7, 0, truncated)
    assert (await job.wait()).stdout == "é€ab"  # The job keeps all.


async def test_wait_reads_only_the_end(host: LocalJobHost) -> None:
    job = await _start(host, "head -c 3000000 /dev/zero | tr '\\0' x")
    await wait_for_status(job, JobStatus.FINISHED)
    host.commands.clear()

    result = await job.wait(max_output_bytes=10)

    assert (result.stdout, result.stdout_size) == ("x" * 10, 3_000_000)
    assert len(host.commands) == 2


async def test_wait_ignores_later_output(
    host: LocalJobHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process that the job left behind can write after the job has ended."""
    job = await _start(host, "printf before")
    await wait_for_status(job, JobStatus.FINISHED)
    probe = job._probe

    async def write_after() -> object:
        found = await probe()
        with Path(job.paths.stdout).open("a") as output:
            output.write(" and after" * 100)
        return found

    monkeypatch.setattr(job, "_probe", write_after)

    result = await job.wait(max_output_bytes=4)

    assert (result.stdout, result.stdout_size) == ("fore", len("before"))


async def test_stream_from_the_end(host: LocalJobHost, tmp_path: Path) -> None:
    go = tmp_path / "go"
    command = f"echo first; echo last; while [ ! -e {go} ]; do sleep 0.02; done; echo later"
    job = await _start(host, command)
    await wait_until(lambda: _wrote(job, "first\nlast\n"), description="the output")
    stream = job.stream(tail_bytes=5)
    async with asyncio.timeout(5):
        assert await anext(stream) == JobOutput("stdout", "last\n")
        go.touch()
        assert [chunk async for chunk in stream] == [JobOutput("stdout", "later\n")]


async def test_negative_limits(host: LocalJobHost) -> None:
    job = await _start(host, "true", launch=False)

    with pytest.raises(ValueError, match="max_output_bytes must not be negative"):
        await job.wait(max_output_bytes=-1)
    with pytest.raises(ValueError, match="tail_bytes must not be negative"):
        await anext(job.stream(tail_bytes=-1))


async def test_an_idle_poll_is_one_command(host: LocalJobHost) -> None:
    job = await _start(host, "sleep 30")
    await wait_for_status(job, JobStatus.RUNNING)
    host.commands.clear()

    assert await _text(job, follow=False) == {"stdout": "", "stderr": ""}

    assert len(host.commands) == 1


async def test_wait_timeout_leaves_the_job_running(host: LocalJobHost) -> None:
    job = await _start(host, "sleep 30")

    with pytest.raises(SessionTimeoutError, match=job.id):
        await job.wait(timeout=0.2)

    assert await job.status() is JobStatus.RUNNING


async def test_wait_timeout_on_silent_host(
    host: LocalJobHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The timeout also covers a call to the host that never returns."""
    monkeypatch.setattr("diavlos.session.spool.MINIMUM_CALL_SECONDS", 0.05)
    job = await _start(host, "true")
    monkeypatch.setattr(host, "run", lambda _command: asyncio.Event().wait())

    async with asyncio.timeout(5):
        with pytest.raises(SessionTimeoutError, match=job.id):
            await job.wait(timeout=0.01)


async def test_wait_raises_for_a_cancelled_job(host: LocalJobHost) -> None:
    job = await _start(host, "echo kept; sleep 30")
    await wait_until(lambda: _wrote(job, "kept\n"), description="the output")

    # Reaped at once, as the runtime of a container does.
    await asyncio.gather(job.cancel(), host._jobs[0].wait())

    assert await job.status() is JobStatus.CANCELLED
    with pytest.raises(SessionExecutionError, match="cancelled"):
        await job.wait()
    assert (await _text(job))["stdout"] == "kept\n"


async def test_wait_raises_for_a_lost_job(host: LocalJobHost) -> None:
    job = await _start(host, "sleep 30")
    await wait_for_status(job, JobStatus.RUNNING)
    host._jobs[0].kill()
    await host._jobs[0].wait()

    assert await job.status() is JobStatus.LOST
    with pytest.raises(SessionExecutionError, match="without an exit code"):
        await job.wait()


async def test_pending_job_is_lost(host: LocalJobHost) -> None:
    job = await _start(host, "true", launch=False)
    assert await job.status() is JobStatus.PENDING

    host.alive = False

    assert await job.status() is JobStatus.LOST


@pytest.mark.parametrize("call", ["wait", "stream", "status", "cancel", "remove"])
async def test_vanished_directory_raises(host: LocalJobHost, call: str) -> None:
    job = await _start(host, "true", launch=False)
    shutil.rmtree(Path(job.paths.directory))

    async with asyncio.timeout(5):
        with pytest.raises(SessionExecutionError, match="no longer exist"):
            await (_text(job) if call == "stream" else getattr(job, call)())


async def test_directory_vanishes_before_read(
    host: LocalJobHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = await _start(host, "echo out")
    await wait_for_status(job, JobStatus.FINISHED)
    run = host.run

    async def run_without_files(command: str) -> str:
        if command.startswith("{ tail"):
            shutil.rmtree(Path(job.paths.directory), ignore_errors=True)
        return await run(command)

    monkeypatch.setattr(host, "run", run_without_files)

    with pytest.raises(SessionExecutionError, match="no longer exist"):
        await job.wait()


async def test_cancel_after_end_keeps_result(host: LocalJobHost) -> None:
    job = await _start(host, "exit 4")
    await wait_for_status(job, JobStatus.FINISHED)

    await job.cancel()

    assert (await job.wait()).exit_code == 4


async def test_cancel_that_the_host_refuses_raises(
    host: LocalJobHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = await _start(host, "true", launch=False)
    monkeypatch.setattr(job_module, "cancel_command", lambda *_: "echo refused")

    with pytest.raises(SessionExecutionError, match="process group"):
        await job.cancel()


async def test_an_unreadable_exit_code_raises(host: LocalJobHost) -> None:
    job = await _start(host, "true")
    await wait_for_status(job, JobStatus.FINISHED)
    Path(job.paths.exit_code).write_text("x")

    with pytest.raises(SessionExecutionError, match="unreadable exit code"):
        await job.wait()


async def test_remove_refuses_a_running_job(host: LocalJobHost) -> None:
    job = await _start(host, "sleep 30")
    await wait_for_status(job, JobStatus.RUNNING)

    with pytest.raises(SessionStateError, match="running"):
        await job.remove()

    assert Path(job.paths.directory).exists()


async def test_remove_deletes_a_finished_job(host: LocalJobHost) -> None:
    job = await _start(host, "true")
    await job.wait(timeout=5)

    await job.remove()

    assert not Path(job.paths.directory).exists()


async def test_malformed_exit_code_file(host: LocalJobHost) -> None:
    """Code in the session can write the file, so its content must not break the caller."""
    job = await _start(host, "true")
    await wait_for_status(job, JobStatus.FINISHED)
    Path(job.paths.exit_code).write_text("0 more words")

    with pytest.raises(SessionExecutionError, match="unreadable state"):
        await job.status()


async def test_foreign_directory_hides_no_job(host: LocalJobHost) -> None:
    job = await _start(host, "true")
    foreign = Path(host.parent) / "x"
    foreign.mkdir()
    (foreign / "cmd").write_text("not a job")

    assert [found.id for found in await find_jobs(host)] == [job.id]
