# SPDX-License-Identifier: Apache-2.0
"""Tests that a dtach session keeps its socket, FIFO, and log in a directory of its own.

Every path is derived from the session handle, inside the session's private root, so no two
sessions share one and a record cannot point release at anything else.
"""

import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import patch

import pytest

from diavlos import DtachSession
from diavlos.command import Command
from diavlos.exceptions import (
    SessionCleanupError,
    SessionExecutionError,
    SessionSetupError,
    TransportError,
)
from diavlos.host_fallbacks import timeout_fallback
from diavlos.private_directory import private_directory_command
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.registry.schema import MAX_HANDLE_ID_LENGTH
from diavlos.runtime.dtach import DtachRuntime, DtachStartCommand
from diavlos.runtime.runtime import RuntimeStatus
from diavlos.session_root import SESSION_ROOT_FIELD, session_root_path
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, Transport
from tests.processes import linux_commands
from tests.unit.fakes import SHELLS, ShellTransport, active_record

ROOT = "/tmp/diavlos-session"
"""Prefix of every session root."""
PRESENT = "__DIAVLOS_DTACH_PRESENT__"
ABSENT = "__DIAVLOS_DTACH_ABSENT__"


class FakeTransport(Transport):
    """Transport that records every command and reports each dtach process as `alive`."""

    def __init__(self, *, alive: bool = True) -> None:
        self.commands: list[str] = []
        self.alive = alive

    async def run(self, command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        self.commands.append(rendered)
        if PRESENT in rendered:
            return PRESENT if self.alive else ABSENT
        return ""

    async def interactive(self, command: str) -> None:
        raise NotImplementedError

    async def push(self, local_path: str, remote_path: str) -> None:
        raise NotImplementedError

    async def pull(self, remote_path: str, local_path: str) -> None:
        raise NotImplementedError


def _record(registry: SessionRegistry, handle_id: str) -> dict[str, Any]:
    record = registry.get_session(handle_id)
    assert record is not None
    return record["data"]


def test_socket_path_fits() -> None:
    """AF_UNIX paths are limited to 104 bytes on macOS and 108 on Linux."""
    paths = DtachRuntime.session_paths(session_root_path("h" * MAX_HANDLE_ID_LENGTH), keep_log=True)

    assert len(paths.socket.encode()) < 104 - 20


def test_paths_derive_from_handle() -> None:
    paths = DtachRuntime.session_paths(session_root_path("handle"), keep_log=True)

    assert (paths.socket, paths.fifo, paths.log) == (
        f"{ROOT}-handle/dtach/socket",
        f"{ROOT}-handle/dtach/fifo",
        f"{ROOT}-handle/dtach/log",
    )
    assert DtachRuntime.session_paths(session_root_path("handle"), keep_log=False).log is None


async def test_sessions_have_own_directories() -> None:
    transport = FakeTransport()
    registry = SessionRegistry()

    first = await DtachSession.create(transport, registry, workspace="/w")
    second = await DtachSession.create(transport, registry, workspace="/w")

    assert first.handle_id != second.handle_id
    for session in (first, second):
        directory = f"{ROOT}-{session.handle_id}/dtach"
        assert session.socket_path == f"{directory}/socket"
        assert session.fifo_path == f"{directory}/fifo"
        assert _record(registry, session.handle_id)["runtime"] == {
            "socket": f"{directory}/socket",
            "state": "owned",
        }
        setup = private_directory_command(PurePosixPath(directory))
        assert any(command.startswith(setup) for command in transport.commands)


async def test_a_new_record_names_no_caller_path() -> None:
    registry = SessionRegistry()

    session = await DtachSession.create(FakeTransport(), registry, workspace="/w")

    data = _record(registry, session.handle_id)
    assert data["keep_log"] is False
    assert not {"socket_path", "fifo_path", "log_path"} & data.keys()


@pytest.mark.parametrize(
    "path",
    [
        "/tmp/other.sock",
        f"{ROOT}-other/dtach/socket",
        f"{ROOT}-h/dtach/../socket",
        "/home/user",
    ],
)
async def test_forged_path_is_refused(path: str) -> None:
    registry = SessionRegistry()
    session = await DtachSession.create(FakeTransport(), registry, workspace="/w")
    data = _record(registry, session.handle_id)
    data["runtime"]["socket"] = path
    registry.set_session(session.handle_id, data, SessionType.DTACH)
    transport = FakeTransport()

    with pytest.raises(SessionSetupError, match="derived"):
        await DtachRuntime.release(transport, registry, session.handle_id, data)

    assert transport.commands == []


async def test_status_uses_derived_socket() -> None:
    """Status probes the derived socket whatever the record says."""
    transport = FakeTransport()
    data = {
        "handle_id": "handle",
        "host": None,
        "workspace": "/w",
        "keep_log": False,
        SESSION_ROOT_FIELD: {"path": f"{ROOT}-handle", "state": "owned"},
        "session_root": {"path": "/tmp/diavlos-session-handle", "state": "planned"},
    }

    await DtachRuntime.status(data, transport)

    assert re.escape(f"{ROOT}-handle/dtach/socket") in transport.commands[0]


async def test_failed_release_keeps_directory() -> None:
    """A failed kill leaves the directory, so the session is not half removed."""

    class FailingKill(FakeTransport):
        async def run(self, command: str | Command) -> str:
            if "kill -s TERM" in str(command):
                msg = "kill failed"
                raise TransportError(msg)
            return await super().run(command)

    registry = SessionRegistry()
    session = await DtachSession.create(FakeTransport(), registry, workspace="/w")
    transport = FailingKill()

    with pytest.raises(TransportError):
        await DtachRuntime.release(
            transport, registry, session.handle_id, _record(registry, session.handle_id)
        )

    assert not any(command.startswith("rm") for command in transport.commands)
    assert _record(registry, session.handle_id)["runtime"]["state"] == "owned"


async def test_retry_removes_directory() -> None:
    """The directory has no state of its own, so a release after the kill still removes it."""
    registry = SessionRegistry()
    session = await DtachSession.create(FakeTransport(), registry, workspace="/w")
    data = _record(registry, session.handle_id)
    data["runtime"]["state"] = "released"
    transport = FakeTransport()

    await DtachRuntime.release(transport, registry, session.handle_id, data)

    assert transport.commands == [
        DtachRuntime._remove_root_command(session_root_path(session.handle_id))
    ]


async def test_log_is_captured() -> None:
    """`keep_log` tees into the derived log and `capture_output` reads it."""
    transport = FakeTransport()
    registry = SessionRegistry()

    session = await DtachSession.create(transport, registry, workspace="/w", keep_log=True)

    log = f"{ROOT}-{session.handle_id}/dtach/log"
    assert _record(registry, session.handle_id)["keep_log"] is True
    assert any(f"tee -a {log}" in command for command in transport.commands)
    transport.commands.clear()
    await session.capture_output(lines=5)
    assert transport.commands == [f"tail -n 5 -- {log}"]

    rebuilt = await DtachSession.from_registry_data(
        _record(registry, session.handle_id), transport, registry
    )
    assert rebuilt.log_path == log


async def test_capture_output_without_log() -> None:
    session = await DtachSession.create(FakeTransport(), SessionRegistry(), workspace="/w")

    with pytest.raises(SessionExecutionError, match="keep_log=True"):
        await session.capture_output()


async def test_start_command_paths() -> None:
    transport = FakeTransport()

    session = await DtachSession.create(transport, SessionRegistry(), workspace="/w")

    directory = f"{ROOT}-{session.handle_id}/dtach"
    assert (
        DtachStartCommand(
            f"{directory}/socket",
            f"{directory}/fifo",
            "/bin/bash",
            ended=f"{directory}/ended",
            owner=session.handle_id,
        ).render()
        in transport.commands
    )


class SetupOnlyTransport(LocalTransport):
    """Local transport running every setup snippet for real but never starting dtach."""

    async def run(self, command: str | Command) -> str:
        if isinstance(command, DtachStartCommand):
            return ""
        return await super().run(command)


@pytest.fixture
def local_prefix(local_session_root: Path) -> Path:
    return local_session_root


@pytest.mark.usefixtures("permissive_umask")
async def test_created_files_are_private(local_prefix: Path) -> None:
    """Creation makes the root directory FIFO and log private."""
    registry = SessionRegistry()

    session = await DtachSession.create(
        SetupOnlyTransport(), registry, workspace=str(local_prefix.parent), keep_log=True
    )

    session_root = Path(f"{local_prefix}{session.handle_id}")
    directory = session_root / "dtach"
    assert stat.S_IMODE(session_root.stat().st_mode) == 0o700
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_ISFIFO((directory / "fifo").stat().st_mode)
    assert stat.S_IMODE((directory / "fifo").stat().st_mode) == 0o600
    assert stat.S_ISREG((directory / "log").stat().st_mode)
    assert stat.S_IMODE((directory / "log").stat().st_mode) == 0o600

    await session.terminate()

    assert not session_root.exists()


async def test_create_refuses_exposed_root(local_prefix: Path) -> None:
    session_root = Path(f"{local_prefix}new-handle")
    session_root.mkdir(mode=0o755)
    session_root.chmod(0o755)
    registry = SessionRegistry()
    transport = SetupOnlyTransport()

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(SessionSetupError, match="dtach"),
    ):
        await DtachSession.create(transport, registry, workspace=str(local_prefix.parent))

    assert not (session_root / "dtach").exists()
    assert registry.list_sessions(include_incomplete=True) == []


