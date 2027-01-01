# SPDX-License-Identifier: Apache-2.0
"""Tests of the jobs of a session whose shell is a local process."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from diavlos import CommandResult, Job, JobStatus, SessionRegistry, SessionType, TmuxSession
from diavlos.exceptions import SessionExecutionError, SessionStateError, TransportError
from diavlos.runtime.runtime import RuntimeStatus
from diavlos.session import Session
from diavlos.transport import LocalTransport, Transport
from diavlos.transport.releasing import release_time_limit
from tests.processes import end_session
from tests.unit.fakes import active_record, cancelled_during, registry_mock, tmux_data
from tests.waiting import wait_until


class LocalShellSession(TmuxSession):
    """A tmux session whose lines go to a local shell, and wait while `held` is set."""

    shell: asyncio.subprocess.Process
    held = False
    lines: list[str]

    async def runtime_status(self) -> RuntimeStatus:
        return RuntimeStatus.PRESENT

    async def _is_alive(self) -> bool:
        return await self.runtime_status() is RuntimeStatus.PRESENT

    async def _send_line(self, line: str) -> None:
        self.lines.append(line)
        if self.held:
            await asyncio.Event().wait()
        self.type(line)

    def type(self, line: str) -> None:
        assert self.shell.stdin is not None
        self.shell.stdin.write(f"{line}\n".encode())


@pytest.fixture
async def session(local_session_root: Path) -> AsyncGenerator[LocalShellSession]:
    registry = SessionRegistry()
    data = tmux_data()
    root = f"{local_session_root}h"
    data["session_root"] = {"path": root, "state": "owned"}
    data["runtime"] = {"session_name": "diavlos-h", "state": "owned"}
    registry.set_session("h", data, SessionType.TMUX)
    session = LocalShellSession(
        LocalTransport(),
        handle_id="h",
        host=None,
        session_name="diavlos-h",
        workspace="/w",
        registry=registry,
    )
    session.lines = []
    session.shell = await asyncio.create_subprocess_exec(
        "bash", stdin=asyncio.subprocess.PIPE, start_new_session=True
    )
    yield session
    end_session(session.shell.pid)
    await session.shell.wait()


async def test_a_job_is_found_by_its_id(session: LocalShellSession) -> None:
    command = 'echo "it\'s"\nexit 3\n'
    job = await session.start_job(command, cwd="/usr", env={"A": "b"})

    found = await session.get_job(job.id)

    assert found is not None
    assert (found.id, found.command) == (job.id, command)
    result = await found.wait(timeout=5)
    assert (result.exit_code, result.stdout) == (3, "it's\n")


async def test_job_without_command_text(session: LocalShellSession) -> None:
    """A start on a full disk makes the file for the text, but leaves it empty."""
    job = await session.start_job("true")
    Path(job.paths.script).write_text("")

    assert [(found.id, found.command) for found in await session.list_jobs()] == [(job.id, "")]


async def test_an_unknown_job_is_none(session: LocalShellSession) -> None:
    assert await session.get_job("0" * 32) is None
    assert await session.list_jobs() == []
    with pytest.raises(ValueError, match="job ID"):
        await session.get_job("../exec")


async def test_jobs_are_listed_oldest_first(session: LocalShellSession) -> None:
    jobs = [await session.start_job(f"echo {number}") for number in range(3)]

    listed = await session.list_jobs()

    assert [(job.id, job.command) for job in listed] == [(job.id, job.command) for job in jobs]


@pytest.mark.parametrize("scope", [{"cwd": "relative"}, {"env": {"not-a-name": "x"}}])
async def test_an_invalid_scope_starts_nothing(session: LocalShellSession, scope: dict) -> None:
    with pytest.raises(ValueError, match=r"cwd|env"):
        await session.start_job("true", **scope)

    assert session.lines == []
    assert await session.list_jobs() == []


async def test_an_ended_session_starts_no_job(session: LocalShellSession) -> None:
    session.registry.delete_session("h")

    with pytest.raises(SessionStateError):
        await session.start_job("true")

    assert session.lines == []


async def _statuses(session: LocalShellSession) -> list[JobStatus]:
    return [await job.status() for job in await session.list_jobs()]


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_cancelled_start(
    session: LocalShellSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancellations: int,
) -> None:
    monkeypatch.setattr("diavlos.session.session.JOB_LAUNCH_GRACE_SECONDS", 0)
    session.held = True
    rolling_back = asyncio.Event()
    run = session.transport.run

    async def slow_run(command: str) -> str:
        if session.lines:
            rolling_back.set()
            await asyncio.sleep(0.1)
        return await run(command)

    monkeypatch.setattr(session.transport, "run", slow_run)
    start = asyncio.create_task(session.start_job(f"touch {tmp_path}/ran"))
    await wait_until(lambda: bool(session.lines), description="the launch")
    start.cancel()
    if cancellations == 2:
        await rolling_back.wait()
        start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start

    session.type(session.lines[0])  # the line reaches the shell after all
    session.type(f"touch {tmp_path}/later")

    await wait_until((tmp_path / "later").exists, description="the next line")
    await asyncio.sleep(0.2)
    assert not (tmp_path / "ran").exists()
    assert await _statuses(session) == [JobStatus.CANCELLED]


async def test_start_cancelled_during_write(
    session: LocalShellSession,
) -> None:
    """Start cancelled during the write leaves no pending job."""
    await cancelled_during(session.transport, "run", session.start_job("true"))

    assert session.lines == []
    assert await _statuses(session) == [JobStatus.CANCELLED]


async def test_a_failed_launch_cancels_the_job(
    session: LocalShellSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "_send_line", AsyncMock(side_effect=TransportError("no shell")))

    with pytest.raises(TransportError, match="no shell"):
        await session.start_job("true")

    assert await _statuses(session) == [JobStatus.CANCELLED]


async def test_failed_write(session: LocalShellSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The connection can drop after the host wrote the files."""
    run = session.transport.run

    async def drop(command: str) -> str:
        output = await run(command)
        if "DIAVLOS_SCRIPT_" in command:
            msg = "dropped"
            raise TransportError(msg)
        return output

    monkeypatch.setattr(session.transport, "run", drop)

    with pytest.raises(TransportError, match="dropped"):
        await session.start_job("true")

    assert await _statuses(session) == [JobStatus.CANCELLED]


