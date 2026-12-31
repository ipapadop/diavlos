# SPDX-License-Identifier: Apache-2.0
"""Jobs that a session left, read from the files on a real host."""

from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import pytest

from diavlos import (
    Diavlos,
    JobStatus,
    LocalTransport,
    RuntimeStatus,
    SessionExecutionError,
    SessionFactory,
)
from diavlos.session import DtachSession, ScreenSession, SpooledSession, TmuxSession
from diavlos.session.job_files import JobPaths, write_job_command
from tests.unit.fakes import registry_mock

FINISHED, NEVER_STARTED, UNKNOWN = "a" * 32, "b" * 32, "c" * 32


@pytest.mark.parametrize("session_class", [TmuxSession, DtachSession, ScreenSession])
async def test_jobs_of_an_ended_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_class: type[SpooledSession]
) -> None:
    monkeypatch.setattr(
        session_class, "record_runtime_status", AsyncMock(return_value=RuntimeStatus.ABSENT)
    )
    root = PurePosixPath(tmp_path / "diavlos-session-h")
    registry = registry_mock()
    registry.get_session.return_value = {
        "type": session_class.runtime_class.session_type,
        "state": "active",
        "data": {
            "handle_id": "h",
            "host": None,
            "session_root": {"path": str(root), "state": "owned"},
        },
    }
    transport = LocalTransport()
    paths = {job_id: JobPaths(root / "jobs" / job_id, root) for job_id in (FINISHED, NEVER_STARTED)}
    for job in paths.values():
        await transport.run(write_job_command(job, "echo out; exit 3", None, None))
    await transport.run(f". {paths[FINISHED].run}")

    ended = await Diavlos(transport, SessionFactory(), registry).get_ended_session("h")

    assert ended is not None
    assert {job.id for job in await ended.list_jobs()} == set(paths)
    assert await ended.get_job(UNKNOWN) is None
    finished, never_started = [await ended.get_job(job_id) for job_id in paths]
    assert finished is not None
    assert never_started is not None
    result = await finished.wait()
    assert (result.exit_code, result.stdout) == (3, "out\n")
    assert await never_started.status() is JobStatus.LOST
    registry.delete_session.assert_not_called()


async def test_an_ended_session_starts_no_job() -> None:
    root = PurePosixPath("/tmp/diavlos-session-h")
    data = {"handle_id": "h", "session_root": {"path": str(root), "state": "owned"}}
    host = TmuxSession.record_job_host(data, LocalTransport())

    assert host is not None
    with pytest.raises(SessionExecutionError, match="Session ended before it took job"):
        await host.launch(JobPaths(host.parent / FINISHED, host.root))
