# SPDX-License-Identifier: MIT
"""Tests for the private root that holds every working file of a session."""

import stat
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from diavlos import DtachSession, TmuxSession
from diavlos.command import Command, CommandResult
from diavlos.exceptions import (
    MountSetupError,
    SessionCleanupError,
    SessionSetupError,
    TransportError,
)
from diavlos.mount import MountManager
from diavlos.private_directory import private_root_command
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.runtime.dtach import DtachStartCommand
from diavlos.session import Session, SessionLifecycle
from diavlos.session_root import SESSION_ROOT_FIELD, SessionRoot, session_root_path
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, Transport
from tests.diavlos.fakes import SHELLS

HANDLE = "handle"


def _seed(
    registry: SessionRegistry,
    *,
    state: ResourceState | None = None,
    path: str | None = None,
    record_state: SessionRecordState = SessionRecordState.ACTIVE,
) -> None:
    """Record a tmux session and its session root, which is planned if `state` is None."""
    data: dict[str, Any] = {
        "handle_id": HANDLE,
        "host": None,
        "session_name": "work",
        "workspace": "/w",
        "runtime": {"session_name": "work", "state": "planned"},
        "session_root": {"path": f"/tmp/diavlos-session-{HANDLE}", "state": "planned"},
    }
    if state is not None:
        root = path if path is not None else str(session_root_path(HANDLE))
        data[SESSION_ROOT_FIELD] = {"path": root, "state": state.value}
    registry.set_session(HANDLE, data, SessionType.TMUX, state=record_state)


def _recorded_state(registry: SessionRegistry) -> str:
    record = registry.get_session(HANDLE)
    assert record is not None
    return record["data"][SESSION_ROOT_FIELD]["state"]


class StateCapturingTransport(LocalTransport):
    """Local transport noting the recorded root state each time a command runs."""

    def __init__(self, registry: SessionRegistry) -> None:
        super().__init__()
        self.registry = registry
        self.states: list[str] = []

    async def run(self, command: str | Command) -> str:
        self.states.append(_recorded_state(self.registry))
        return await super().run(command)


@pytest.mark.usefixtures("permissive_umask")
async def test_create_records_the_root_acquiring_before_making_it_private(
    local_session_root: Path,
) -> None:
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.PLANNED)
    transport = StateCapturingTransport(registry)

    await SessionRoot(transport, registry, HANDLE).create()

    root = Path(f"{local_session_root}{HANDLE}")
    assert transport.states == ["acquiring"]
    assert _recorded_state(registry) == "owned"
    assert stat.S_IMODE(root.lstat().st_mode) == 0o700


async def test_create_refuses_a_root_others_can_reach(local_session_root: Path) -> None:
    """Another user who learned the handle cannot have the session use their directory."""
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.PLANNED)
    root = Path(f"{local_session_root}{HANDLE}")
    root.mkdir()
    root.chmod(0o755)

    with pytest.raises(TransportError, match="not a private directory"):
        await SessionRoot(LocalTransport(), registry, HANDLE).create()

    assert _recorded_state(registry) == "acquiring"
    assert list(root.iterdir()) == []


async def test_create_refuses_a_symlinked_root(local_session_root: Path) -> None:
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.PLANNED)
    target = local_session_root.parent / "elsewhere"
    target.mkdir(mode=0o700)
    Path(f"{local_session_root}{HANDLE}").symlink_to(target)

    with pytest.raises(TransportError, match="not a private directory"):
        await SessionRoot(LocalTransport(), registry, HANDLE).create()


async def _created_root(local_session_root: Path, registry: SessionRegistry) -> Path:
    _seed(registry, state=ResourceState.PLANNED)
    await SessionRoot(LocalTransport(), registry, HANDLE).create()
    return Path(f"{local_session_root}{HANDLE}")


async def test_release_removes_the_spool_the_staging_and_the_root(local_session_root: Path) -> None:
    registry = SessionRegistry()
    root = await _created_root(local_session_root, registry)
    for name in ("exec", "docker"):
        (root / name / "left-by-a-killed-command").mkdir(parents=True)
        (root / name / "left-by-a-killed-command" / "out").write_text("x")

    await SessionRoot(LocalTransport(), registry, HANDLE).release()

    assert not root.exists()
    assert _recorded_state(registry) == "released"


async def test_release_never_descends_into_what_was_not_released(local_session_root: Path) -> None:
    """A mount that could not be released keeps its files; the root is left and reported."""
    registry = SessionRegistry()
    root = await _created_root(local_session_root, registry)
    mounted = root / "mounts" / "0"
    mounted.mkdir(parents=True)
    (mounted / "caller-file").write_text("keep me")

    with pytest.raises(TransportError):
        await SessionRoot(LocalTransport(), registry, HANDLE).release()

    assert (mounted / "caller-file").read_text() == "keep me"
    assert _recorded_state(registry) == "owned"


