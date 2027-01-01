# SPDX-License-Identifier: Apache-2.0
"""The registry that saves each change to a file which processes share."""

import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from diavlos import (
    Diavlos,
    FileSessionRegistry,
    RegistryConflictError,
    RegistryDataError,
    RegistryLockError,
    SessionFactory,
    SessionRegistry,
    SessionSetupError,
    SessionStatus,
    SessionType,
)
from diavlos.command import Command
from diavlos.registry import SessionRecordState, SessionResourceData
from tests.unit.fakes import RecordingTransport, ScriptedTransport, tmux_data

REPOSITORY = Path(__file__).parents[3]


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "sessions.json"


def _add(registry: FileSessionRegistry, handle_id: str, user_data: object = None) -> None:
    registry.set_session(handle_id, tmux_data(handle_id), SessionType.TMUX, user_data)


def _saved(path: Path) -> dict[str, dict[str, Any]]:
    return FileSessionRegistry(path).data["sessions"]


@pytest.fixture
def held_lock(path: Path) -> Iterator[None]:
    """Hold the lock through another open file, as another process does."""
    path.parent.mkdir()
    with Path(f"{path}.save.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def test_each_change_is_saved_privately(path: Path) -> None:
    registry = FileSessionRegistry(path)
    assert not path.parent.exists()

    _add(registry, "h", {1: ("a", None)})
    assert FileSessionRegistry(path).get_user_data("h") == {"1": ["a", None]}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    # What the file holds differs from what the caller passed, which is no conflict.
    registry.transition_state("h", SessionRecordState.CLEANUP_PENDING)
    assert FileSessionRegistry(path).data["sessions"]["h"]["state"] == "cleanup_pending"

    registry.delete_session("h")
    assert FileSessionRegistry(path).data == {"sessions": {}}


def test_a_record_changed_in_place_is_no_conflict(path: Path) -> None:
    _add(FileSessionRegistry(path), "h", {"tasks": []})
    registry = FileSessionRegistry(path)

    value = registry.get_user_data("h")
    value["tasks"].append("build")
    registry.set_user_data("h", value)

    assert FileSessionRegistry(path).get_user_data("h") == {"tasks": ["build"]}


def test_changes_to_other_sessions_are_kept(path: Path) -> None:
    first, second = FileSessionRegistry(path), FileSessionRegistry(path)

    _add(first, "a")
    _add(second, "b")
    first.set_user_data("a", 1)

    saved = FileSessionRegistry(path)
    assert {handle: saved.get_user_data(handle) for handle in saved.list_sessions()} == {
        "a": 1,
        "b": None,
    }
    assert first.list_sessions() == ["a"]


@pytest.mark.parametrize("removed", [False, True])
def test_a_change_to_the_same_session_is_refused(path: Path, *, removed: bool) -> None:
    _add(FileSessionRegistry(path), "h")
    registry, other = FileSessionRegistry(path), FileSessionRegistry(path)
    if removed:
        other.delete_session("h")
    else:
        other.update_session_data("h", {"workspace": "/theirs"})
    saved = path.read_text()

    with pytest.raises(RegistryConflictError, match="'h'"):
        registry.update_session_data("h", {"workspace": "/ours"})
    # Callers save before they act on a host, so a save without a change is refused too.
    with pytest.raises(RegistryConflictError, match="'h'"):
        registry.update_session_data("h", {})

    assert path.read_text() == saved
    record = registry.get_session("h")
    assert record is not None
    assert record["data"]["workspace"] == "/w"


def test_user_data_and_managed_data_do_not_conflict(path: Path) -> None:
    _add(FileSessionRegistry(path), "h")
    registry, other = FileSessionRegistry(path), FileSessionRegistry(path)

    other.set_user_data("h", "theirs")
    registry.update_session_data("h", {"workspace": "/ours"})
    other.set_user_data("h", "theirs again")

    saved = FileSessionRegistry(path).get_session("h")
    assert saved is not None
    assert (saved["data"]["workspace"], saved["user_data"]) == ("/ours", "theirs again")
    assert registry.get_user_data("h") is None

    with pytest.raises(RegistryConflictError):
        registry.set_user_data("h", "ours")
    with pytest.raises(RegistryConflictError):
        other.update_session_data("h", {"workspace": "/theirs"})


def test_removal_after_another_process_changed_or_removed_it(path: Path) -> None:
    """Only a record that is already gone has nothing to lose."""
    _add(FileSessionRegistry(path), "h")
    late, later, other = (FileSessionRegistry(path) for _ in range(3))

    other.update_session_data("h", {"workspace": "/theirs"})
    with pytest.raises(RegistryConflictError):
        late.delete_session("h")
    assert late.list_sessions() == ["h"]

    other.delete_session("h")
    later.delete_session("h")
    assert later.list_sessions() == []


async def test_a_session_that_another_process_ended_is_dropped(path: Path) -> None:
    _add(FileSessionRegistry(path), "h")
    registry = FileSessionRegistry(path)
    FileSessionRegistry(path).delete_session("h")

    transport = ScriptedTransport(tmux_present=False)
    report = await Diavlos(transport, SessionFactory(), registry).reconcile()

    assert (report.released, report.failed) == (["h"], {})
    assert registry.data == FileSessionRegistry(path).data == {"sessions": {}}


async def test_a_creation_whose_record_was_removed_is_rolled_back(path: Path) -> None:
    """Nothing else names the runtime, which another process could not see yet."""

    class RacedTransport(RecordingTransport):
        async def run(self, command: str | Command) -> str:
            output = await super().run(command)
            if "new-session" in self.commands[-1]:
                other = FileSessionRegistry(path)
                (handle_id,) = other.list_sessions(include_incomplete=True)
                other.delete_session(handle_id)
            if "kill-session" in self.commands[-1]:
                states = [record["state"] for record in _saved(path).values()]
                assert states == ["cleanup_pending"]
            return "__DIAVLOS_TMUX_PRESENT__" if "TMUX_PRESENT" in self.commands[-1] else output

    transport, registry = RacedTransport(), FileSessionRegistry(path)
    with pytest.raises(SessionSetupError):
        await Diavlos(transport, SessionFactory(), registry).create_session(
            SessionType.TMUX, session_name="build", workspace="/w"
        )

    assert any("kill-session" in command for command in transport.commands)
    assert registry.data == {"sessions": {}}
    assert _saved(path) == {}


def test_a_record_that_could_not_be_loaded_is_refused(path: Path) -> None:
    """A tuple passes the check of the values, but the file would return a list."""

    class TupleData(SessionResourceData):
        handle_id: str
        host: str | None
        arguments: tuple[str, ...]

    SessionRegistry.register_schema("tupled", TupleData, stages_mounts=False)
    registry = FileSessionRegistry(path)
    data = {
        "handle_id": "h",
        "host": None,
        "arguments": ("a",),
        "session_root": tmux_data()["session_root"],
    }
    SessionRegistry().set_session("h", data, "tupled")

    with pytest.raises(RegistryDataError, match="arguments"):
        registry.set_session("h", data, "tupled")

    assert registry.list_sessions() == []
    assert not path.exists()


def test_a_handle_that_another_process_took_is_refused(path: Path) -> None:
    registry = FileSessionRegistry(path)
    _add(FileSessionRegistry(path), "h", "theirs")

    with pytest.raises(RegistryConflictError):
        _add(registry, "h")

    assert registry.list_sessions() == []
    assert FileSessionRegistry(path).get_user_data("h") == "theirs"


def test_a_record_that_this_version_cannot_read_is_kept(path: Path) -> None:
    registry = FileSessionRegistry(path)
    _add(registry, "h")
    data = json.loads(path.read_text())
    data["sessions"]["newer"] = {"schema_version": 99, "new": [1]}
    path.write_text(json.dumps(data))

    registry.delete_session("h")

    assert json.loads(path.read_text()) == {"sessions": {"newer": data["sessions"]["newer"]}}


@pytest.mark.parametrize("content", ["{", "[]", '{"sessions": []}', b"\xff"])
def test_an_invalid_file_is_kept(path: Path, content: str | bytes) -> None:
    registry = FileSessionRegistry(path)
    path.parent.mkdir()
    encoded = content.encode() if isinstance(content, str) else content
    path.write_bytes(encoded)

    with pytest.raises(RegistryDataError, match=r"sessions\.json"):
        FileSessionRegistry(path)
    with pytest.raises(RegistryDataError, match=r"sessions\.json"):
        _add(registry, "h")

    assert path.read_bytes() == encoded
    assert registry.list_sessions() == []


def test_a_failed_save_changes_nothing(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = FileSessionRegistry(path)
    _add(registry, "h")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", MagicMock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            _add(registry, "other")
    with pytest.raises(TypeError):
        registry.set_user_data("h", object())

    assert registry.list_sessions() == FileSessionRegistry(path).list_sessions() == ["h"]
    assert registry.get_user_data("h") is None
    assert sorted(entry.name for entry in path.parent.iterdir()) == [
        "sessions.json",
        "sessions.json.save.lock",
    ]


def test_a_failed_directory_sync_keeps_file_and_memory_equal(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is replaced by then, so a record that only the file held could not be removed."""
    registry = FileSessionRegistry(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", MagicMock(side_effect=[None, OSError("disk full")]))
        with pytest.raises(OSError, match="disk full"):
            _add(registry, "h")
    assert registry.list_sessions() == FileSessionRegistry(path).list_sessions() == ["h"]

    registry.delete_session("h")
    assert _saved(path) == {}


def test_a_save_keeps_a_symbolic_link(tmp_path: Path) -> None:
    target, link = tmp_path / "real.json", tmp_path / "link.json"
    link.symlink_to(target)

    _add(FileSessionRegistry(link), "h")

    assert link.is_symlink()
    assert "h" in json.loads(target.read_text())["sessions"]


@pytest.mark.usefixtures("held_lock")
def test_a_held_lock_is_given_up(path: Path) -> None:
    registry = FileSessionRegistry(path, lock_timeout=0.05)

    with pytest.raises(RegistryLockError, match=r"sessions\.json\.save\.lock"):
        _add(registry, "h")

    assert registry.list_sessions() == []
    assert not path.exists()


def _python(script: str, *arguments: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", script, *arguments], cwd=REPOSITORY)


def test_processes_keep_the_changes_of_each_other(path: Path) -> None:
    script = """
import sys
from diavlos import FileSessionRegistry
from tests.unit.fakes import tmux_data

registry = FileSessionRegistry(sys.argv[1], lock_timeout=30)
for index in range(20):
    handle_id = f"{sys.argv[2]}-{index}"
    registry.set_session(handle_id, tmux_data(handle_id), "tmux")
    registry.set_user_data(handle_id, index)
"""
    writers = [_python(script, str(path), name) for name in ("a", "b", "c")]
    assert [writer.wait(timeout=60) for writer in writers] == [0, 0, 0]

    saved = FileSessionRegistry(path)
    assert {handle: saved.get_user_data(handle) for handle in saved.list_sessions()} == {
        f"{name}-{index}": index for name in ("a", "b", "c") for index in range(20)
    }


async def test_a_killed_creation_is_cleaned_up_from_the_file(path: Path) -> None:
    """The process ends as tmux would start, which no handler or rollback can see."""
    script = """
import asyncio, os, signal, sys
from diavlos import Diavlos, FileSessionRegistry, SessionFactory
from tests.unit.fakes import RecordingTransport

class KilledTransport(RecordingTransport):
    async def run(self, command):
        output = await super().run(command)
        if "new-session" in self.commands[-1]:
            os.kill(os.getpid(), signal.SIGKILL)
        return output

registry = FileSessionRegistry(sys.argv[1])
diavlos = Diavlos(KilledTransport(), SessionFactory(), registry)
asyncio.run(diavlos.create_session("tmux", session_name="build", workspace="/w"))
"""
    assert _python(script, str(path)).wait(timeout=60) == -signal.SIGKILL

    registry = FileSessionRegistry(path)
    (handle_id,) = registry.list_sessions(include_incomplete=True)
    assert registry.list_sessions() == []
    transport = ScriptedTransport()
    await Diavlos(transport, SessionFactory(), registry).cleanup_session(handle_id)

    assert any("kill-session" in command for command in transport.commands)
    assert FileSessionRegistry(path).data == {"sessions": {}}


async def test_an_unreadable_record_is_reported_and_kept(
    path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for handle_id in ("h", "later"):
        _add(FileSessionRegistry(path), handle_id)
    data = json.loads(path.read_text())
    data["sessions"]["later"]["type"] = "later"
    path.write_text(json.dumps(data))

    registry = FileSessionRegistry(path)
    diavlos = Diavlos(ScriptedTransport(), SessionFactory(), registry)

    assert registry.list_sessions() == ["h"]
    assert registry.unreadable == {
        "later": ("session 'later' has unknown type 'later'", data["sessions"]["later"])
    }
    assert await diavlos.session_status("later") is SessionStatus.UNUSABLE
    assert "has unknown type 'later'" in caplog.text
    assert await diavlos.get_session("later") is None
    assert await diavlos.get_ended_session("later") is None
    for release in (diavlos.terminate_session, diavlos.cleanup_session):
        with pytest.raises(RegistryDataError, match="has unknown type 'later'"):
            await release("later")
    report = await diavlos.reconcile(cleanup_incomplete=True)
    assert report.active == ["h"]
    assert report.released == []
    assert isinstance(report.failed["later"], RegistryDataError)

    registry.delete_session("h")
    assert json.loads(path.read_text())["sessions"] == {"later": data["sessions"]["later"]}
    assert list((await diavlos.reconcile()).failed) == ["later"]


@pytest.mark.parametrize("record", [None, {"schema_version": 99}])
def test_no_change_reaches_an_unreadable_record(path: Path, record: object) -> None:
    path.parent.mkdir()
    path.write_text(json.dumps({"sessions": {"h": record}}))
    content = path.read_bytes()
    registry = FileSessionRegistry(path)

    for use in (
        registry.get_session,
        registry.delete_session,
        registry.get_user_data,
        lambda handle_id: registry.set_user_data(handle_id, 1),
        lambda handle_id: registry.update_session_data(handle_id, {}),
        lambda handle_id: registry.transition_state(handle_id, SessionRecordState.ACTIVE),
        lambda handle_id: _add(registry, handle_id),
    ):
        with pytest.raises(RegistryDataError, match="Can't read the record: session 'h'"):
            use("h")

    assert path.read_bytes() == content
