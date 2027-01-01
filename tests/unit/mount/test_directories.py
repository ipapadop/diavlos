# SPDX-License-Identifier: Apache-2.0
"""Tests for destination directory inspection, creation, and removal on a real shell."""

import asyncio
import stat
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from diavlos.exceptions import MountCleanupError, MountSetupError, TransportError
from diavlos.mount import MountSpec, SSHFSConfig
from diavlos.mount.directories import DirectoryState, MountDirectories
from diavlos.mount.manager import MountManager
from diavlos.mount.provider import MountHealth, MountProvider
from diavlos.registry import SessionRegistry
from diavlos.session_root import session_root_path
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport
from tests.unit.fakes import tmux_data

ROOT = session_root_path("handle")


@pytest.fixture
def directories() -> MountDirectories:
    return MountDirectories(LocalTransport())


async def test_state_of_each_path_kind(directories: MountDirectories, tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "file").write_text("x")
    (tmp_path / "file").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / "empty")

    assert await directories.state(str(tmp_path / "absent")) is DirectoryState.ABSENT
    assert await directories.state(str(tmp_path / "empty")) is DirectoryState.EMPTY
    assert await directories.state(str(tmp_path / "full")) is DirectoryState.NONEMPTY
    assert await directories.state(str(tmp_path / "file")) is DirectoryState.NOT_DIRECTORY
    (tmp_path / "dangling").symlink_to(tmp_path / "absent")
    for end in ("", "/", "/.", "//"):
        assert await directories.state(f"{tmp_path}/link{end}") is DirectoryState.SYMLINK
        assert await directories.state(f"{tmp_path}/dangling{end}") is DirectoryState.SYMLINK


async def test_create_makes_one_private_directory(
    directories: MountDirectories, tmp_path: Path
) -> None:
    await directories.create(str(tmp_path / "made"), ROOT)

    assert stat.S_IMODE((tmp_path / "made").stat().st_mode) == 0o700
    with pytest.raises(MountSetupError, match="exists and is writable"):
        await directories.create(str(tmp_path / "missing" / "child"), ROOT)


async def test_remove_owned_only_if_empty(directories: MountDirectories, tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "file").write_text("x")

    await directories.remove_owned(str(tmp_path / "empty"))
    await directories.remove_owned(str(tmp_path / "absent"))
    with pytest.raises(MountCleanupError, match="not empty"):
        await directories.remove_owned(str(tmp_path / "full"))

    assert not (tmp_path / "empty").exists()
    assert (tmp_path / "full" / "file").exists()


async def test_directory_needs_verified_root() -> None:
    """A directory in the session root is made only once the root is verified."""

    class Recording(LocalTransport):
        async def run(self, command: str) -> str:
            self.command = command
            return ""

    transport = Recording()

    await MountDirectories(transport).create("/tmp/diavlos-session-handle/mounts", ROOT)

    check, _, mkdir = transport.command.rpartition(" && ")
    assert "/tmp/diavlos-session-handle" in check
    assert mkdir == "mkdir -m 0700 -- /tmp/diavlos-session-handle/mounts"


async def test_inspection_is_limited(directories: MountDirectories, monkeypatch) -> None:
    """An inspection blocks on a mount whose source host no longer answers."""
    monkeypatch.setattr(MountDirectories, "_PROBE_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(MountDirectories, "_state_command", lambda _self, _path: "sleep 30")

    async with asyncio.timeout(10):
        with pytest.raises(TransportError):
            await directories.state("/target")


async def test_rollback_keeps_a_directory_of_someone_else(tmp_path: Path) -> None:
    """A target that appears after it was seen absent is not one that Diavlos made."""
    first, second = tmp_path / "first", tmp_path / "second"
    registry = SessionRegistry()
    registry.set_session("handle", tmux_data("handle", mounts=[]), SessionType.TMUX)
    provider = AsyncMock(spec=MountProvider)
    provider.health.return_value = MountHealth.ABSENT
    provider.mount.side_effect = lambda _mount: second.mkdir()
    manager = MountManager(LocalTransport(), registry, "handle", provider=provider)

    with pytest.raises(MountSetupError, match="second"):
        await manager.add(
            [MountSpec("/a", str(first)), MountSpec("/b", str(second))], SSHFSConfig("me@here")
        )

    assert not first.exists()
    assert second.is_dir()
    assert manager.items == []