async def _local_session(registry: SessionRegistry, **kwargs: Any) -> tuple[DtachSession, Path]:
    session = await DtachSession.create(SetupOnlyTransport(), registry, workspace="/w", **kwargs)
    return session, Path(str(session_root_path(session.handle_id)))


async def test_release_does_not_descend(
    local_prefix: Path,
) -> None:
    """A mount below the root must not be emptied by release; rmdir refuses it instead."""
    registry = SessionRegistry()
    session, session_root = await _local_session(registry)
    mounted = session_root / "dtach" / "mounted"
    mounted.mkdir()
    (mounted / "caller-file").write_text("keep me")

    with pytest.raises(SessionCleanupError):
        await session.terminate()

    assert (mounted / "caller-file").read_text() == "keep me"
    assert not (session_root / "dtach" / "fifo").exists()


async def test_release_spares_foreign_root(
    local_prefix: Path,
) -> None:
    """A name re-created after an earlier release holds nothing of the session."""
    registry = SessionRegistry()
    session, session_root = await _local_session(registry)
    data = _record(registry, session.handle_id)
    await DtachRuntime.release(LocalTransport(), registry, session.handle_id, data)
    session_root.rmdir()
    target = local_prefix.parent / "elsewhere"
    target.mkdir()
    (target / "dtach").mkdir()
    (target / "dtach" / "fifo").write_text("keep me")
    session_root.symlink_to(target)

    await DtachRuntime.release(LocalTransport(), registry, session.handle_id, data)

    assert (target / "dtach" / "fifo").read_text() == "keep me"
    assert session_root.is_symlink()


