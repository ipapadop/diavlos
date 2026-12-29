# SPDX-License-Identifier: Apache-2.0
"""Tests for creating a private directory under a shared-namespace root."""

import os
import stat
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from diavlos.exceptions import TransportError
from diavlos.private_directory import (
    private_directory_command,
    private_root_command,
    safe_parent_command,
)
from diavlos.transport import LocalTransport
from tests.unit.fakes import SHELLS


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


async def _create(directory: Path) -> None:
    await LocalTransport().run(private_directory_command(PurePosixPath(directory)))


def test_command_quotes_both_paths() -> None:
    command = private_directory_command(PurePosixPath("/tmp/a root/child"))

    assert "'/tmp/a root'" in command
    assert "'/tmp/a root/child'" in command


@pytest.mark.usefixtures("permissive_umask")
async def test_private_under_permissive_umask(tmp_path: Path) -> None:
    """Creates root and directory private under a permissive umask."""
    root = tmp_path / "root"
    directory = root / "child"

    await _create(directory)

    assert _mode(root) == 0o700
    assert _mode(directory) == 0o700


@pytest.mark.usefixtures("permissive_umask")
async def test_later_files_are_private(tmp_path: Path) -> None:
    directory = tmp_path / "root" / "child"
    command = private_directory_command(PurePosixPath(directory))

    await LocalTransport().run(f"{command} && printf x > {directory}/file")

    assert _mode(directory / "file") == 0o600


async def test_reuses_an_existing_private_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)

    await _create(root / "first")
    await _create(root / "second")

    assert sorted(path.name for path in root.iterdir()) == ["first", "second"]


async def test_refuses_a_root_others_can_reach(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    root.chmod(0o755)

    with pytest.raises(TransportError, match="not a private directory"):
        await _create(root / "child")

    assert not (root / "child").exists()


async def test_refuses_a_symlinked_root(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    root = tmp_path / "root"
    root.symlink_to(target)

    with pytest.raises(TransportError, match="not a private directory"):
        await _create(root / "child")

    assert not (target / "child").exists()


async def test_refuses_a_root_that_is_a_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.write_text("")

    with pytest.raises(TransportError, match="not a private directory"):
        await _create(root / "child")


async def test_refuses_root_of_other_user() -> None:
    root = Path("/root")
    if os.getuid() == 0 or not root.is_dir() or root.lstat().st_uid != 0:
        pytest.skip("needs a non-root user and a root-owned /root")

    with pytest.raises(TransportError, match="not a private directory"):
        await _create(root / "diavlos-never-created")


async def test_refuses_an_existing_directory(tmp_path: Path) -> None:
    root = tmp_path / "root"
    directory = root / "child"
    directory.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)

    with pytest.raises(TransportError):
        await _create(directory)


@pytest.mark.usefixtures("permissive_umask")
async def test_root_command_makes_only_the_root(tmp_path: Path) -> None:
    root = tmp_path / "root"

    await LocalTransport().run(private_root_command(PurePosixPath(root)))

    assert _mode(root) == 0o700
    assert list(root.iterdir()) == []


async def test_refuses_symlinked_root(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    root = tmp_path / "root"
    root.symlink_to(target)

    with pytest.raises(TransportError, match="not a private directory"):
        await LocalTransport().run(private_root_command(PurePosixPath(root)))


@pytest.mark.usefixtures("permissive_umask")
async def test_intermediate_directories(tmp_path: Path) -> None:
    """Creates private intermediate directories inside a named root."""
    root = tmp_path / "root"
    directory = root / "spool" / "token"

    for created in (directory, root / "spool" / "other"):
        await LocalTransport().run(
            private_directory_command(PurePosixPath(created), root=PurePosixPath(root))
        )

    assert [_mode(path) for path in (root, root / "spool", directory)] == [0o700] * 3
    assert sorted(path.name for path in (root / "spool").iterdir()) == ["other", "token"]


async def test_refuses_exposed_root(
    tmp_path: Path,
) -> None:
    """A named root others can reach is refused before anything is made."""
    root = tmp_path / "root"
    root.mkdir()
    root.chmod(0o755)
    command = private_directory_command(
        PurePosixPath(root / "spool" / "token"), root=PurePosixPath(root)
    )

    with pytest.raises(TransportError, match="not a private directory"):
        await LocalTransport().run(command)

    assert list(root.iterdir()) == []


@pytest.mark.parametrize("root", ["/tmp/other", "/tmp/a/child"])
def test_refuses_unrelated_root(root: str) -> None:
    with pytest.raises(ValueError, match="is not inside"):
        private_directory_command(PurePosixPath("/tmp/a/child"), root=PurePosixPath(root))


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(("mode", "safe"), [(0o755, True), (0o1777, True), (0o777, False)])
def test_safe_parent_in_each_shell(tmp_path: Path, shell: str, mode: int, *, safe: bool) -> None:
    parent = tmp_path / "it's a parent"
    parent.mkdir()
    parent.chmod(mode)

    command = safe_parent_command(PurePosixPath(parent))
    done = subprocess.run([shell, "-c", command], capture_output=True, text=True, check=False)

    assert (done.returncode == 0) is safe
    assert ("sticky bit" in done.stderr) is not safe


async def test_parent_of_root_is_safe() -> None:
    """Root can replace everything anyway. A directory of another user is refused."""
    await LocalTransport().run(safe_parent_command(PurePosixPath("/usr")))


async def test_parent_of_another_user_is_refused() -> None:
    """The owner of a directory can rename what is in it, whatever its mode."""
    other = next(
        (path for path in Path("/var").rglob("*") if _is_foreign(path)),
        None,
    )
    if other is None:
        pytest.skip("needs a directory of a user that is neither root nor this one")

    with pytest.raises(TransportError, match="sticky bit"):
        await LocalTransport().run(safe_parent_command(PurePosixPath(other)))


def _is_foreign(path: Path) -> bool:
    status = path.lstat()
    return stat.S_ISDIR(status.st_mode) and status.st_uid not in {0, os.getuid()}
