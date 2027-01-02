# SPDX-License-Identifier: Apache-2.0
"""The locks that keep a session of a registry file to one holder."""

import asyncio
import contextlib
import fcntl
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from diavlos import (
    FileSessionRegistry,
    RegistryDataError,
    RegistryLockError,
    SessionBusyError,
    SessionType,
)
from diavlos.registry import session_locks
from tests.unit.fakes import tmux_data

# What version 0.2.0 does, so that it and this version exclude each other.
HOLDER = """
import fcntl, hashlib, os, sys
descriptor = os.open(sys.argv[1] + ".sessions.lock", os.O_RDWR | os.O_CREAT, 0o600)
offset = int.from_bytes(hashlib.sha256(sys.argv[2].encode()).digest()[:7])
try:
    fcntl.lockf(descriptor, getattr(fcntl, sys.argv[3]) | fcntl.LOCK_NB, 1, offset)
except OSError:
    print("busy", flush=True)
else:
    print("held", flush=True)
    sys.stdin.read()
"""


@pytest.fixture
def path(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "sessions.json"
    path.parent.mkdir()
    return path


@pytest.fixture(autouse=True)
def nothing_stays_open() -> Iterator[None]:
    yield
    assert session_locks._open_files == {}


@contextlib.contextmanager
def _other_process(path: Path, handle_id: str, mode: str = "LOCK_EX") -> Iterator[str]:
    """Try to hold a session in another process, and give `held` or `busy`."""
    with subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(path), handle_id, mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout is not None
        assert holder.stdin is not None
        try:
            yield holder.stdout.readline().strip()
        finally:
            holder.stdin.close()


def _add(registry: FileSessionRegistry, handle_id: str) -> None:
    registry.set_session(handle_id, tmux_data(handle_id), SessionType.TMUX)


@pytest.mark.parametrize(
    ("mine", "other", "answer"),
    [
        (False, "LOCK_EX", "busy"),
        (False, "LOCK_SH", "busy"),
        (True, "LOCK_EX", "busy"),
        (True, "LOCK_SH", "held"),
    ],
)
async def test_other_processes(path: Path, *, mine: bool, other: str, answer: str) -> None:
    async with FileSessionRegistry.hold(path, "h", shared=mine):
        with _other_process(path, "h", other) as found:
            assert found == answer
        with _other_process(path, "free", other) as found:
            assert found == "held"
    with _other_process(path, "h", other) as found:
        assert found == "held"
        if answer == "busy":
            with pytest.raises(SessionBusyError, match="'h' is in use"):
                async with FileSessionRegistry.hold(path, "h", shared=mine):
                    pass


async def test_one_process(path: Path) -> None:
    """The system doesn't keep two holders of one process apart."""
    async with FileSessionRegistry.hold(path, "h"):
        for shared in (False, True):
            with pytest.raises(SessionBusyError):
                async with FileSessionRegistry.hold(path, "h", shared=shared):
                    pass
    async with (
        FileSessionRegistry.hold(path, "h", shared=True),
        FileSessionRegistry.hold(path, "h", shared=True),
    ):
        with pytest.raises(SessionBusyError):
            async with FileSessionRegistry.hold(path, "h"):
                pass
    async with FileSessionRegistry.hold(path, "h"):
        pass


@pytest.mark.parametrize("handle_id", ["a", "b"])
async def test_the_end_of_one_lock_keeps_the_others(path: Path, handle_id: str) -> None:
    """The system drops every lock of a process that closes the file once."""
    async with FileSessionRegistry.hold(path, "a", shared=True):
        async with FileSessionRegistry.hold(path, handle_id, shared=True):
            pass
        with pytest.raises(SessionBusyError):
            async with FileSessionRegistry.hold(path, "a"):
                pass
        with _other_process(path, "a") as found:
            assert found == "busy"


async def test_every_name_of_the_file_shares_the_locks(path: Path, tmp_path: Path) -> None:
    link = tmp_path / "link.json"
    link.symlink_to(path)

    async with FileSessionRegistry.hold(link, "h"):
        with pytest.raises(SessionBusyError):
            async with FileSessionRegistry.hold(path, "h"):
                pass


async def test_wait(path: Path) -> None:
    """The registry is loaded after the wait, so it has what the other holder saved."""
    held = asyncio.Event()

    async def other() -> None:
        async with FileSessionRegistry.hold(path, "h") as registry:
            held.set()
            await asyncio.sleep(0.1)
            _add(registry, "h")

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(other())
        await held.wait()
        async with FileSessionRegistry.hold(path, "h", wait=10) as registry:
            assert registry.list_sessions() == ["h"]


async def test_wait_ends(path: Path) -> None:
    async with FileSessionRegistry.hold(path, "h"):
        started = time.monotonic()
        with pytest.raises(SessionBusyError):
            async with FileSessionRegistry.hold(path, "h", wait=0.2):
                pass
        assert 0.2 <= time.monotonic() - started < 2

        waiting = asyncio.ensure_future(FileSessionRegistry.hold(path, "h", wait=60).__aenter__())
        await asyncio.sleep(0.1)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting


async def test_new_sessions(path: Path) -> None:
    """Each one is held from before its first record to the end of the context."""
    async with FileSessionRegistry.hold_new(path) as registry:
        for handle_id in ("a", "b"):
            _add(registry, handle_id)
            registry.set_user_data(handle_id, "mine")
            with pytest.raises(SessionBusyError):
                async with FileSessionRegistry.hold(path, handle_id):
                    pass
            with _other_process(path, handle_id) as found:
                assert found == "busy"
        registry.delete_session("a")
        _add(registry, "a")
    async with FileSessionRegistry.hold(path, "a"), FileSessionRegistry.hold(path, "b"):
        pass

    _add(registry, "later")  # Without a lock, which nothing would release.


async def test_a_new_session_that_is_held_is_not_saved(path: Path) -> None:
    async with FileSessionRegistry.hold(path, "h"), FileSessionRegistry.hold_new(path) as registry:
        with pytest.raises(SessionBusyError):
            _add(registry, "h")
        assert registry.list_sessions() == []
    assert not path.exists()


async def test_a_change_of_an_existing_session_takes_no_lock(path: Path) -> None:
    _add(FileSessionRegistry(path), "h")
    async with FileSessionRegistry.hold(path, "h"), FileSessionRegistry.hold_new(path) as registry:
        registry.set_user_data("h", "mine")


async def test_a_program_that_locks_the_whole_file(path: Path) -> None:
    with Path(f"{path}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for holding in (
            FileSessionRegistry.hold(path, "h", lock_timeout=0.1),
            FileSessionRegistry.hold_new(path, lock_timeout=0.1),
        ):
            with pytest.raises(RegistryLockError, match=r"sessions\.json\.lock"):
                async with holding:
                    pass
    async with FileSessionRegistry.hold(path, "h"):
        with Path(f"{path}.lock").open("w") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


async def test_failures_release_the_lock(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path.write_text("no json")
    with pytest.raises(RegistryDataError):
        async with FileSessionRegistry.hold(path, "h"):
            pass
    path.unlink()

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "lockf", MagicMock(side_effect=OSError("no locks")))
        with pytest.raises(OSError, match="no locks"):
            async with FileSessionRegistry.hold(path, "h"):
                pass

    async with FileSessionRegistry.hold(path, "h"):
        pass


async def test_a_missing_directory_is_created_privately(tmp_path: Path) -> None:
    path = tmp_path / "new" / "sessions.json"
    async with FileSessionRegistry.hold(path, "h"):
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert Path(f"{path}.sessions.lock").stat().st_mode & 0o777 == 0o600
        assert not path.exists()
