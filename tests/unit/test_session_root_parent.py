# SPDX-License-Identifier: Apache-2.0
"""Tests for a session root below a directory that the caller chose instead of `/tmp`."""

import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, create_autospec, patch

import pytest

from diavlos import Diavlos, DockerSession, DtachSession, Session, SessionFactory, TmuxSession
from diavlos.command import Command
from diavlos.exceptions import (
    MountConfigurationError,
    SessionCleanupError,
    SessionSetupError,
    TransportError,
)
from diavlos.mount import MountManager, MountSpec
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.session.job_files import JobPaths, launch_line
from diavlos.session.spool import SpoolPaths, _wrapper_line
from diavlos.session_root import SessionRoot
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, Transport
from tests.unit.fakes import RecordingTransport, make_lifecycle

HANDLE = "new-handle"


async def _shell_line(line: str) -> None:
    """Run a line as the shell of a session would."""
    subprocess.run(["bash", "-c", line], check=True)


@pytest.fixture
def short_path() -> Iterator[Path]:
    """A directory whose path is short enough for a tmux session, which `tmp_path` isn't."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="diavlos-") as directory:
        yield Path(directory)


def _seed(
    registry: SessionRegistry,
    path: str,
    *,
    session_type: SessionType = SessionType.DTACH,
    state: SessionRecordState = SessionRecordState.ACTIVE,
    **extra: Any,
) -> None:
    """Record a session whose root is at `path`."""
    data: dict[str, Any] = {
        "handle_id": HANDLE,
        "host": None,
        "workspace": "/w",
        "session_root": {"path": path, "state": "owned"},
        **extra,
    }
    if session_type is SessionType.TMUX:
        data |= {"name": "work", "runtime": {"name": "work", "state": "released"}}
    else:
        data |= {
            "keep_log": False,
            "stop_timeout": 2,
            "runtime": {"socket": f"{path}/dtach/socket", "state": "owned"},
        }
    registry.set_record(HANDLE, data, session_type, state=state)


def _data(registry: SessionRegistry) -> dict[str, Any]:
    record = registry.get_record(HANDLE)
    assert record is not None
    return record["data"]


async def _create(transport: Transport, registry: SessionRegistry, parent: str) -> DtachSession:
    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value=HANDLE):
        return await DtachSession.create(
            transport, registry, workspace="/w", session_root_parent=parent
        )


async def test_creation_uses_the_parent() -> None:
    transport = RecordingTransport()
    registry = SessionRegistry()

    session = await _create(transport, registry, "/data/my dir")

    root = f"/data/my dir/diavlos-session-{HANDLE}"
    assert _data(registry)["session_root"] == {"path": root, "state": "owned"}
    assert _data(registry)["runtime"]["socket"] == f"{root}/dtach/socket"
    assert session.socket_path == f"{root}/dtach/socket"
    assert session.fifo_path == f"{root}/dtach/fifo"
    assert not [command for command in transport.commands if "/tmp/" in command]


async def test_every_type_takes_the_parent() -> None:
    """Each record names the root below the parent, and each rebuilt session uses it."""
    client = MagicMock()
    client.containers.run.return_value = MagicMock(id="container")
    docker_transport = MagicMock(spec=Transport)
    docker_transport.run.return_value = ""
    root = f"/data/diavlos-session-{HANDLE}"

    with (
        patch("diavlos.session.lifecycle.uuid.uuid4", return_value=HANDLE),
        patch("diavlos.runtime.docker.docker.from_env", return_value=client),
    ):
        for transport, session_type, options in [
            (RecordingTransport(), "tmux", {"name": "work", "workspace": "/w"}),
            (RecordingTransport(), "dtach", {"workspace": "/w"}),
            (docker_transport, "docker", {"image": "alpine"}),
        ]:
            registry = SessionRegistry()
            diavlos = Diavlos(transport, SessionFactory(), registry)
            created = await diavlos.create_session(
                session_type, session_root_parent="/data", **options
            )
            rebuilt = await diavlos.factory.rebuild(
                session_type, _data(registry), transport, registry
            )

            assert _data(registry)["session_root"]["path"] == root
            assert str(created.session_root) == str(rebuilt.session_root) == root


@pytest.mark.parametrize(
    "parent",
    ["", "relative", "~/x", "/a/../b", "/a:b", "/a\nb", "/a\0b"],
)
async def test_creation_refuses_an_unusable_parent(parent: str) -> None:
    transport = RecordingTransport()
    registry = SessionRegistry()

    with pytest.raises(ValueError, match="session_root_parent"):
        await _create(transport, registry, parent)

    assert transport.commands == []
    assert registry.list_handles(include_incomplete=True) == []


async def test_parent_is_normalized() -> None:
    registry = SessionRegistry()

    await _create(RecordingTransport(), registry, "//data/./x//")

    assert _data(registry)["session_root"]["path"] == f"/data/x/diavlos-session-{HANDLE}"


async def test_dtach_refuses_a_parent_too_long_for_a_socket() -> None:
    """A socket path has at most 103 bytes on macOS. A generated handle has 36 characters."""
    transport = RecordingTransport()
    registry = SessionRegistry()
    session = await DtachSession.create(
        transport, registry, workspace="/w", session_root_parent="/" + "p" * 36
    )
    assert len(session.socket_path.encode()) == 103

    for too_long in ("/" + "p" * 37, "/" + "é" * 19):
        with pytest.raises(ValueError, match="too long"):
            await DtachSession.create(
                transport, registry, workspace="/w", session_root_parent=too_long
            )


@pytest.mark.parametrize(
    ("longest", "too_long"),
    [("/" + "p" * 63, "/" + "p" * 64), ("/a b" + "p" * 58, "/a b" + "p" * 59)],
)
async def test_tmux_refuses_a_parent_too_long_for_a_terminal(longest: str, too_long: str) -> None:
    """A busy shell takes lines of at most 1024 bytes on macOS, with the newline."""
    transport = RecordingTransport()
    diavlos = Diavlos(transport, SessionFactory(), SessionRegistry())
    options = {"name": "work", "workspace": "/w"}
    session = await diavlos.create_session("tmux", session_root_parent=longest, **options)
    root = session.session_root
    spool = SpoolPaths(root / "exec" / ("0" * 32), root)
    job = JobPaths(root / "jobs" / ("0" * 32), root)
    assert max(len(_wrapper_line(spool)), len(launch_line(job))) < 1024
    transport.commands.clear()

    with pytest.raises(ValueError, match="too long"):
        await diavlos.create_session("tmux", session_root_parent=too_long, **options)

    assert transport.commands == []


@pytest.mark.parametrize("mode", [0o755, 0o700, 0o1777, 0o1775])
@pytest.mark.parametrize("symlinked", [False, True])
async def test_creation_accepts_a_safe_parent(
    short_path: Path, mode: int, *, symlinked: bool
) -> None:
    parent = short_path / "parent"
    parent.mkdir()
    parent.chmod(mode)
    given = short_path / "link" if symlinked else parent
    if symlinked:
        given.symlink_to(parent)

    await _create_tmux_root(str(given))

    assert (parent / f"diavlos-session-{HANDLE}").is_dir()


@pytest.mark.parametrize("mode", [0o777, 0o775, 0o757, None])
async def test_creation_refuses_an_unsafe_parent(short_path: Path, mode: int | None) -> None:
    """Other users could replace the root in such a parent. `None` is an absent one."""
    parent = short_path / "parent"
    if mode is not None:
        parent.mkdir()
        parent.chmod(mode)
    registry = SessionRegistry()

    with pytest.raises(SessionSetupError, match="sticky bit"):
        await _create_tmux_root(str(parent), registry)

    assert not parent.exists() or list(parent.iterdir()) == []
    assert registry.list_handles(include_incomplete=True) == []


class LocalFilesTransport(LocalTransport):
    """Local transport that runs what concerns the root, and pretends to run tmux."""

    async def run(self, command: str | Command) -> str:
        if "tmux" in str(command):
            return "1" if "tmux -V" in str(command) else ""
        return await super().run(command)


async def _create_tmux_root(parent: str, registry: SessionRegistry | None = None) -> TmuxSession:
    with patch("diavlos.session.lifecycle.uuid.uuid4", return_value=HANDLE):
        return await TmuxSession.create(
            LocalFilesTransport(),
            registry or SessionRegistry(),
            name="work",
            workspace="/w",
            session_root_parent=parent,
        )


async def test_work_stays_in_the_recorded_root(tmp_path: Path, monkeypatch) -> None:
    """A session rebuilt from its record spools commands and jobs in its own root."""
    root = tmp_path / f"diavlos-session-{HANDLE}"
    root.mkdir(mode=0o700)
    registry = SessionRegistry()
    _seed(registry, str(root), session_type=SessionType.TMUX)
    session = await TmuxSession.from_registry_data(_data(registry), LocalTransport(), registry)

    async def present() -> bool:
        return True

    monkeypatch.setattr(session, "_send_line", _shell_line)
    monkeypatch.setattr(session, "_line_command", lambda _line: None)
    monkeypatch.setattr(session, "_is_alive", present)

    assert (await session.run("printf ok")).stdout == "ok"
    job = await session.start_job("printf job")
    assert (await job.wait(timeout=20)).stdout == "job"

    assert (root / "exec").is_dir()
    assert [path.name for path in (root / "jobs").iterdir()] == [job.id]


async def test_docker_stages_copies_in_the_recorded_root(tmp_path: Path) -> None:
    root = tmp_path / f"diavlos-session-{HANDLE}"
    registry = SessionRegistry()
    registry.set_record(
        HANDLE,
        {
            "handle_id": HANDLE,
            "host": None,
            "container_id": "c",
            "image": "alpine",
            "stop_timeout": 2,
            "runtime": {"container_id": "c", "state": "owned"},
            "session_root": {"path": str(root), "state": "owned"},
        },
        SessionType.DOCKER,
        state=SessionRecordState.ACTIVE,
    )
    session = DockerSession(
        LocalTransport(),
        handle_id=HANDLE,
        host=None,
        container_id="c",
        image="alpine",
        docker_client=MagicMock(),
        registry=registry,
    )

    async with session._host_staging() as staging:
        assert staging.is_relative_to(root / "docker")
        assert Path(staging).is_dir()


async def test_mounts_are_staged_in_the_recorded_root() -> None:
    registry = SessionRegistry()
    _seed(registry, f"/data/diavlos-session-{HANDLE}")
    transport = RecordingTransport()
    manager = MountManager(transport, registry, HANDLE)

    assert manager.late_directory == f"/data/diavlos-session-{HANDLE}/mounts/late"
    late = manager.late_host_path(MountSpec("/src", "/mnt/x"))
    assert late == f"/data/diavlos-session-{HANDLE}/mounts/late/x"

    await manager._claim_late_directory()

    # The root is checked to be private before anything is made in it.
    assert f"find /data/diavlos-session-{HANDLE} -prune" in transport.commands[-1]


@pytest.mark.parametrize("session_type", [SessionType.TMUX, SessionType.DTACH])
async def test_cleanup_from_the_record(tmp_path: Path, session_type: SessionType) -> None:
    """Another process has only the record, and that is enough to remove the root."""
    root = tmp_path / f"diavlos-session-{HANDLE}"
    (root / "exec").mkdir(parents=True)
    root.chmod(0o700)
    registry = SessionRegistry()
    _seed(registry, str(root), session_type=session_type, state=SessionRecordState.CLEANUP_PENDING)

    await Diavlos(LocalTransport(), SessionFactory(), registry).release_incomplete_session(HANDLE)

    assert not root.exists()
    assert registry.get_record(HANDLE) is None


@pytest.mark.parametrize("session_type", [SessionType.TMUX, SessionType.DTACH])
async def test_cleanup_waits_for_an_absent_parent(
    tmp_path: Path, session_type: SessionType
) -> None:
    """A directory that isn't mounted yet still holds the files, so the record must stay."""
    parent = tmp_path / "parent"
    root = parent / f"diavlos-session-{HANDLE}"
    (root / "exec").mkdir(parents=True)
    root.chmod(0o700)
    registry = SessionRegistry()
    _seed(registry, str(root), session_type=session_type, state=SessionRecordState.CLEANUP_PENDING)
    diavlos = Diavlos(LocalTransport(), SessionFactory(), registry)
    unmounted = parent.rename(tmp_path / "unmounted")

    with pytest.raises(SessionCleanupError) as caught:
        await diavlos.release_incomplete_session(HANDLE)

    [failure] = caught.value.failures
    assert (failure.phase, failure.locator) == ("session_root", str(root))
    assert "doesn't exist" in str(failure.error)
    assert _data(registry)["session_root"]["state"] == "owned"

    unmounted.rename(parent)
    await diavlos.release_incomplete_session(HANDLE)
    assert not root.exists()
    assert registry.get_record(HANDLE) is None


