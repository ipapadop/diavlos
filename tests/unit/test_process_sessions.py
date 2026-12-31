# SPDX-License-Identifier: Apache-2.0
"""Killing the processes that outlive a runtime, against real processes."""

import asyncio
import signal
import subprocess
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from diavlos.exceptions import SessionCleanupError, SessionSetupError, TransportError
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.runtime.docker import DockerRuntime
from diavlos.runtime.dtach import DtachRuntime
from diavlos.runtime.process_sessions import ProcessSessions
from diavlos.runtime.runtime import RuntimeStatus
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.session import TmuxSession
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, Transport
from tests.processes import linux_commands
from tests.unit.fakes import active_record
from tests.waiting import wait_until

_TMUX_DATA = {
    "handle_id": "h",
    "host": None,
    "session_name": "s",
    "workspace": "/w",
    "session_root": {"path": "/tmp/diavlos-session-h", "state": "owned"},
}


def _seeing_transport() -> MagicMock:
    """A host that tells its boot and the time."""
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "boot\n500\n"
    return transport


@pytest.fixture
def stubborn() -> Generator[subprocess.Popen[str]]:
    """A process that ignores SIGTERM, in a POSIX session of its own."""
    process = subprocess.Popen(
        ["sh", "-c", "trap '' TERM; echo ready; while :; do sleep 0.05; done"],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline() == "ready\n"
    yield process
    process.kill()
    process.wait()


@linux_commands
async def test_sigkill_survivor_is_reported(
    monkeypatch: pytest.MonkeyPatch, stubborn: subprocess.Popen[str]
) -> None:
    monkeypatch.setattr(TmuxRuntime, "pkill_executable", "true")
    monkeypatch.setattr(TmuxRuntime, "_child_kill_seconds", 0)

    with pytest.raises(TransportError, match=f"sessions {stubborn.pid} survived SIGKILL"):
        await TmuxRuntime.kill_process_sessions(LocalTransport(), [stubborn.pid], 0)


async def test_sigkill_after_stop_timeout(
    stubborn: subprocess.Popen[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A process that ignores SIGTERM is killed after the stop timeout."""
    # A probe takes time of its own, which must not postpone the SIGKILL.
    pgrep = tmp_path / "pgrep"
    pgrep.write_text('#!/bin/sh\nsleep 0.4\nexec pgrep "$@"\n')
    pgrep.chmod(0o700)
    monkeypatch.setattr(DtachRuntime, "pgrep_executable", str(pgrep))
    started = time.monotonic()

    await DtachRuntime.kill_process_sessions(LocalTransport(), [stubborn.pid], 1)

    assert 1 <= time.monotonic() - started < 4
    # Not reaped until now, as on a host whose init reaps nothing: it is dead all the same.
    assert stubborn.wait(5) == -signal.SIGKILL


@linux_commands
async def test_failing_signal_program(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing `pkill` must not read as "no process is left"."""
    monkeypatch.setattr(TmuxRuntime, "pkill_executable", "/nonexistent/pkill")

    with pytest.raises(TransportError):
        await TmuxRuntime.kill_process_sessions(LocalTransport(), [2**22 + 1], 0)


async def test_one_session_id_per_program() -> None:
    """BusyBox rejects a list of IDs with the status that means "no match"."""
    transport = MagicMock(spec=Transport)

    await TmuxRuntime.kill_process_sessions(transport, [11, 22])

    assert "11,22" not in transport.run.call_args.args[0]


async def test_missing_pkill_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host without pkill is refused before anything is stopped."""
    monkeypatch.setattr(TmuxRuntime, "pkill_executable", "/nonexistent/pkill")
    monkeypatch.setattr(TmuxRuntime, "probe", AsyncMock(return_value=RuntimeStatus.PRESENT))
    data = {"handle_id": "h", "session_name": "diavlos-h"}

    with pytest.raises(TransportError, match="kill_children=False"):
        await TmuxRuntime.process_sessions(data, LocalTransport())


async def test_no_session_id_runs_nothing() -> None:
    """An empty list must never reach `pkill`, which could then match other processes."""
    transport = MagicMock(spec=Transport)

    await TmuxRuntime.kill_process_sessions(transport, [])

    transport.run.assert_not_called()


async def test_container_has_no_processes() -> None:
    transport = MagicMock(spec=Transport)

    assert await DockerRuntime.process_sessions({"container_id": "abc"}, transport) == []
    transport.run.assert_not_called()


async def test_ended_dtach_has_no_processes() -> None:
    """A dtach session that already ended has no processes to find."""
    data = {"handle_id": "no-such-handle", **active_record("no-such-handle")["data"]}

    assert await DtachRuntime.process_sessions(data, LocalTransport()) == []


async def test_cancelled_release_kills_leftovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the runtime is gone, only the record names them, also if a try before spared them."""
    released, resume = asyncio.Event(), asyncio.Event()
    killed: list[int] = []
    recorded: list[list[int] | None] = []
    registry = SessionRegistry()
    registry.set_session(
        "h", _TMUX_DATA, SessionType.TMUX, state=SessionRecordState.CLEANUP_PENDING
    )

    def note() -> None:
        record = registry.get_session("h")
        assert record is not None
        recorded.append((record["data"].get("process_sessions") or {}).get("ids"))

    async def find(_data: dict[str, Any], _transport: Transport) -> list[int]:
        note()
        return [11]

    async def release_runtime() -> None:
        note()
        released.set()
        await resume.wait()

    async def kill(_transport: Transport, sessions: list[int], _timeout: int | None) -> None:
        killed.extend(sessions)

    monkeypatch.setattr(TmuxRuntime, "process_sessions", find)
    monkeypatch.setattr(TmuxRuntime, "kill_process_sessions", kill)
    releasing = asyncio.create_task(
        TmuxSession._release_with_children(
            "h", _TMUX_DATA, _seeing_transport(), registry, release_runtime
        )
    )
    await released.wait()

    releasing.cancel()
    await asyncio.sleep(0.01)
    resume.set()

    with pytest.raises(asyncio.CancelledError):
        await releasing
    assert killed == [11]
    assert recorded == [[], [11]]


@pytest.mark.parametrize("from_record", [False, True])
async def test_first_save_marks_processes(*, from_record: bool) -> None:
    """If nothing after it is saved, a retry could not tell that they were not to be kept."""
    saves: list[str] = []

    def save(data: dict[str, Any]) -> None:
        if len(saves) == 2:
            msg = "disk full"
            raise OSError(msg)
        saves.append(data["sessions"]["h"]["state"])

    registry = SessionRegistry(on_change=save)
    registry.set_session("h", _TMUX_DATA, SessionType.TMUX)
    record = registry.get_session("h")
    assert record is not None
    session = await TmuxSession.from_registry_data(_TMUX_DATA, _seeing_transport(), registry)

    if from_record:
        call = TmuxSession.cleanup_record("h", record, _seeing_transport(), registry)
    else:
        call = session.terminate()
    with pytest.raises(SessionCleanupError):
        await call

    assert saves == ["active", "cleanup_pending"]
    left = registry.get_session("h")
    assert left is not None
    assert left["data"]["process_sessions"] == ProcessSessions().to_dict()


async def test_recorded_session_while_running(
    stubborn: subprocess.Popen[str],
) -> None:
    """A recorded session is found again while its process runs."""
    transport = LocalTransport()
    seen = await ProcessSessions.seen_now(transport, [stubborn.pid])
    recorded = ProcessSessions.from_record(seen.to_dict())

    assert await recorded.still_running(transport, "pgrep") == [stubborn.pid]

    stubborn.kill()
    stubborn.wait()

    # The last `sleep` of the shell belongs to the session too, and outlives the shell briefly.
    async def ended() -> bool:
        return await recorded.still_running(transport, "pgrep") == []

    await wait_until(ended, description="the recorded session to end")


@linux_commands
async def test_missing_proc_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry there could not tell a recorded process from a later one with its ID."""
    monkeypatch.setattr("diavlos.runtime.process_sessions._BOOT_ID", "/nonexistent/boot_id")

    with pytest.raises(TransportError, match="kill_children=False"):
        await ProcessSessions.seen_now(LocalTransport(), [11])


@pytest.mark.parametrize(
    ("change", "logged"),
    [({"seen_at": 1}, True), ({"boot_id": "another"}, False)],
    ids=["younger-processes", "rebooted"],
)
async def test_reused_id_is_left_alone(
    stubborn: subprocess.Popen[str],
    caplog: pytest.LogCaptureFixture,
    change: dict[str, Any],
    *,
    logged: bool,
) -> None:
    """The ID was given away if only younger processes have it, or the host rebooted."""
    seen = await ProcessSessions.seen_now(LocalTransport(), [stubborn.pid])

    found = await seen._replace(**change).still_running(LocalTransport(), "pgrep")

    assert found == []
    assert (str(stubborn.pid) in caplog.text) == logged


@pytest.mark.parametrize(
    "raw",
    [
        [],
        {"ids": [5]},
        {"ids": [0], "boot_id": "b", "seen_at": 1},
        {"ids": [True], "boot_id": "b", "seen_at": 1},
        {"ids": ["5; reboot"], "boot_id": "b", "seen_at": 1},
        {"ids": [5], "boot_id": "b", "seen_at": "1"},
    ],
)
def test_malformed_record_is_refused(raw: object) -> None:
    """The IDs go into a command that kills."""
    with pytest.raises(SessionSetupError, match="process sessions"):
        ProcessSessions.from_record(raw)
