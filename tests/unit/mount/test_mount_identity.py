# SPDX-License-Identifier: Apache-2.0
"""Tests that a recorded mount acts only on the mount Diavlos made, not on its path.

A tmux or dtach mount is made at its caller-chosen target. If it vanishes while its record
remains and something else is mounted there later, releasing or reconciling the record
must leave that newer mount alone. These tests run the real SSHFS provider commands
through a local shell, with `findmnt`, `fusermount3`, and `sshfs` replaced by scripts that
keep a mount table of one source name per path in files.
"""

import logging
from dataclasses import replace
from pathlib import Path

import pytest

from diavlos.exceptions import MountRecoveryError
from diavlos.mount import MountHealth, MountManager, MountSpec, ResolvedMount, SSHFSConfig
from diavlos.mount.sshfs import SSHFSProvider
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport

OURS = "diavlos-0123456789abcdef0123456789abcdef"
NEWER = "diavlos-fedcba9876543210fedcba9876543210"


class MountTable:
    """A fake destination mount table, one file per mounted path holding its source."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir()
        self.unmount_log = directory.parent / "unmounted"

    def entry(self, path: Path) -> Path:
        return self.directory / str(path).replace("/", "_")

    def mount(self, path: Path, source: str) -> None:
        self.entry(path).write_text(f"{source}\n")

    def source(self, path: Path) -> str | None:
        entry = self.entry(path)
        return entry.read_text().strip() if entry.exists() else None

    def unmounted(self) -> list[str]:
        return self.unmount_log.read_text().splitlines() if self.unmount_log.exists() else []


@pytest.fixture
def table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MountTable:
    table = MountTable(tmp_path / "table")
    entry = f'{table.directory}/$(printf %s "$path" | tr / _)'
    programs = {
        # findmnt -rn -o SOURCE --mountpoint PATH
        "findmnt": f'path=$5; [ -f "{entry}" ] || exit 1; cat "{entry}"',
        # fusermount3 -u -- PATH
        "fusermount3": f'path=$3; rm -- "{entry}" && printf "%s\\n" "$path" >> {table.unmount_log}',
        # sshfs ... -o fsname=TAG ... SOURCE PATH
        "sshfs": (
            "for argument; do case $argument in fsname=*) tag=${argument#fsname=};; esac; "
            f'path=$argument; done; printf "%s\\n" "$tag" > "{entry}"'
        ),
    }
    for name, body in programs.items():
        script = tmp_path / name
        script.write_text(f"#!/bin/sh\n{body}\n")
        script.chmod(0o755)
    monkeypatch.setattr(SSHFSProvider, "findmnt_executable", str(tmp_path / "findmnt"))
    monkeypatch.setattr(SSHFSProvider, "unmount_executables", (str(tmp_path / "fusermount3"),))
    monkeypatch.setattr(SSHFSProvider, "executable", str(tmp_path / "sshfs"))
    return table


def _manager(target: Path, tag: str | None) -> tuple[MountManager, SessionRegistry]:
    """Record one owned tmux mount at `target`, in a directory Diavlos created."""
    registry = SessionRegistry()
    mount = ResolvedMount(
        MountSpec("/source", str(target)),
        str(target),
        state=ResourceState.OWNED,
        directory_created=True,
        tag=tag,
    )
    registry.set_session(
        "handle",
        {
            "handle_id": "handle",
            "host": None,
            "session_name": "diavlos-test",
            "workspace": "/workspace",
            "mounts": [mount.to_dict()],
            "mount_config": SSHFSConfig(source_host="caller").to_dict(),
            "session_root": {"path": "/tmp/diavlos-session-handle", "state": "planned"},
        },
        SessionType.TMUX,
    )
    return MountManager(LocalTransport(), registry, "handle"), registry


def _recorded(registry: SessionRegistry) -> list[ResolvedMount]:
    record = registry.get_session("handle")
    assert record is not None
    return [ResolvedMount.from_dict(item) for item in record["data"]["mounts"]]


async def test_release_spares_newer_mount(
    tmp_path: Path, table: MountTable, caplog: pytest.LogCaptureFixture
) -> None:
    """Releasing an old record leaves a newer mount at its target."""
    target = tmp_path / "target"
    target.mkdir()
    table.mount(target, NEWER)
    manager, registry = _manager(target, OURS)

    assert await manager.health_all(manager.items) == [MountHealth.FOREIGN]
    await manager.release_all()

    assert table.unmounted() == []
    assert table.source(target) == NEWER
    assert target.is_dir()
    assert _recorded(registry)[0].state is ResourceState.RELEASED
    assert caplog.record_tuples == [
        (
            "diavlos.mount.manager",
            logging.WARNING,
            (
                f"Session 'handle': {target} does not hold the recorded mount {OURS}; "
                "leaving that mount and its directory"
            ),
        )
    ]


async def test_remove_spares_newer_mount(tmp_path: Path, table: MountTable) -> None:
    """Removing an old record leaves a newer mount at its target."""
    target = tmp_path / "target"
    target.mkdir()
    table.mount(target, "alice@elsewhere:/data")
    manager, registry = _manager(target, OURS)

    assert await manager.remove(str(target)) == []

    assert table.source(target) == "alice@elsewhere:/data"
    assert _recorded(registry) == []


async def test_reconcile_reports_newer_mount(tmp_path: Path, table: MountTable) -> None:
    """Reconcile reports a newer mount without touching it."""
    target = tmp_path / "target"
    target.mkdir()
    table.mount(target, NEWER)
    manager, registry = _manager(target, OURS)
    before = _recorded(registry)

    with pytest.raises(MountRecoveryError, match="not the one Diavlos made"):
        await manager.reconcile()

    assert table.source(target) == NEWER
    assert table.unmounted() == []
    assert _recorded(registry) == before


async def test_reconcile_drops_released_record(tmp_path: Path, table: MountTable) -> None:
    """Reconcile drops a released record whose path holds a newer mount."""
    target = tmp_path / "target"
    target.mkdir()
    table.mount(target, NEWER)
    manager, registry = _manager(target, OURS)
    [mount] = _recorded(registry)
    released = replace(mount, state=ResourceState.RELEASED)
    registry.update_session_data("handle", {"mounts": [released.to_dict()]})

    assert await manager.reconcile() == []

    assert table.source(target) == NEWER
    assert _recorded(registry) == []


async def test_release_unmounts_tagged_mount(tmp_path: Path, table: MountTable) -> None:
    """Releasing the mount with the recorded tag unmounts it."""
    target = tmp_path / "target"
    target.mkdir()
    table.mount(target, OURS)
    manager, registry = _manager(target, OURS)

    assert await manager.health_all(manager.items) == [MountHealth.HEALTHY]
    await manager.release_all()

    assert table.unmounted() == [str(target)]
    assert not target.exists()
    assert _recorded(registry)[0].state is ResourceState.RELEASED


async def test_recovery_records_new_tag(tmp_path: Path, table: MountTable) -> None:
    """A recovered mount is recorded with a new tag before it is made."""
    target = tmp_path / "target"
    target.mkdir()
    manager, registry = _manager(target, OURS)

    [recovered] = await manager.reconcile()

    assert recovered.tag not in {None, OURS}
    assert table.source(target) == recovered.tag
    assert _recorded(registry) == [recovered]
    await manager.release_all()
    assert table.unmounted() == [str(target)]