async def test_failed_start_on_silent_host(
    session: LocalShellSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transport limits the time of a command only while something is released."""
    unlimited: list[str] = []

    async def lose_host(_line: str) -> None:
        monkeypatch.setattr(session.transport, "run", no_answer)
        msg = "no shell"
        raise TransportError(msg)

    async def no_answer(command: str) -> str:
        if release_time_limit(1) is None:
            unlimited.append(command)
        msg = "no answer"
        raise TransportError(msg)

    monkeypatch.setattr(session, "_send_line", lose_host)

    with pytest.raises(TransportError, match="no shell"):
        await session.start_job("true")

    assert unlimited == []


async def test_job_text_is_not_logged(
    session: LocalShellSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="diavlos")

    job = await session.start_job("echo sec-ret-output # sec-ret-command", env={"A": "sec-ret-env"})
    await job.wait(timeout=5)
    await job.cancel()

    assert job.id in caplog.text
    assert "sec-ret" not in caplog.text


async def test_custom_backend_without_jobs_raises(session: LocalShellSession) -> None:
    """A backend that extends `Session` directly needs no change to keep working."""
    with pytest.raises(SessionExecutionError, match="has no jobs"):
        Session._job_host(session)


async def test_removed_job_does_not_stop_an_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another process can remove a job after it was listed."""
    removed = MagicMock(spec=Job)
    removed.status.side_effect = SessionExecutionError("The files of the job no longer exist")
    vanishing = MagicMock(spec=Job)
    vanishing.status.side_effect = [
        JobStatus.PENDING,
        JobStatus.PENDING,
        removed.status.side_effect,
    ]
    vanishing.cancel.side_effect = removed.status.side_effect
    session = TmuxSession(
        MagicMock(spec=Transport),
        session_name="s",
        workspace="/w",
        handle_id="h",
        host=None,
        registry=registry_mock(**{"get_session.return_value": active_record("h")}),
    )
    session.transport.run.return_value = ""
    monkeypatch.setattr(session, "list_jobs", AsyncMock(return_value=[removed, vanishing]))
    monkeypatch.setattr(
        session, "exec_cmd", AsyncMock(return_value=CommandResult("true", 0, "", ""))
    )

    await session.interrupt()

    vanishing.cancel.assert_awaited_once()