async def test_mounts_wait_for_an_absent_parent(tmp_path: Path) -> None:
    """Their directories look removed too, and would then keep the root from being removed."""
    registry = SessionRegistry()
    _seed(registry, str(tmp_path / "absent" / f"diavlos-session-{HANDLE}"))
    mounts = create_autospec(MountManager, instance=True)
    root = SessionRoot(LocalTransport(), registry, HANDLE)

    with pytest.raises(SessionCleanupError):
        await make_lifecycle(registry, mounts=mounts, root=root).terminate(HANDLE, None)

    mounts.release_all.assert_not_called()


async def test_termination_without_a_record_reports_an_absent_parent(tmp_path: Path) -> None:
    root = tmp_path / "absent" / f"diavlos-session-{HANDLE}"
    registry = SessionRegistry()
    _seed(registry, str(root))
    session = await DtachSession.from_registry_data(_data(registry), LocalTransport(), registry)
    registry.delete_record(HANDLE)

    with pytest.raises(TransportError, match="doesn't exist"):
        await session.terminate()


async def test_termination_without_a_record(tmp_path: Path) -> None:
    """The session remembers its root, because the record that named it can be gone."""
    root = tmp_path / f"diavlos-session-{HANDLE}"
    registry = SessionRegistry()
    _seed(registry, str(root))
    session: Session = await DtachSession.from_registry_data(
        _data(registry), LocalTransport(), registry
    )
    (root / "exec").mkdir(parents=True)
    (root / "dtach").mkdir()
    registry.delete_record(HANDLE)

    await session.terminate()

    assert not root.exists()