async def test_untouched_host_runs_nothing() -> None:
    """A creation stopped before acquiring leaves nothing on the host to remove."""
    registry = SessionRegistry()
    session = await DtachSession.create(FakeTransport(), registry, workspace="/w")
    data = _record(registry, session.handle_id)
    data["runtime"]["state"] = "planned"
    transport = FakeTransport()

    await DtachRuntime.release(transport, registry, session.handle_id, data)

    assert transport.commands == []


FAKE_DTACH = """\
import os, signal, time
if os.environ["FAKE_DTACH_MODE"] == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", flush=True)
time.sleep(60)
"""


@pytest.fixture
def fast_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the wait after SIGKILL, so that a kill that fails returns quickly."""
    monkeypatch.setattr(DtachRuntime, "_stop_polls", 5)
    monkeypatch.setattr(DtachRuntime, "_stop_poll_seconds", 0.05)


@contextmanager
def _fake_dtach(
    tmp_path: Path, *, ignore_term: bool
) -> Iterator[tuple[str, subprocess.Popen[str]]]:
    """Run a process whose command line the kill pattern matches, and yield its socket."""
    script = tmp_path / "dtach"
    script.write_text(FAKE_DTACH)
    # `%s` checks that the path never reaches a printf format.
    socket = str(tmp_path / "so%sck")
    mode = "ignore" if ignore_term else "default"
    process = subprocess.Popen(
        [sys.executable, str(script), "-n", socket],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "FAKE_DTACH_MODE": mode},
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline() == "ready\n"
        yield socket, process
    finally:
        process.kill()
        process.wait()


async def test_a_release_ends_what_outlives_the_shell(tmp_path: Path) -> None:
    """The mark of an ended shell ends the session, but not the dtach process."""
    transport = LocalTransport()
    with _fake_dtach(tmp_path, ignore_term=False) as (socket, _):
        assert await DtachRuntime.probe(transport, socket) is RuntimeStatus.PRESENT

        (tmp_path / "ended").touch()

        assert await DtachRuntime.probe(transport, socket) is RuntimeStatus.ABSENT
        assert await DtachRuntime.needs_kill(transport, socket)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("ignore_term", [False, True])
@pytest.mark.usefixtures("fast_stop")
async def test_kill_waits_for_exit(tmp_path: Path, shell: str, *, ignore_term: bool) -> None:
    """SIGTERM ends a process that heeds it; one that ignores it gets SIGKILL."""
    # The grace period lets a process that heeds SIGTERM exit before SIGKILL is sent.
    stop_timeout = 0 if ignore_term else 1
    with _fake_dtach(tmp_path, ignore_term=ignore_term) as (socket, process):
        done = subprocess.run(
            [shell, "-c", DtachRuntime._kill_command(socket, stop_timeout)],
            capture_output=True,
            text=True,
            check=False,
        )

        assert done.returncode == 0, done.stderr
        assert process.wait(timeout=5) == (-signal.SIGKILL if ignore_term else -signal.SIGTERM)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.usefixtures("fast_stop")
async def test_kill_fails_while_alive(
    tmp_path: Path, shell: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process still running after SIGKILL fails the kill; it is never assumed gone."""
    monkeypatch.setattr(DtachRuntime, "signal_command", lambda *_: "true")
    with _fake_dtach(tmp_path, ignore_term=True) as (socket, process):
        done = subprocess.run(
            [shell, "-c", DtachRuntime._kill_command(socket, 0)],
            capture_output=True,
            text=True,
            check=False,
        )

        assert done.returncode == 1
        assert done.stderr == f"dtach process for {socket} survived SIGKILL\n"
        assert process.poll() is None


