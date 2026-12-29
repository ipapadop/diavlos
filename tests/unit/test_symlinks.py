# SPDX-License-Identifier: Apache-2.0
"""Copies must not follow a symlink out of what the caller asked to copy."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from diavlos.exceptions import TransportError
from diavlos.session import DockerSession
from diavlos.symlinks import links_out_command, refuse_links_out
from diavlos.transport import LocalTransport, SSHTransport
from tests.unit.fakes import active_record, registry_mock

LINKS_OUT = {
    "absolute": "{outside}",
    "relative": "../../secret",
    "sibling with the same prefix": "../../tree-other",
    "directory": "../..",
    # Reads as a path in the tree, but `loop` leads to the tree itself.
    "through another link": "../loop/../secret",
}


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A directory whose own links all stay in it, beside files that they must not reach."""
    (tmp_path / "secret").write_text("secret")
    (tmp_path / "tree-other").write_text("secret")
    root = tmp_path / "tree"
    (root / "sub").mkdir(parents=True)
    (root / "file").write_text("content")
    (root / "sub" / "good").symlink_to("../file")
    return root


def _add_link(tree: Path, target: str) -> None:
    if "loop" in target:
        (tree / "loop").symlink_to(".")
    (tree / "sub" / "bad").symlink_to(target.format(outside=tree.parent / "secret"))


@pytest.mark.parametrize("target", LINKS_OUT.values(), ids=LINKS_OUT)
async def test_local_push_refuses_links_out(tree: Path, target: str) -> None:
    _add_link(tree, target)

    with pytest.raises(TransportError, match=r"lead out of it.*: 'sub/bad'$"):
        await LocalTransport().push(tree, str(tree.parent / "copy"))

    assert not (tree.parent / "copy").exists()


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_push_refuses_links_out(mock_run: MagicMock, tree: Path) -> None:
    transport = SSHTransport("remote-host", multiplex=False)
    await transport.push(tree, "/tmp/copy")
    assert mock_run.call_count == 1

    _add_link(tree, "{outside}")
    with pytest.raises(TransportError, match="lead out of it"):
        await transport.push(tree, "/tmp/copy")

    assert mock_run.call_count == 1


async def test_links_inside_are_followed(tree: Path) -> None:
    await LocalTransport().push(tree, str(tree.parent / "copy"))

    copied = tree.parent / "copy" / "sub" / "good"
    assert not copied.is_symlink()
    assert copied.read_text() == "content"


async def test_named_link_is_followed(tree: Path) -> None:
    """The caller chose this path, so it isn't a link that the tree brought along."""
    (tree.parent / "to-file").symlink_to("secret")
    (tree.parent / "to-tree").symlink_to("tree")

    await LocalTransport().push(tree.parent / "to-file", str(tree.parent / "file-copy"))
    await LocalTransport().push(tree.parent / "to-tree", str(tree.parent / "tree-copy"))

    assert (tree.parent / "file-copy").read_text() == "secret"
    assert (tree.parent / "tree-copy" / "file").read_text() == "content"


def test_error_names_some_links(tree: Path) -> None:
    """A link can have a name that would control the terminal."""
    for index in range(4):
        (tree / f"\x1b[2J{index}").symlink_to("/etc")

    with pytest.raises(TransportError, match="and 1 more") as raised:
        refuse_links_out(tree)

    assert "\x1b" not in str(raised.value)


@pytest.mark.parametrize("target", [*LINKS_OUT.values(), "missing/file"])
async def test_command_finds_links_out(tree: Path, target: str) -> None:
    transport = LocalTransport()
    assert await transport.run(links_out_command(PurePosixPath(tree))) == ""

    _add_link(tree, target)

    found = await transport.run(links_out_command(PurePosixPath(tree)))
    assert found.splitlines() == [f"{tree}/sub/bad"]


async def test_command_below_a_symlink(tree: Path) -> None:
    """`/tmp` is a symlink on macOS."""
    (tree.parent / "tmp").symlink_to(".")

    assert await LocalTransport().run(links_out_command(tree.parent / "tmp" / "tree")) == ""


async def test_command_fails_without_directory(tmp_path: Path) -> None:
    """No output must not mean that nothing was checked."""
    with pytest.raises(TransportError):
        await LocalTransport().run(links_out_command(PurePosixPath(tmp_path / "missing")))


@pytest.mark.parametrize("nested", [False, True])
async def test_docker_pull_refuses_links_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, nested: bool
) -> None:
    """What `docker cp` staged must not lead the second copy out of the staging directory."""
    staging = tmp_path / "staging"
    staging.mkdir()
    (tmp_path / "secret").write_text("secret")
    session = DockerSession(
        transport=LocalTransport(),
        handle_id="test-handle",
        host=None,
        container_id="container-id",
        image="alpine:3.20",
        docker_client=MagicMock(),
        registry=registry_mock(**{"get_session.return_value": active_record("test-handle")}),
    )

    @asynccontextmanager
    async def host_staging() -> AsyncGenerator[PurePosixPath]:
        yield PurePosixPath(staging)

    def docker_cp(_staging: PurePosixPath, _source: str, destination: str) -> None:
        link = Path(destination)
        if nested:
            link.mkdir()
            link /= "link"
        link.symlink_to(tmp_path / "secret")

    monkeypatch.setattr(session, "_host_staging", host_staging)
    monkeypatch.setattr(session, "_run_docker_cp", AsyncMock(side_effect=docker_cp))

    name = "report/link" if nested else "report"
    with pytest.raises(TransportError, match=f"'/data/report'.*: '{name}'$"):
        await session.sync_remote_to_local("/data/report", tmp_path / "pulled")

    assert not (tmp_path / "pulled").exists()
