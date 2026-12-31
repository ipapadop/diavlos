# SPDX-License-Identifier: Apache-2.0
"""The example custom backend, on a real shell of the local machine."""

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any, Self

import pytest

from diavlos import (
    AutomaticRequest,
    Diavlos,
    NoUsableToolError,
    SessionCleanupError,
    SessionExecutionError,
    SessionFactory,
    SessionRegistry,
    TransportError,
)
from diavlos.runtime import RuntimeStatus
from diavlos.runtime.dtach import DtachRuntime
from diavlos.runtime.screen import ScreenRuntime
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.session.lifecycle import create_session
from diavlos.session_root import session_root_path
from diavlos.transport import LocalTransport, Transport
from examples import custom_backend as example_custom_backend
from examples.custom_backend import SESSION_TYPE, FifoShellRuntime, FifoShellSession
from tests.processes import linux_commands

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("sh", "tail", "mkfifo", "pgrep")),
    reason="the FIFO shell backend needs sh, tail, mkfifo, and pgrep",
)


@pytest.fixture
def diavlos(local_session_root: Path) -> Diavlos:
    return Diavlos(LocalTransport(), SessionFactory())


async def test_public_entry_point(diavlos: Diavlos, local_session_root: Path) -> None:
    """A custom backend runs through the public entry point."""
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


@pytest.mark.usefixtures("custom_types")
async def test_automatic_session(
    diavlos: Diavlos, local_session_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A custom type that opts in is picked if no built-in tool works. One that doesn't never is."""
    for runtime in (TmuxRuntime, ScreenRuntime, DtachRuntime):
        monkeypatch.setattr(runtime, "executable", "no-such-program")

    with pytest.raises(NoUsableToolError) as excinfo:
        await diavlos.create_auto_session(workspace=str(tmp_path))
    assert excinfo.value.tools == [
        ("tmux", "not installed"),
        ("screen", "not installed"),
        ("dtach", "not installed"),
    ]

    class AutomaticRuntime(FifoShellRuntime):
        session_type = "automatic-fifo"

    class AutomaticSession(FifoShellSession):
        runtime_class = AutomaticRuntime
        automatic = True

        @classmethod
        async def create(
            cls, transport: Transport, registry: SessionRegistry, *, host: str | None = None
        ) -> Self:
            handle_id = await create_session(AutomaticRuntime(transport, registry, host=host))
            return cls(transport, handle_id=handle_id, host=host, registry=registry)

        @classmethod
        def automatic_options(cls, request: AutomaticRequest) -> dict[str, Any]:
            return {}

    SessionFactory.register("automatic-fifo", AutomaticSession)
    session = await diavlos.create_auto_session(workspace=str(tmp_path))
    try:
        assert isinstance(session, AutomaticSession)
        record = diavlos.registry.get_session(session.handle_id)
        assert record["type"] == session.session_type == "automatic-fifo"
        assert (await session.exec_cmd("printf ok", timeout=30)).stdout == "ok"
    finally:
        await session.terminate()

    assert diavlos.registry.list_sessions(include_incomplete=True) == []


async def test_rebuild_and_terminate(diavlos: Diavlos, local_session_root: Path) -> None:
    """A custom backend is rebuilt and terminated from a stored registry."""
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


async def test_reconcile_vanished_runtime(diavlos: Diavlos, local_session_root: Path) -> None:
    """Reconcile releases a custom session whose runtime vanished."""
    session = await diavlos.create_session(SESSION_TYPE)
    fifo = str(FifoShellRuntime.fifo_path(session.handle_id))
    await FifoShellRuntime.kill(diavlos.transport, fifo)

    report = await diavlos.reconcile()

    assert report.released == [session.handle_id]
    assert not Path(session_root_path(session.handle_id)).exists()


@linux_commands
async def test_other_user_process(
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


async def test_failed_probe(diavlos: Diavlos, monkeypatch: pytest.MonkeyPatch) -> None:
    session = await diavlos.create_session(SESSION_TYPE)
    fifo = str(FifoShellRuntime.fifo_path(session.handle_id))
    try:
        with monkeypatch.context() as patched:
            patched.setattr(FifoShellRuntime, "pgrep_executable", "no-such-pgrep")
            with pytest.raises(TransportError):
                await FifoShellRuntime.kill(diavlos.transport, fifo)
    finally:
        await session.terminate()


async def test_foreign_fifo_is_refused(
    diavlos: Diavlos,
) -> None:
    """Release refuses a record that names the FIFO of another session."""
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


async def test_umask_is_kept(diavlos: Diavlos) -> None:
    session = await diavlos.create_session(SESSION_TYPE)
    try:
        assert (await session.exec_cmd("umask", timeout=30)).stdout == await diavlos.transport.run(
            "umask"
        )
    finally:
        await session.terminate()


async def test_ended_shell_does_not_block(
    diavlos: Diavlos, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command for a shell that is gone fails instead of blocking."""
    monkeypatch.setattr(FifoShellRuntime, "send_seconds", 1)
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