async def test_release_leaves_a_root_that_is_not_a_directory_of_this_user(
    local_session_root: Path,
) -> None:
    """A name re-created after /tmp was cleaned holds nothing of the session."""
    registry = SessionRegistry()
    root = await _created_root(local_session_root, registry)
    root.rmdir()
    target = local_session_root.parent / "elsewhere"
    (target / "exec").mkdir(parents=True)
    (target / "exec" / "file").write_text("keep me")
    root.symlink_to(target)

    await SessionRoot(LocalTransport(), registry, HANDLE).release()

    assert (target / "exec" / "file").read_text() == "keep me"
    assert root.is_symlink()
    assert _recorded_state(registry) == "released"


@pytest.mark.parametrize("state", [ResourceState.PLANNED, ResourceState.RELEASED])
async def test_release_runs_nothing_when_the_record_proves_no_root(state: ResourceState) -> None:
    """A planned root was never made, and a released one is gone."""
    registry = SessionRegistry()
    _seed(registry, state=state)
    transport = MagicMock(spec=Transport)

    await SessionRoot(transport, registry, HANDLE).release()

    transport.run.assert_not_called()


async def test_release_refuses_a_record_naming_another_path() -> None:
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.OWNED, path="/home/user")
    transport = MagicMock(spec=Transport)

    with pytest.raises(SessionSetupError, match="session root"):
        await SessionRoot(transport, registry, HANDLE).release()

    transport.run.assert_not_called()


class FakeRoot:
    """Stand-in for a session root that records when it is released."""

    path = PurePosixPath("/tmp/diavlos-session-handle")

    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def release(self) -> None:
        self.events.append("root")


class FakeMounts:
    def __init__(self, events: list[str], error: Exception | None = None) -> None:
        self.events = events
        self.error = error

    async def release_all(self) -> None:
        self.events.append("mounts")
        if self.error is not None:
            raise self.error


async def test_cleanup_removes_the_root_after_the_runtime_and_mounts() -> None:
    events: list[str] = []
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.OWNED)
    lifecycle = SessionLifecycle(
        registry,
        mount_manager=FakeMounts(events),  # type: ignore[arg-type]
        session_root=FakeRoot(events),  # type: ignore[arg-type]
    )

    async def release_runtime() -> None:
        events.append("runtime")

    await lifecycle.terminate(HANDLE, release_runtime)

    assert events == ["runtime", "mounts", "root"]
    assert registry.get_session(HANDLE) is None


@pytest.mark.parametrize("failing", ["runtime", "mounts"])
async def test_cleanup_keeps_the_root_while_anything_in_it_is_unreleased(failing: str) -> None:
    """A running session may still write into the root, and a mount needs its directory."""
    events: list[str] = []
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.OWNED)

    async def release_runtime() -> None:
        events.append("runtime")
        if failing == "runtime":
            msg = "kill failed"
            raise TransportError(msg)

    error = TransportError("unmount failed") if failing == "mounts" else None
    lifecycle = SessionLifecycle(
        registry,
        mount_manager=FakeMounts(events, error),  # type: ignore[arg-type]
        session_root=FakeRoot(events),  # type: ignore[arg-type]
    )

    with pytest.raises(SessionCleanupError):
        await lifecycle.terminate(HANDLE, release_runtime)

    assert "root" not in events
    assert registry.get_session(HANDLE) is not None


async def test_cleanup_reports_a_root_it_could_not_remove_and_keeps_the_record(
    local_session_root: Path,
) -> None:
    registry = SessionRegistry()
    root = await _created_root(local_session_root, registry)
    (root / "mounts" / "0").mkdir(parents=True)
    lifecycle = SessionLifecycle(
        registry, session_root=SessionRoot(LocalTransport(), registry, HANDLE)
    )

    with pytest.raises(SessionCleanupError) as raised:
        await lifecycle.terminate(HANDLE, None)

    (failure,) = raised.value.failures
    assert (failure["phase"], failure["locator"]) == ("session_root", str(root))
    assert registry.get_session(HANDLE) is not None
    assert (root / "mounts" / "0").is_dir()