@pytest.fixture
def matched_by_another_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Have `pgrep -f` also match process 1, as if its command line imitated dtach."""
    if Path("/proc/1").stat().st_uid == os.getuid():
        pytest.skip("process 1 belongs to this user")
    pgrep = tmp_path / "pgrep"
    pgrep.write_text('#!/bin/sh\n[ "$1" != -f ] || echo 1\npgrep "$@" || [ "$1" = -f ]\n')
    pgrep.chmod(0o755)
    monkeypatch.setattr(DtachRuntime, "pgrep_executable", str(pgrep))


@linux_commands
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.usefixtures("fast_stop", "matched_by_another_user")
async def test_kill_ignores_other_users(tmp_path: Path, shell: str) -> None:
    """Every local user can see the socket path, and start a process that names it."""
    with _fake_dtach(tmp_path, ignore_term=False) as (socket, process):
        transport = ShellTransport(shell)
        assert await DtachRuntime.probe(transport, socket) is RuntimeStatus.PRESENT

        await DtachRuntime.kill(transport, socket, stop_timeout=1)

        assert process.wait(timeout=5) == -signal.SIGTERM
        assert await DtachRuntime.probe(transport, socket) is RuntimeStatus.ABSENT


@linux_commands
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.usefixtures("fast_stop", "matched_by_another_user")
def test_kill_signals_own_processes(tmp_path: Path, shell: str) -> None:
    """A session user who is root could end it."""
    signaled = tmp_path / "signaled"
    record = f'kill() {{ echo "$2 $3" >>{shlex.quote(str(signaled))}; }}'
    with _fake_dtach(tmp_path, ignore_term=True) as (socket, process):
        subprocess.run(
            [shell, "-c", f"{record}; {DtachRuntime._kill_command(socket, 0)}"],
            capture_output=True,
            check=False,
        )

        assert signaled.read_text().splitlines() == [f"TERM {process.pid}", f"KILL {process.pid}"]


@linux_commands
@pytest.mark.parametrize("shell", SHELLS)
async def test_probe_needs_process_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """A release would leave the process running if the probe called it absent."""
    grep = tmp_path / "grep"
    grep.write_text("#!/bin/sh\nexit 2\n")
    grep.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    with (
        _fake_dtach(tmp_path, ignore_term=False) as (socket, _process),
        pytest.raises(TransportError),
    ):
        await DtachRuntime.probe(ShellTransport(shell), socket)


@linux_commands
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.usefixtures("matched_by_another_user")
async def test_children_of_other_users(shell: str) -> None:
    """The children of process 1 are not processes that the session started."""
    data = {"handle_id": "no-such-session", **active_record("no-such-session")["data"]}

    assert await DtachRuntime.process_sessions(data, ShellTransport(shell)) == []


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.usefixtures("fast_stop")
async def test_kill_reports_sigkill_failure(tmp_path: Path, shell: str) -> None:
    """A failed SIGKILL is reported as such, not as a process that survived it."""
    # A function stands in for the `kill` of the shell.
    refuse_kill = '[ "$2" != KILL ]'
    with _fake_dtach(tmp_path, ignore_term=True) as (socket, process):
        done = subprocess.run(
            [shell, "-c", f"kill() {{ {refuse_kill}; }}; {DtachRuntime._kill_command(socket, 0)}"],
            capture_output=True,
            text=True,
            check=False,
        )

        assert done.returncode == 1
        assert "survived" not in done.stderr
        assert process.poll() is None


def test_kill_fails_when_the_probe_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe that cannot tell whether the process runs is not read as an exit."""
    monkeypatch.setattr(DtachRuntime, "pgrep_executable", "false-pgrep-that-is-not-installed")

    done = subprocess.run(
        ["sh", "-c", DtachRuntime._kill_command("/tmp/diavlos-test-no-such-socket")],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode not in {0, 1}


async def test_surviving_process_stays_pending() -> None:
    """Release fails without removing a file, so cleanup can be retried."""

    class Survives(FakeTransport):
        async def run(self, command: str | Command) -> str:
            if "kill -s TERM" in str(command):
                msg = "dtach process survived SIGKILL"
                raise TransportError(msg)
            return await super().run(command)

    registry = SessionRegistry()
    transport = Survives()
    session = await DtachSession.create(transport, registry, workspace="/w")
    transport.commands.clear()

    with pytest.raises(SessionCleanupError):
        await session.terminate()

    assert not any("rm " in command or "rmdir" in command for command in transport.commands)
    record = registry.get_session(session.handle_id)
    assert record is not None
    assert record["state"] == SessionRecordState.CLEANUP_PENDING
    assert record["data"]["runtime"]["state"] == "owned"


async def test_slow_probes_keep_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pgrep = shutil.which(DtachRuntime.pgrep_executable)
    assert pgrep is not None
    slow_pgrep = tmp_path / "slow-pgrep"
    slow_pgrep.write_text(f'#!/bin/sh\nsleep 0.35\nexec {shlex.quote(pgrep)} "$@"\n')
    slow_pgrep.chmod(0o755)
    monkeypatch.setattr(DtachRuntime, "pgrep_executable", str(slow_pgrep))

    with _fake_dtach(tmp_path, ignore_term=True) as (socket, process):
        started = time.monotonic()
        done = subprocess.run(
            ["sh", "-c", DtachRuntime._kill_command(socket, 1)],
            capture_output=True,
            text=True,
            check=False,
            timeout=8,
        )
        elapsed = time.monotonic() - started

        assert done.returncode == 0, done.stderr
        assert process.wait(timeout=5) == -signal.SIGKILL
        assert 1 <= elapsed < 3


def test_probe_timeout_sends_no_sigkill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe timeout is reported without sending SIGKILL."""
    pgrep = tmp_path / "pgrep"
    pgrep.write_text("#!/bin/sh\nexit 124\n")
    pgrep.chmod(0o755)
    killed = tmp_path / "killed"
    monkeypatch.setattr(DtachRuntime, "pgrep_executable", str(pgrep))
    monkeypatch.setattr(
        DtachRuntime,
        "signal_command",
        lambda _pattern, name: f"touch {shlex.quote(str(killed))}" if name == "KILL" else "true",
    )

    done = subprocess.run(
        ["sh", "-c", DtachRuntime._kill_command("/s.sock", 1)],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert done.returncode not in {0, 1}
    assert not killed.exists()


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.usefixtures("fast_stop")
async def test_zero_timeout_sends_sigkill(tmp_path: Path, shell: str) -> None:
    """With no grace period, SIGKILL follows SIGTERM without a probe between them."""
    with _fake_dtach(tmp_path, ignore_term=True) as (socket, process):
        done = subprocess.run(
            [shell, "-c", DtachRuntime._kill_command(socket, 0)],
            capture_output=True,
            text=True,
            check=False,
        )

        assert done.returncode == 0, done.stderr
        assert process.wait(timeout=5) == -signal.SIGKILL


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.usefixtures("fast_stop")
async def test_kill_with_the_timeout_of_busybox(
    tmp_path: Path, shell: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BusyBox reports a limit that ran out with 143, and `SIGKILL` must follow all the same."""
    program = tmp_path / "timeout"
    program.write_text(
        f'#!/bin/sh\n{timeout_fallback("timeout")}timeout "$@"; status=$?; '
        "[ $status -ne 124 ] || exit 143; exit $status\n"
    )
    program.chmod(0o755)
    monkeypatch.setattr(DtachRuntime, "timeout_executable", str(program))
    with _fake_dtach(tmp_path, ignore_term=True) as (socket, process):
        done = subprocess.run(
            [shell, "-c", DtachRuntime._kill_command(socket, 1)],
            capture_output=True,
            text=True,
            check=False,
        )

        assert done.returncode == 0, done.stderr
        assert process.wait(timeout=5) == -signal.SIGKILL
