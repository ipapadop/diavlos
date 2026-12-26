# SPDX-License-Identifier: MIT
"""The example custom backend, on a real shell of the local machine."""

import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest

from diavlos import (
    Diavlos,
    SessionCleanupError,
    SessionExecutionError,
    SessionFactory,
    SessionRegistry,
    TransportError,
)
from diavlos.runtime import RuntimeStatus
from diavlos.session_root import session_root_path
from diavlos.transport import LocalTransport
from examples import custom_backend as example_custom_backend
from examples.custom_backend import SESSION_TYPE, FifoShellRuntime, FifoShellSession

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("sh", "tail", "mkfifo", "pgrep", "timeout")),
    reason="the FIFO shell backend needs sh, tail, mkfifo, pgrep, and timeout",
)


@pytest.fixture
def diavlos(local_session_root: Path) -> Diavlos:
    return Diavlos(LocalTransport(), SessionFactory())


async def test_a_custom_backend_runs_through_the_public_entry_point(
    diavlos: Diavlos, local_session_root: Path
) -> None:
    session = await diavlos.create_session(SESSION_TYPE, user_data={"owner": "me"})
    root = Path(session_root_path(session.handle_id))
    try:
        assert isinstance(session, FifoShellSession)
        assert (root / SESSION_TYPE / "fifo").is_fifo()
        assert await session.runtime_status() is RuntimeStatus.PRESENT
        record = diavlos.registry.get_session(session.handle_id)
        assert record["type"] == SESSION_TYPE
        assert record["user_data"] == {"owner": "me"}

        (await session.exec_cmd("kept=value", timeout=30)).check()
        result = await session.exec_cmd('echo "$kept"; echo oops >&2; (exit 3)', timeout=30)
        assert (result.exit_code, result.stdout, result.stderr) == (3, "value\n", "oops\n")
        scoped = await session.exec_cmd('echo "$PWD $NAME"', cwd="/", env={"NAME": "n"}, timeout=30)
        assert scoped.stdout == "/ n\n"

        with pytest.raises(SessionExecutionError, match="keeps no output"):
            await session.capture_output()
        with pytest.raises(SessionExecutionError, match="no terminal"):
            await session.interactive_shell()
    finally:
        await session.terminate()

    assert await FifoShellRuntime.status({"handle_id": session.handle_id}, diavlos.transport) is (
        RuntimeStatus.ABSENT
    )
    assert not root.exists()
    assert diavlos.registry.list_sessions(include_incomplete=True) == []


async def test_a_custom_backend_is_rebuilt_and_terminated_from_a_stored_registry(
    diavlos: Diavlos, local_session_root: Path
) -> None:
    session = await diavlos.create_session(SESSION_TYPE)
    stored = json.loads(json.dumps(diavlos.registry.data))
    later = Diavlos(diavlos.transport, SessionFactory(), registry=SessionRegistry(stored))
    try:
        rebuilt = await later.get_session(session.handle_id)
        assert isinstance(rebuilt, FifoShellSession)
        assert (await rebuilt.exec_cmd("printf ok", timeout=30)).stdout == "ok"
    finally:
        await later.terminate_session(session.handle_id)

    assert not Path(session_root_path(session.handle_id)).exists()
    assert later.registry.list_sessions(include_incomplete=True) == []


async def test_reconcile_releases_a_custom_session_whose_runtime_vanished(
    diavlos: Diavlos, local_session_root: Path
) -> None:
    session = await diavlos.create_session(SESSION_TYPE)
    fifo = str(FifoShellRuntime.fifo_path(session.handle_id))
    await FifoShellRuntime.kill(diavlos.transport, fifo)

    report = await diavlos.reconcile()

    assert report.released == [session.handle_id]
    assert not Path(session_root_path(session.handle_id)).exists()


async def test_a_process_of_another_user_does_not_count_as_the_runtime(
    diavlos: Diavlos, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every local user can start a process whose command line names the FIFO."""
    if Path("/proc/1").stat().st_uid == os.getuid():
        pytest.skip("process 1 belongs to this user")
    pgrep = tmp_path / "pgrep"
    pgrep.write_text('#!/bin/sh\necho 1\npgrep "$@" || :\n')
    pgrep.chmod(0o755)
    monkeypatch.setattr(FifoShellRuntime, "pgrep_executable", str(pgrep))
    monkeypatch.setattr(FifoShellRuntime, "_stop_polls", 10)
    session = await diavlos.create_session(SESSION_TYPE)

    await session.terminate()

    assert await FifoShellRuntime.status({"handle_id": session.handle_id}, diavlos.transport) is (
        RuntimeStatus.ABSENT
    )


async def test_a_failed_probe_is_not_read_as_a_stopped_runtime(
    diavlos: Diavlos, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await diavlos.create_session(SESSION_TYPE)
    fifo = str(FifoShellRuntime.fifo_path(session.handle_id))
    try:
        with monkeypatch.context() as patched:
            patched.setattr(FifoShellRuntime, "pgrep_executable", "no-such-pgrep")
            with pytest.raises(TransportError):
                await FifoShellRuntime.kill(diavlos.transport, fifo)
    finally:
        await session.terminate()


async def test_release_refuses_a_record_that_names_the_fifo_of_another_session(
    diavlos: Diavlos,
) -> None:
    first = await diavlos.create_session(SESSION_TYPE)
    second = await diavlos.create_session(SESSION_TYPE)
    try:
        other = str(FifoShellRuntime.fifo_path(second.handle_id))
        diavlos.registry.update_session_data(
            first.handle_id, {"runtime": {"fifo": other, "state": "owned"}}
        )

        with pytest.raises(SessionCleanupError):
            await diavlos.terminate_session(first.handle_id)

        assert await second.runtime_status() is RuntimeStatus.PRESENT
        assert await first.runtime_status() is RuntimeStatus.PRESENT
    finally:
        own = str(FifoShellRuntime.fifo_path(first.handle_id))
        diavlos.registry.update_session_data(
            first.handle_id, {"runtime": {"fifo": own, "state": "owned"}}
        )
        await diavlos.terminate_session(first.handle_id)
        await second.terminate()


async def test_a_command_keeps_the_umask_of_the_transport(diavlos: Diavlos) -> None:
    session = await diavlos.create_session(SESSION_TYPE)
    try:
        assert (await session.exec_cmd("umask", timeout=30)).stdout == await diavlos.transport.run(
            "umask"
        )
    finally:
        await session.terminate()


async def test_a_command_for_a_shell_that_is_gone_fails_instead_of_blocking(
    diavlos: Diavlos, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FifoShellRuntime, "_send_seconds", 1)
    session = await diavlos.create_session(SESSION_TYPE)
    try:
        await FifoShellRuntime.kill(
            diavlos.transport, str(FifoShellRuntime.fifo_path(session.handle_id))
        )

        with pytest.raises(TransportError):
            await session.run_cmd("echo never")
    finally:
        await session.terminate()


@pytest.mark.usefixtures("local_session_root")
def test_the_custom_backend_example_runs(capsys: pytest.CaptureFixture[str]) -> None:
    asyncio.run(example_custom_backend.main())

    output = capsys.readouterr().out
    assert "Exit code 0: hello from " in output
    assert "Reconnected to a FifoShellSession: hello again" in output
    assert "Terminated the session" in output