@pytest.mark.parametrize("root_state", [ResourceState.ACQUIRING, ResourceState.OWNED])
async def test_a_crashed_creation_is_cleaned_up_from_its_record(
    local_session_root: Path, root_state: ResourceState
) -> None:
    """A process that died after recording the root leaves enough to remove it."""
    registry = SessionRegistry()
    _seed(registry, state=root_state, record_state=SessionRecordState.CREATING)
    root = Path(f"{local_session_root}{HANDLE}")
    root.mkdir(mode=0o700)
    record = registry.get_session(HANDLE)
    assert record is not None

    await TmuxSession.cleanup_record(HANDLE, record, LocalTransport(), registry)

    assert not root.exists()
    assert registry.get_session(HANDLE) is None


class RecordingTransport(Transport):
    """Transport recording every command and reporting each dtach process absent."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    async def run(self, command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        self.commands.append(rendered)
        return "__DIAVLOS_DTACH_ABSENT__" if "__DIAVLOS_DTACH_PRESENT__" in rendered else ""

    async def interactive(self, command: str) -> None:
        raise NotImplementedError

    async def push(self, local_path: str, remote_path: str) -> None:
        raise NotImplementedError

    async def pull(self, remote_path: str, local_path: str) -> None:
        raise NotImplementedError


async def test_creation_makes_the_root_before_anything_names_the_handle() -> None:
    """The root comes first, so nobody who sees the handle can create it ahead of us."""
    transport = RecordingTransport()
    registry = SessionRegistry()

    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"):
        await DtachSession.create(transport, registry, workspace="/w")

    root = session_root_path("new-handle")
    assert transport.commands[0] == private_root_command(root)
    assert any(f"{root}/dtach/socket" in command for command in transport.commands[1:])
    record = registry.get_session("new-handle")
    assert record is not None
    assert record["data"][SESSION_ROOT_FIELD] == {"path": str(root), "state": "owned"}


async def test_a_failed_creation_removes_the_root_it_made(local_session_root: Path) -> None:
    class StartFails(LocalTransport):
        async def run(self, command: str | Command) -> str:
            if isinstance(command, DtachStartCommand):
                msg = "dtach start failed"
                raise TransportError(msg)
            if "__DIAVLOS_DTACH_PRESENT__" in str(command):
                return "__DIAVLOS_DTACH_ABSENT__"
            return await super().run(command)

    registry = SessionRegistry()

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value="new-handle"),
        pytest.raises(SessionSetupError),
    ):
        await DtachSession.create(StartFails(), registry, workspace="/w")

    assert not Path(f"{local_session_root}new-handle").exists()
    assert registry.list_sessions(include_incomplete=True) == []


@pytest.mark.parametrize("shell", SHELLS)
def test_the_root_commands_run_alike_in_bash_dash_and_zsh(
    local_session_root: Path, shell: str
) -> None:
    root = Path(f"{local_session_root}{HANDLE}")
    session_root = SessionRoot(MagicMock(spec=Transport), SessionRegistry(), HANDLE)

    def run(command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([shell, "-c", command], capture_output=True, text=True, check=False)

    assert run(private_root_command(PurePosixPath(root))).returncode == 0
    assert stat.S_IMODE(root.lstat().st_mode) == 0o700
    (root / "exec" / "token").mkdir(parents=True)
    (root / "mounts").mkdir()
    refused = run(session_root._remove_command())
    assert refused.returncode != 0
    assert not (root / "exec").exists()
    (root / "mounts").rmdir()
    assert run(session_root._remove_command()).returncode == 0
    assert not root.exists()
    root.symlink_to(local_session_root.parent)
    assert run(private_root_command(PurePosixPath(root))).returncode != 0
    assert run(session_root._remove_command()).returncode == 0
    assert root.is_symlink()


def _mount_manager(registry: SessionRegistry, transport: Transport) -> MountManager:
    return MountManager(transport, registry, HANDLE)


def test_mounts_are_staged_in_the_session_root() -> None:
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.OWNED)

    manager = _mount_manager(registry, MagicMock(spec=Transport))

    assert manager.late_directory == "/tmp/diavlos-session-handle/mounts/late"


async def test_a_mount_point_never_re_creates_a_vanished_session_root(
    local_session_root: Path,
) -> None:
    """An absent parent is reported, not filled in, so cleanup never guesses what it made."""
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.OWNED)
    manager = _mount_manager(registry, LocalTransport())

    with pytest.raises(MountSetupError):
        await manager._directories.create(manager.late_directory)

    assert not Path(f"{local_session_root}{HANDLE}").exists()


async def test_a_mount_point_is_made_only_in_a_verified_session_root(
    local_session_root: Path,
) -> None:
    """A root replaced after /tmp was cleaned is refused before anything is made in it."""
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.OWNED)
    target = local_session_root.parent / "elsewhere"
    (target / "mounts").mkdir(parents=True, mode=0o700)
    target.chmod(0o700)
    Path(f"{local_session_root}{HANDLE}").symlink_to(target)
    manager = _mount_manager(registry, LocalTransport())

    with pytest.raises(MountSetupError):
        await manager._directories.create(manager.late_directory)

    assert list((target / "mounts").iterdir()) == []


async def test_release_removes_the_root_when_no_record_exists(local_session_root: Path) -> None:
    """Releasing without a registry record still removes an owned root and is idempotent."""
    root = Path(f"{local_session_root}{HANDLE}")
    root.mkdir(mode=0o700)
    (root / "exec" / "leftover").mkdir(parents=True)
    (root / "exec" / "leftover" / "out").write_text("x")

    session_root = SessionRoot(LocalTransport(), SessionRegistry(), HANDLE)
    await session_root.release()

    assert not root.exists()
    # Repeating release when the root is already absent is a no-op.
    await session_root.release()


class _StubRuntime:
    label = "stub"

    def __init__(self, events: list[str], *, error: Exception | None = None) -> None:
        self.events = events
        self.error = error

    async def process_sessions(self, data: dict[str, Any], transport: Transport) -> list[int]:
        return []

    async def release(
        self,
        transport: Transport,
        registry: SessionRegistry,
        handle_id: str,
        data: dict[str, Any],
    ) -> None:
        self.events.append("runtime")
        if self.error is not None:
            raise self.error


def _unrecorded_session(
    transport: Transport,
    runtime: _StubRuntime,
    *,
    handle_id: str = HANDLE,
) -> Session:
    class _UnrecordedSession(Session):
        runtime_class = runtime  # type: ignore[assignment]

        @classmethod
        async def from_registry_data(cls, data, transport, registry):
            raise NotImplementedError

        @classmethod
        async def create(cls, transport, registry, *args, **kwargs):
            raise NotImplementedError

        async def run_cmd(self, command: str) -> str:
            return ""

        async def exec_cmd(self, command: str, *, timeout: float | None = None) -> CommandResult:
            return CommandResult(command, 0, "", "")

        async def capture_output(self, *, lines: int = 200) -> str:
            return ""

        async def interactive_shell(self) -> None:
            pass

        def runtime_data(self) -> dict[str, Any]:
            return {"handle_id": self.handle_id}

    return _UnrecordedSession(transport, handle_id=handle_id, host=None, registry=SessionRegistry())


async def test_terminate_removes_the_session_root_when_the_record_is_absent(
    local_session_root: Path,
) -> None:
    """Terminating a session whose record is already gone still removes its root."""
    root = Path(f"{local_session_root}{HANDLE}")
    root.mkdir(mode=0o700)
    (root / "exec" / "leftover").mkdir(parents=True)
    (root / "docker" / "stage").mkdir(parents=True)
    events: list[str] = []
    session = _unrecorded_session(LocalTransport(), _StubRuntime(events))

    await session.terminate()

    assert events == ["runtime"]
    assert not root.exists()


async def test_terminate_without_record_keeps_the_root_when_runtime_release_fails(
    local_session_root: Path,
) -> None:
    """A runtime that failed to stop may still write into the root."""
    root = Path(f"{local_session_root}{HANDLE}")
    root.mkdir(mode=0o700)
    events: list[str] = []
    session = _unrecorded_session(
        LocalTransport(), _StubRuntime(events, error=TransportError("kill failed"))
    )

    with pytest.raises(TransportError, match="kill failed"):
        await session.terminate()

    assert events == ["runtime"]
    assert root.is_dir()


async def test_terminate_without_record_never_descends_into_unreleased_entries(
    local_session_root: Path,
) -> None:
    """A non-empty root (such as one with a mount still under it) is left intact and reported."""
    root = Path(f"{local_session_root}{HANDLE}")
    mounted = root / "mounts" / "diavlos-tag"
    mounted.mkdir(parents=True)
    root.chmod(0o700)
    (mounted / "caller-file").write_text("keep me")
    events: list[str] = []
    session = _unrecorded_session(LocalTransport(), _StubRuntime(events))

    with pytest.raises(TransportError):
        await session.terminate()

    assert events == ["runtime"]
    assert (mounted / "caller-file").read_text() == "keep me"


async def test_release_removes_the_jobs_of_the_session(local_session_root: Path) -> None:
    registry = SessionRegistry()
    _seed(registry, state=ResourceState.OWNED)
    root = Path(f"{local_session_root}{HANDLE}")
    (root / "jobs" / "a").mkdir(parents=True)
    (root / "jobs" / "a" / "out").write_text("output")

    await SessionRoot(LocalTransport(), registry, HANDLE).release()

    assert not root.exists()
