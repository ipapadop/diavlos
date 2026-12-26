# SPDX-License-Identifier: MIT
"""Tests for destination directory inspection, creation, and removal on a real shell."""

import stat
from pathlib import Path

import pytest

from diavlos.exceptions import MountCleanupError, MountSetupError
from diavlos.mount.directories import DirectoryState, MountDirectories
from diavlos.transport import LocalTransport


@pytest.fixture
def directories() -> MountDirectories:
    return MountDirectories(LocalTransport(), "handle")


async def test_state_tells_every_kind_of_path_apart(
    directories: MountDirectories, tmp_path: Path
) -> None:
    (tmp_path / "empty").mkdir()
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "file").write_text("x")
    (tmp_path / "file").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / "empty")

    assert await directories.state(str(tmp_path / "absent")) is DirectoryState.ABSENT
    assert await directories.state(str(tmp_path / "empty")) is DirectoryState.EMPTY
    assert await directories.state(str(tmp_path / "full")) is DirectoryState.NONEMPTY
    assert await directories.state(str(tmp_path / "file")) is DirectoryState.NOT_DIRECTORY
    assert await directories.state(str(tmp_path / "link")) is DirectoryState.SYMLINK


async def test_create_makes_one_private_directory(
    directories: MountDirectories, tmp_path: Path
) -> None:
    await directories.create(str(tmp_path / "made"))

    assert stat.S_IMODE((tmp_path / "made").stat().st_mode) == 0o700
    with pytest.raises(MountSetupError, match="exists and is writable"):
        await directories.create(str(tmp_path / "missing" / "child"))


async def test_remove_owned_removes_only_an_empty_directory(
    directories: MountDirectories, tmp_path: Path
) -> None:
    (tmp_path / "empty").mkdir()
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "file").write_text("x")

    await directories.remove_owned(str(tmp_path / "empty"))
    await directories.remove_owned(str(tmp_path / "absent"))
    with pytest.raises(MountCleanupError, match="not empty"):
        await directories.remove_owned(str(tmp_path / "full"))

    assert not (tmp_path / "empty").exists()
    assert (tmp_path / "full" / "file").exists()


async def test_a_directory_in_the_session_root_is_made_only_once_the_root_is_verified() -> None:
    class Recording(LocalTransport):
        async def run(self, command: str) -> str:
            self.command = command
            return ""

    transport = Recording()

    await MountDirectories(transport, "handle").create("/tmp/diavlos-session-handle/mounts")

    check, _, mkdir = transport.command.rpartition(" && ")
    assert "/tmp/diavlos-session-handle" in check
    assert mkdir == "mkdir -m 0700 -- /tmp/diavlos-session-handle/mounts"