@pytest.mark.parametrize(
    "path",
    [
        "/home/user",
        "/data/diavlos-session-other",
        f"/data/diavlos-session-{HANDLE}/x",
        f"/data/../diavlos-session-{HANDLE}",
        f"/data//diavlos-session-{HANDLE}",
        f"/data/diavlos-session-{HANDLE}/",
        f"/da\nta/diavlos-session-{HANDLE}",
        f"data/diavlos-session-{HANDLE}",
        f"diavlos-session-{HANDLE}",
    ],
)
async def test_a_damaged_record_removes_nothing(path: str) -> None:
    registry = SessionRegistry()
    _seed(registry, path, state=SessionRecordState.CLEANUP_PENDING)
    transport = RecordingTransport()

    with pytest.raises(SessionCleanupError):
        await Diavlos(transport, SessionFactory(), registry).release_incomplete_session(HANDLE)

    assert transport.commands == []
    assert registry.get_record(HANDLE) is not None
    with pytest.raises(MountConfigurationError):
        _ = MountManager(transport, registry, HANDLE).late_directory


async def test_dtach_refuses_a_socket_outside_the_recorded_root() -> None:
    registry = SessionRegistry()
    _seed(registry, f"/data/diavlos-session-{HANDLE}", state=SessionRecordState.CLEANUP_PENDING)
    socket = f"/tmp/diavlos-session-{HANDLE}/dtach/socket"
    registry.update_session_data(HANDLE, {"runtime": {"socket": socket, "state": "owned"}})
    transport = RecordingTransport()

    with pytest.raises(SessionCleanupError) as caught:
        await Diavlos(transport, SessionFactory(), registry).release_incomplete_session(HANDLE)

    assert any("Recorded dtach socket" in str(failure.error) for failure in caught.value.failures)
    assert not [command for command in transport.commands if "dtach" in command]
