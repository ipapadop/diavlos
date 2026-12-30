# SPDX-License-Identifier: Apache-2.0
"""Behavior tests for provider-independent multi-mount orchestration."""

import asyncio
import logging
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest

from diavlos.concurrency import settled
from diavlos.exceptions import (
    CleanupFailure,
    MountCleanupError,
    MountConfigurationError,
    MountRecoveryError,
    MountSetupError,
    RegistryConflictError,
    RegistryDataError,
    TransportError,
)
from diavlos.mount import MountHealth, MountManager, MountSpec, ResolvedMount, SSHFSConfig
from diavlos.mount.directories import DirectoryState
from diavlos.mount.provider import MountProvider
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, Transport
from diavlos.transport.releasing import release_time_limit
from tests.unit.fakes import cancelled_during, tmux_data

SSHFS_CONFIG = SSHFSConfig(source_host="caller")
TAGS = ("diavlos-" + "0" * 32, "diavlos-" + "1" * 32)


class RecordingTransport(Transport):
    """Simulate destination directory operations without a real filesystem."""

    def __init__(
        self,
        directory_states: Sequence[str] = (),
        *,
        fail_mkdir_paths: frozenset[str] = frozenset(),
        fail_rmdir_paths: frozenset[str] = frozenset(),
        registry: SessionRegistry | None = None,
        handle_id: str = "handle",
    ) -> None:
        self._directory_states = list(directory_states)
        self._fail_mkdir_paths = fail_mkdir_paths
        self._fail_rmdir_paths = fail_rmdir_paths
        self._registry = registry
        self._handle_id = handle_id
        self.commands: list[str] = []
        self.created: list[str] = []
        self.removed: list[str] = []
        self.states_at_create: list[ResourceState] = []
        self.states_at_staging_create: list[list[ResourceState]] = []
        self.handle_states_at_staging_create: list[ResourceState | None] = []

    async def run(self, command: str) -> str:
        self.commands.append(command)
        # A directory in the session root is made only once the root is verified private.
        _, verified, command = command.rpartition(" && mkdir ")
        command = f"mkdir {command}" if verified else command
        if "__DIAVLOS_DIRECTORY_" in command:
            if not self._directory_states:
                msg = "unexpected directory inspection"
                raise AssertionError(msg)
            return f"__DIAVLOS_DIRECTORY_{self._directory_states.pop(0).upper()}__\n"
        arguments = shlex.split(command)
        if arguments[:1] == ["mkdir"]:
            path = arguments[-1]
            self.created.append(path)
            if self._registry is not None:
                mounts = persisted_mounts(self._registry, self._handle_id)
                if path == f"/tmp/diavlos-session-{self._handle_id}/mounts":
                    self.states_at_staging_create.append([mount.state for mount in mounts])
                    record = self._registry.get_session(self._handle_id)
                    assert record is not None
                    handle_data = record["data"].get("mount_handle_directory")
                    self.handle_states_at_staging_create.append(
                        ResourceState(handle_data["state"]) if handle_data is not None else None
                    )
                elif path != f"/tmp/diavlos-session-{self._handle_id}/mounts/late":
                    mount = next(item for item in mounts if item.host_path == path)
                    self.states_at_create.append(mount.state)
            if path in self._fail_mkdir_paths:
                msg = f"mkdir result was lost for {path}"
                raise TransportError(msg)
            return ""
        if arguments[:1] == ["rmdir"]:
            path = arguments[2]
            self.removed.append(path)
            if path in self._fail_rmdir_paths:
                msg = f"rmdir failed for {path}"
                raise TransportError(msg)
            return ""
        msg = f"unexpected command: {command}"
        raise AssertionError(msg)

    async def interactive(self, command: str) -> None:
        raise NotImplementedError

    async def push(self, local_path: str, remote_path: str) -> None:
        raise NotImplementedError

    async def pull(self, remote_path: str, local_path: str) -> None:
        raise NotImplementedError


class RecordingProvider(MountProvider):
    """Record only the external provider operations owned by the manager."""

    def __init__(
        self,
        health: MountHealth | Sequence[MountHealth] = MountHealth.ABSENT,
        *,
        fail_mount_index: int | None = None,
        fail_mount_after_index: int | None = None,
        fail_unmount_paths: frozenset[str] = frozenset(),
        fail_health_paths: frozenset[str] = frozenset(),
        health_barrier: asyncio.Barrier | None = None,
        registry: SessionRegistry | None = None,
        handle_id: str = "handle",
    ) -> None:
        self._health = list(health) if not isinstance(health, MountHealth) else None
        self._default_health = health if isinstance(health, MountHealth) else MountHealth.ABSENT
        self._fail_mount_index = fail_mount_index
        self._fail_mount_after_index = fail_mount_after_index
        self._fail_unmount_paths = fail_unmount_paths
        self._fail_health_paths = fail_health_paths
        self._health_barrier = health_barrier
        self._registry = registry
        self._handle_id = handle_id
        self.capability_checks = 0
        self.health_paths: list[str] = []
        self.mounted: list[ResolvedMount] = []
        self.unmounted: list[str] = []
        self.stopped: list[str] = []
        self.states_at_mount: list[ResourceState] = []
        self.tags_at_mount: list[str | None] = []
        self.tags_used: list[str | None] = []
        self.limits_at_unmount: list[float | None] = []
        self.events: list[tuple[str, str]] = []
        self._ambiguous_mounts: set[str] = set()

    async def check_capabilities(self) -> None:
        self.capability_checks += 1

    async def health(self, mount_path: str, tag: str | None = None) -> MountHealth:
        self.health_paths.append(mount_path)
        self.tags_used.append(tag)
        self.events.append(("health", mount_path))
        if self._health_barrier is not None:
            # Only a probe that overlaps the others reaches the barrier in time.
            async with asyncio.timeout(10):
                await self._health_barrier.wait()
        if mount_path in self._fail_health_paths:
            msg = f"cannot inspect {mount_path}"
            raise TransportError(msg)
        if mount_path in self._ambiguous_mounts:
            return MountHealth.HEALTHY
        if self._health is not None:
            return self._health.pop(0)
        return self._default_health

    async def mount(self, mount: ResolvedMount) -> None:
        self.events.append(("mount", mount.host_path))
        if self._registry is not None:
            persisted = persisted_mounts(self._registry, self._handle_id)
            current = next(item for item in persisted if item.host_path == mount.host_path)
            self.states_at_mount.append(current.state)
            self.tags_at_mount.append(current.tag)
        if self._fail_mount_index == len(self.mounted):
            msg = f"mount failed for {mount.host_path}"
            raise MountSetupError(msg)
        self.mounted.append(mount)
        if self._fail_mount_after_index == len(self.mounted) - 1:
            self._ambiguous_mounts.add(mount.host_path)
            msg = f"mount result was lost for {mount.host_path}"
            raise MountSetupError(msg)

    async def stop_unfinished(self, tag: str) -> None:
        self.events.append(("stop", tag))
        self.stopped.append(tag)

    async def unmount(self, mount_path: str, tag: str) -> None:
        self.events.append(("unmount", mount_path))
        self.tags_used.append(tag)
        self.limits_at_unmount.append(release_time_limit(60))
        self.unmounted.append(mount_path)
        if mount_path in self._fail_unmount_paths:
            msg = f"unmount failed for {mount_path}"
            raise MountCleanupError(msg, [])


def make_registry(tmp_path: Path, *, handle_id: str = "handle") -> SessionRegistry:
    registry = SessionRegistry()
    registry.set_session(
        handle_id,
        tmux_data(handle_id, mounts=[]),
        SessionType.TMUX,
        state=SessionRecordState.CREATING,
    )
    return registry


def make_manager(
    tmp_path: Path,
    provider: RecordingProvider,
    directory_states: Sequence[str] = (),
    *,
    fail_mkdir_paths: frozenset[str] = frozenset(),
    fail_rmdir_paths: frozenset[str] = frozenset(),
    handle_id: str = "handle",
) -> tuple[MountManager, RecordingTransport, SessionRegistry]:
    registry = make_registry(tmp_path, handle_id=handle_id)
    provider._registry = registry
    provider._handle_id = handle_id
    transport = RecordingTransport(
        directory_states,
        fail_mkdir_paths=fail_mkdir_paths,
        fail_rmdir_paths=fail_rmdir_paths,
        registry=registry,
        handle_id=handle_id,
    )
    manager = MountManager(transport, registry, handle_id, provider=provider)
    return manager, transport, registry


def persisted_mounts(registry: SessionRegistry, handle_id: str = "handle") -> list[ResolvedMount]:
    record = registry.get_session(handle_id)
    assert record is not None
    return [ResolvedMount.from_dict(item) for item in record["data"]["mounts"]]


def resolved(
    *paths: str,
    state: ResourceState = ResourceState.OWNED,
    directory_created: bool = False,
) -> list[ResolvedMount]:
    return [
        ResolvedMount(
            MountSpec(f"/source/{index}", path),
            path,
            state=state,
            directory_created=directory_created,
        )
        for index, path in enumerate(paths)
    ]


def seed_mounts(registry: SessionRegistry, mounts: Sequence[ResolvedMount]) -> None:
    registry.update_session_data("handle", {"mounts": [mount.to_dict() for mount in mounts]})


def seed_handle_directory(
    registry: SessionRegistry,
    state: ResourceState,
    *,
    directory_created: bool,
) -> None:
    registry.update_session_data(
        "handle",
        {
            "mount_handle_directory": {
                "path": "/tmp/diavlos-session-handle/mounts",
                "state": state.value,
                "directory_created": directory_created,
            }
        },
    )


def persisted_handle_directory(registry: SessionRegistry) -> dict[str, object]:
    record = registry.get_session("handle")
    assert record is not None
    return record["data"]["mount_handle_directory"]


def test_rejects_nested_targets() -> None:
    """A nested target must not create a mount that hides another declaration."""
    with pytest.raises(MountConfigurationError, match="nested"):
        MountManager.validate_specs([MountSpec("/a", "/mnt"), MountSpec("/b", "/mnt/child")])


@pytest.mark.parametrize(
    ("first", "second"),
    [("/mnt", "/mnt/"), ("/a/../mnt", "/mnt")],
)
def test_rejects_duplicate_targets(first: str, second: str) -> None:
    """Equivalent target spellings must not bypass duplicate detection."""
    with pytest.raises(MountConfigurationError, match="duplicate"):
        MountManager.validate_specs([MountSpec("/a", first), MountSpec("/b", second)])


async def test_validation_precedes_inspection(tmp_path: Path) -> None:
    """An invalid declaration set must cause no destination-side operation."""
    provider = RecordingProvider()
    manager, transport, _ = make_manager(tmp_path, provider)

    with pytest.raises(MountConfigurationError):
        await manager.prepare(
            [MountSpec("/a", "/mnt"), MountSpec("/b", "/mnt/child")],
            staged=False,
        )

    assert provider.capability_checks == 0
    assert provider.health_paths == []
    assert transport.commands == []


async def test_prepare_tracks_created_directory(
    tmp_path: Path,
) -> None:
    """Creating a missing target must persist ownership before mkdir and mount."""
    provider = RecordingProvider()
    manager, transport, registry = make_manager(tmp_path, provider, ["absent"])

    result = await manager.prepare([MountSpec("/source", "/public-target")], staged=False)

    assert result == [
        ResolvedMount(
            MountSpec("/source", "/public-target"),
            "/public-target",
            state=ResourceState.OWNED,
            directory_created=True,
            tag=result[0].tag,
        )
    ]
    assert result[0].tag is not None
    assert transport.created == ["/public-target"]
    assert transport.states_at_create == [ResourceState.ACQUIRING]
    assert provider.states_at_mount == [ResourceState.ACQUIRING]
    assert provider.tags_at_mount == [result[0].tag]
    assert provider.mounted[0].tag == result[0].tag
    assert persisted_mounts(registry) == result


async def test_prepare_keeps_caller_directory(tmp_path: Path) -> None:
    """An existing empty directory must never be recorded as Diavlos-created."""
    provider = RecordingProvider()
    manager, transport, _ = make_manager(tmp_path, provider, ["empty"])

    result = await manager.prepare([MountSpec("/source", "/target")], staged=False)

    assert result[0].host_path == "/target"
    assert result[0].directory_created is False
    assert transport.created == []


@pytest.mark.parametrize("unsafe_state", ["nonempty", "symlink"])
async def test_prepare_inspects_before_mutation(
    tmp_path: Path,
    unsafe_state: str,
) -> None:
    """A later unsafe target must reject the batch before any target is acquired."""
    provider = RecordingProvider()
    manager, transport, registry = make_manager(tmp_path, provider, ["absent", unsafe_state])
    specs = [MountSpec("/a", "/first"), MountSpec("/b", "/second")]

    with pytest.raises(MountSetupError):
        await manager.prepare(specs, staged=False)

    assert provider.mounted == []
    assert provider.unmounted == []
    assert transport.created == []
    assert [mount.state for mount in persisted_mounts(registry)] == [
        ResourceState.PLANNED,
        ResourceState.PLANNED,
    ]


@pytest.mark.parametrize("directory_state", ["symlink", "not_directory", "nonempty"])
async def test_prepare_rejects_unsafe_target_state(tmp_path: Path, directory_state: str) -> None:
    """Preparation must not mount over a symlink, file, or non-empty directory."""
    provider = RecordingProvider()
    manager, _, _ = make_manager(tmp_path, provider, [directory_state])

    with pytest.raises(MountSetupError):
        await manager.prepare([MountSpec("/source", "/target")], staged=False)

    assert provider.mounted == []


@pytest.mark.parametrize("health", [MountHealth.HEALTHY, MountHealth.STALE, MountHealth.FOREIGN])
async def test_prepare_rejects_occupied_mountpoint(tmp_path: Path, health: MountHealth) -> None:
    """Preparation must not adopt or disturb a pre-existing mountpoint."""
    provider = RecordingProvider(health)
    manager, transport, _ = make_manager(tmp_path, provider)

    with pytest.raises(MountSetupError, match="already mounted"):
        await manager.prepare([MountSpec("/source", "/target")], staged=False)

    assert transport.commands == []
    assert provider.unmounted == []


async def test_docker_paths(tmp_path: Path) -> None:
    """Caller-controlled mount text must never enter a Docker host staging path."""
    provider = RecordingProvider()
    manager, transport, _ = make_manager(
        tmp_path,
        provider,
        ["absent"],
        handle_id="safe-handle",
    )
    specs = [
        MountSpec("/source/../../secret", "/container/../../escape"),
        MountSpec("/another", "/second"),
    ]

    result = await manager.prepare(specs, staged=True)

    points = [f"/tmp/diavlos-session-safe-handle/mounts/{mount.tag}" for mount in result]
    assert [mount.host_path for mount in result] == points
    assert all(mount.directory_created for mount in result)
    assert provider.health_paths == []
    assert transport.created == ["/tmp/diavlos-session-safe-handle/mounts", *points]
    assert all("0700" in command for command in transport.commands if command.startswith("mkdir"))
    assert transport.states_at_staging_create == [
        [ResourceState.PLANNED, ResourceState.PLANNED],
    ]
    assert transport.handle_states_at_staging_create == [ResourceState.ACQUIRING]


def test_docker_rejects_unsafe_handle(tmp_path: Path) -> None:
    """A traversal handle must not escape the fixed Docker staging root."""
    provider = RecordingProvider()
    # The registry refuses such a handle, so the manager is built for one it never stored.
    _, transport, registry = make_manager(tmp_path, provider)

    with pytest.raises(RegistryDataError, match="handle"):
        MountManager(transport, registry, "../escape", provider=provider)

    assert provider.capability_checks == 0
    assert transport.commands == []


def test_own_staging_directory(tmp_path: Path) -> None:
    """A root shared by every session belongs to whichever user creates it first."""
    first, _, _ = make_manager(tmp_path, RecordingProvider(), handle_id="first")
    second, _, _ = make_manager(tmp_path, RecordingProvider(), handle_id="second")

    assert first.late_directory == "/tmp/diavlos-session-first/mounts/late"
    assert second.late_directory == "/tmp/diavlos-session-second/mounts/late"


@pytest.mark.parametrize("existing", ["empty", "symlink", "not_directory", "nonempty"])
async def test_docker_rejects_existing_directory(tmp_path: Path, existing: str) -> None:
    """A staging directory that exists, private or not, was not made for this session."""
    provider = RecordingProvider()
    manager, transport, _ = make_manager(tmp_path, provider, [existing])

    with pytest.raises(MountSetupError, match="Handle directory"):
        await manager.prepare([MountSpec("/source", "/target")], staged=True)

    assert transport.created == []


async def test_docker_ambiguous_creation(tmp_path: Path) -> None:
    """A handle mkdir that succeeds before reporting failure must be removed safely."""
    provider = RecordingProvider()
    handle_root = "/tmp/diavlos-session-handle/mounts"
    manager, transport, registry = make_manager(
        tmp_path,
        provider,
        ["absent", "empty"],
        fail_mkdir_paths=frozenset({handle_root}),
    )

    with pytest.raises(MountSetupError) as excinfo:
        await manager.prepare([MountSpec("/source", "/target")], staged=True)

    assert excinfo.value.cleanup_error is None
    assert transport.removed == [handle_root]
    assert persisted_mounts(registry)[0].state is ResourceState.PLANNED
    assert persisted_handle_directory(registry)["state"] == ResourceState.RELEASED.value


async def test_docker_ambiguous_removal_failure(tmp_path: Path) -> None:
    """An ambiguous handle mkdir must retain cleanup attribution if rmdir also fails."""
    provider = RecordingProvider()
    handle_root = "/tmp/diavlos-session-handle/mounts"
    manager, _, registry = make_manager(
        tmp_path,
        provider,
        ["absent", "empty"],
        fail_mkdir_paths=frozenset({handle_root}),
        fail_rmdir_paths=frozenset({handle_root}),
    )

    with pytest.raises(MountSetupError) as excinfo:
        await manager.prepare([MountSpec("/source", "/target")], staged=True)

    assert excinfo.value.cleanup_error is not None
    assert excinfo.value.cleanup_error.failures[0].locator == handle_root
    assert excinfo.value.cleanup_error.failures[0].resource_type == "directory"
    assert persisted_handle_directory(registry)["state"] == ResourceState.ACQUIRING.value


async def test_prepare_rolls_back_in_reverse_order(tmp_path: Path) -> None:
    """A later mount failure must normally unmount every acquired mount in reverse order."""
    provider = RecordingProvider(fail_mount_index=2)
    manager, _, _ = make_manager(tmp_path, provider, ["empty", "empty", "empty"])
    specs = [
        MountSpec("/a", "/first"),
        MountSpec("/b", "/second"),
        MountSpec("/c", "/third"),
    ]

    with pytest.raises(MountSetupError):
        await manager.prepare(specs, staged=False)

    assert provider.unmounted == ["/second", "/first"]


async def test_rollback_removes_created_only(tmp_path: Path) -> None:
    """Rollback must retain caller-owned targets while removing owned empty directories."""
    provider = RecordingProvider(fail_mount_index=2)
    manager, transport, _ = make_manager(
        tmp_path,
        provider,
        ["absent", "empty", "empty", "empty"],
    )
    specs = [
        MountSpec("/a", "/first"),
        MountSpec("/b", "/second"),
        MountSpec("/c", "/third"),
    ]

    with pytest.raises(MountSetupError):
        await manager.prepare(specs, staged=False)

    assert transport.removed == ["/first"]


async def test_rollback_failure_is_aggregated(tmp_path: Path) -> None:
    """Rollback failures must not replace the setup failure or stop later cleanup."""
    provider = RecordingProvider(
        fail_mount_index=2,
        fail_unmount_paths=frozenset({"/second"}),
    )
    manager, _, _ = make_manager(tmp_path, provider, ["empty", "empty", "empty"])
    specs = [
        MountSpec("/a", "/first"),
        MountSpec("/b", "/second"),
        MountSpec("/c", "/third"),
    ]

    with pytest.raises(MountSetupError) as excinfo:
        await manager.prepare(specs, staged=False)

    assert isinstance(excinfo.value.__cause__, MountSetupError)
    assert excinfo.value.cleanup_error is not None
    assert excinfo.value.cleanup_error.failures == [
        CleanupFailure("mount", "sshfs", "/second", excinfo.value.cleanup_error.failures[0].error)
    ]
    assert isinstance(excinfo.value.cleanup_error.failures[0].error, MountCleanupError)
    assert provider.unmounted == ["/second", "/first"]


async def test_rollback_inspects_ambiguous_mount(tmp_path: Path) -> None:
    """A mount that succeeded before reporting failure must still be normally unmounted."""
    provider = RecordingProvider(fail_mount_after_index=0)
    manager, _, registry = make_manager(tmp_path, provider, ["empty"])

    with pytest.raises(MountSetupError):
        await manager.prepare([MountSpec("/source", "/target")], staged=False)

    assert provider.unmounted == ["/target"]
    assert persisted_mounts(registry)[0].state is ResourceState.RELEASED


async def test_reconcile_healthy_mount_is_a_noop(tmp_path: Path) -> None:
    """A healthy mount must not be unmounted, traversed, or remounted."""
    mounts = resolved("/target")
    provider = RecordingProvider(MountHealth.HEALTHY)
    manager, transport, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)

    result = await manager.reconcile()

    assert result == mounts
    assert provider.unmounted == []
    assert provider.mounted == []
    assert transport.commands == []


@pytest.mark.parametrize("state", [ResourceState.ACQUIRING, ResourceState.RESTORING])
async def test_reconcile_promotes_healthy_mount(tmp_path: Path, state: ResourceState) -> None:
    """Health proof must close the crash window after mount but before the OWNED save."""
    mounts = resolved("/target", state=state)
    provider = RecordingProvider(MountHealth.HEALTHY)
    manager, transport, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)

    result = await manager.reconcile()

    assert result[0].state is ResourceState.OWNED
    assert persisted_mounts(registry) == result
    assert provider.mounted == []
    assert provider.unmounted == []
    assert transport.commands == []


@pytest.mark.parametrize("health", [MountHealth.ABSENT, MountHealth.STALE, MountHealth.FOREIGN])
async def test_reconcile_gives_up_unended_add(tmp_path: Path, health: MountHealth) -> None:
    """Made again, a source that cannot be reached would fail every rebuild of the session."""
    kept = resolved("/kept")
    unfinished = resolved("/target", state=ResourceState.ACQUIRING, directory_created=True)
    provider = RecordingProvider([MountHealth.HEALTHY, health, health, health])
    manager, transport, registry = make_manager(tmp_path, provider, ["empty"])
    seed_mounts(registry, [*kept, *unfinished])

    result = await manager.reconcile()

    assert result == kept
    assert persisted_mounts(registry) == kept
    assert provider.mounted == []
    # It may still be connecting, also once it is in the mount table.
    assert provider.stopped == [unfinished[0].tag]
    assert provider.unmounted == (["/target"] if health is MountHealth.STALE else [])
    # The directory under another mount is not the session's to remove.
    assert transport.removed == ([] if health is MountHealth.FOREIGN else ["/target"])


@pytest.mark.parametrize("health", [MountHealth.HEALTHY, MountHealth.STALE])
async def test_reconcile_refuses_unowned_mount(tmp_path: Path, health: MountHealth) -> None:
    """A mount must not be adopted from a state that never owns it."""
    mounts = resolved("/target", state=ResourceState.RELEASED)
    provider = RecordingProvider(health)
    manager, _, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)

    with pytest.raises(MountRecoveryError, match="ownership"):
        await manager.reconcile()


async def test_reconcile_drops_planned_mount(tmp_path: Path) -> None:
    """A planned mount was never made, so whatever is at its target is not the session's."""
    owned = resolved("/kept")
    planned = resolved("/target", state=ResourceState.PLANNED)
    provider = RecordingProvider(MountHealth.HEALTHY)
    manager, _, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, [*owned, *planned])

    result = await manager.reconcile()

    assert [mount.host_path for mount in result] == ["/kept"]
    assert [m["host_path"] for m in registry.get_session("handle")["data"]["mounts"]] == ["/kept"]
    assert "/target" not in provider.health_paths
    assert provider.mounted == []
    assert provider.unmounted == []


async def test_reconcile_remounts_over_empty(tmp_path: Path) -> None:
    """Safe absence must write ahead and restore the mount without replacing its directory."""
    mounts = resolved("/target")
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, transport, registry = make_manager(tmp_path, provider, ["empty"])
    seed_mounts(registry, mounts)

    result = await manager.reconcile()

    assert result[0].state is ResourceState.OWNED
    assert provider.mounted[0].host_path == "/target"
    assert provider.states_at_mount == [ResourceState.RESTORING]
    assert provider.tags_at_mount == [result[0].tag] != [mounts[0].tag]
    assert transport.created == []
    assert persisted_mounts(registry) == result


@pytest.mark.parametrize("directory_state", ["absent", "symlink", "not_directory", "nonempty"])
async def test_reconcile_refuses_unsafe_directory(
    tmp_path: Path,
    directory_state: str,
) -> None:
    """Recovery must not recreate, follow, replace, or hide an unsafe target."""
    mounts = resolved("/target")
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, _, registry = make_manager(tmp_path, provider, [directory_state])
    seed_mounts(registry, mounts)

    with pytest.raises(MountRecoveryError, match="would hide files"):
        await manager.reconcile()

    assert provider.mounted == []
    assert persisted_mounts(registry) == mounts


@pytest.mark.parametrize("state", [ResourceState.OWNED, ResourceState.RESTORING])
async def test_reconcile_remounts_stale_mount(tmp_path: Path, state: ResourceState) -> None:
    """Stale recovery must use a normal unmount before inspecting and remounting.

    Only an interrupted restore is stopped: ending the program of a mount in use detaches it.
    """
    mounts = resolved("/target", state=state)
    provider = RecordingProvider(MountHealth.STALE)
    manager, transport, registry = make_manager(tmp_path, provider, ["empty"])
    seed_mounts(registry, mounts)

    await manager.reconcile()

    interrupted = [("stop", mounts[0].tag), ("health", "/target")]
    assert provider.events == [
        ("health", "/target"),
        *(interrupted if state is ResourceState.RESTORING else []),
        ("unmount", "/target"),
        ("mount", "/target"),
    ]
    assert len(transport.commands) == 1


async def test_reconcile_stale_nonempty_target(tmp_path: Path) -> None:
    """Stale recovery must stop rather than hiding files exposed by unmount."""
    mounts = resolved("/target")
    provider = RecordingProvider(MountHealth.STALE)
    manager, _, registry = make_manager(tmp_path, provider, ["nonempty"])
    seed_mounts(registry, mounts)

    with pytest.raises(MountRecoveryError, match="would hide files"):
        await manager.reconcile()

    assert provider.unmounted == ["/target"]
    assert provider.mounted == []


async def test_reconcile_stale_failed_unmount(tmp_path: Path) -> None:
    """A failed normal unmount must surface without a force/lazy retry or remount."""
    mounts = resolved("/target")
    provider = RecordingProvider(
        MountHealth.STALE,
        fail_unmount_paths=frozenset({"/target"}),
    )
    manager, transport, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)

    with pytest.raises(MountRecoveryError) as excinfo:
        await manager.reconcile()

    assert isinstance(excinfo.value.__cause__, MountCleanupError)
    assert provider.unmounted == ["/target"]
    assert provider.mounted == []
    assert transport.commands == []


async def test_release_in_reverse_order(
    tmp_path: Path,
) -> None:
    """One unmount failure must not prevent later reverse-order cleanup attempts."""
    mounts = resolved("/first", "/second", "/third")
    provider = RecordingProvider(
        MountHealth.HEALTHY,
        fail_unmount_paths=frozenset({"/third", "/first"}),
    )
    manager, _, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)

    with pytest.raises(MountCleanupError) as excinfo:
        await manager.release_all()

    assert provider.unmounted == ["/third", "/second", "/first"]
    assert [failure.locator for failure in excinfo.value.failures] == ["/third", "/first"]
    assert [mount.state for mount in persisted_mounts(registry)] == [
        ResourceState.OWNED,
        ResourceState.RELEASED,
        ResourceState.OWNED,
    ]


async def test_release_accepts_absent_mount(tmp_path: Path) -> None:
    """An already absent resource must be released idempotently without unmounting."""
    mounts = resolved("/target", state=ResourceState.ACQUIRING)
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, _, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)

    await manager.release_all()

    assert provider.unmounted == []
    assert persisted_mounts(registry)[0].state is ResourceState.RELEASED


async def test_release_accepts_missing_directory(tmp_path: Path) -> None:
    """A retry after external removal must not fail because the owned directory is gone."""
    registry = make_registry(tmp_path)
    missing_path = str(tmp_path / "already-removed")
    mounts = [
        ResolvedMount(
            MountSpec("/source", missing_path),
            missing_path,
            state=ResourceState.OWNED,
            directory_created=True,
        )
    ]
    seed_mounts(registry, mounts)
    manager = MountManager(
        LocalTransport(),
        registry,
        "handle",
        provider=RecordingProvider(MountHealth.ABSENT),
    )

    await manager.release_all()

    assert persisted_mounts(registry)[0].state is ResourceState.RELEASED


async def test_release_proves_directory_absent(
    tmp_path: Path,
) -> None:
    """A proven-absent owned directory must release without invoking rmdir."""
    mounts = resolved("/target", directory_created=True)
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, transport, registry = make_manager(
        tmp_path,
        provider,
        ["absent"],
        fail_rmdir_paths=frozenset({"/target"}),
    )
    seed_mounts(registry, mounts)

    await manager.release_all()

    assert transport.removed == []
    assert persisted_mounts(registry)[0].state is ResourceState.RELEASED


async def test_release_keeps_rmdir_failure(tmp_path: Path) -> None:
    """A genuine rmdir failure must remain aggregated and retryable after emptiness proof."""
    mounts = resolved("/target", directory_created=True)
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, transport, registry = make_manager(
        tmp_path,
        provider,
        ["empty"],
        fail_rmdir_paths=frozenset({"/target"}),
    )
    seed_mounts(registry, mounts)

    with pytest.raises(MountCleanupError) as excinfo:
        await manager.release_all()

    assert excinfo.value.failures[0].locator == "/target"
    assert "__DIAVLOS_DIRECTORY_" in transport.commands[0]
    assert transport.commands[1] == "rmdir -- /target"
    assert persisted_mounts(registry)[0].state is ResourceState.OWNED


async def test_release_removes_owned_only(tmp_path: Path) -> None:
    """Successful release must retain every caller-owned directory."""
    mounts = [
        ResolvedMount(
            MountSpec("/a", "/owned"),
            "/owned",
            state=ResourceState.OWNED,
            directory_created=True,
        ),
        ResolvedMount(
            MountSpec("/b", "/caller"),
            "/caller",
            state=ResourceState.OWNED,
            directory_created=False,
        ),
    ]
    provider = RecordingProvider(MountHealth.HEALTHY)
    manager, transport, registry = make_manager(tmp_path, provider, ["empty"])
    seed_mounts(registry, mounts)

    await manager.release_all()

    assert transport.removed == ["/owned"]
    assert all(mount.state is ResourceState.RELEASED for mount in persisted_mounts(registry))


async def test_release_skips_released(tmp_path: Path) -> None:
    """Retrying cleanup must not inspect or release a persisted released resource."""
    mounts = resolved("/target", state=ResourceState.RELEASED, directory_created=True)
    provider = RecordingProvider(MountHealth.HEALTHY)
    manager, transport, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)

    await manager.release_all()

    assert provider.health_paths == []
    assert provider.unmounted == []
    assert transport.removed == []


async def test_release_removes_handle_directory(tmp_path: Path) -> None:
    """Docker cleanup must remove the owned mount directories, then their parent directory."""
    mounts = [
        ResolvedMount(
            MountSpec("/a", "/container/a"),
            f"/tmp/diavlos-session-handle/mounts/{TAGS[0]}",
            tag=TAGS[0],
            state=ResourceState.OWNED,
            directory_created=True,
        ),
        ResolvedMount(
            MountSpec("/b", "/container/b"),
            f"/tmp/diavlos-session-handle/mounts/{TAGS[1]}",
            tag=TAGS[1],
            state=ResourceState.OWNED,
            directory_created=True,
        ),
    ]
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, transport, registry = make_manager(
        tmp_path,
        provider,
        ["empty", "empty", "empty"],
    )
    seed_mounts(registry, mounts)
    seed_handle_directory(registry, ResourceState.OWNED, directory_created=True)

    await manager.release_all()

    assert transport.removed == [
        f"/tmp/diavlos-session-handle/mounts/{TAGS[1]}",
        f"/tmp/diavlos-session-handle/mounts/{TAGS[0]}",
        "/tmp/diavlos-session-handle/mounts",
    ]


async def test_release_handle_directory_failure(tmp_path: Path) -> None:
    """A leaked owned handle directory must keep cleanup pending for retry."""
    handle_root = "/tmp/diavlos-session-handle/mounts"
    mounts = [
        ResolvedMount(
            MountSpec("/a", "/container/a"),
            f"{handle_root}/{TAGS[0]}",
            tag=TAGS[0],
            state=ResourceState.OWNED,
            directory_created=True,
        )
    ]
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, transport, registry = make_manager(
        tmp_path,
        provider,
        ["empty", "empty"],
        fail_rmdir_paths=frozenset({handle_root}),
    )
    seed_mounts(registry, mounts)
    seed_handle_directory(registry, ResourceState.OWNED, directory_created=True)

    with pytest.raises(MountCleanupError) as excinfo:
        await manager.release_all()

    assert transport.removed == [f"{handle_root}/{TAGS[0]}", handle_root]
    assert excinfo.value.failures[-1].locator == handle_root
    assert excinfo.value.failures[-1].resource_type == "directory"
    assert persisted_mounts(registry)[0].state is ResourceState.RELEASED
    assert persisted_handle_directory(registry)["state"] == ResourceState.OWNED.value


async def test_release_keeps_unclaimed_directory(
    tmp_path: Path,
) -> None:
    """PLANNED metadata must prevent deletion of a rejected caller-owned handle directory."""
    handle_root = "/tmp/diavlos-session-handle/mounts"
    mounts = [
        ResolvedMount(
            MountSpec("/source", "/container"),
            f"{handle_root}/{TAGS[0]}",
            tag=TAGS[0],
            state=ResourceState.PLANNED,
        )
    ]
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, transport, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)
    seed_handle_directory(registry, ResourceState.PLANNED, directory_created=False)

    await manager.release_all()

    assert transport.removed == []
    assert persisted_handle_directory(registry)["state"] == ResourceState.RELEASED.value


async def test_release_cleans_acquiring_handle(tmp_path: Path) -> None:
    """An interrupted claimed handle mkdir must be cleaned from persisted ownership state."""
    handle_root = "/tmp/diavlos-session-handle/mounts"
    mounts = [
        ResolvedMount(
            MountSpec("/source", "/container"),
            f"{handle_root}/{TAGS[0]}",
            tag=TAGS[0],
            state=ResourceState.PLANNED,
        )
    ]
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, transport, registry = make_manager(tmp_path, provider, ["empty"])
    seed_mounts(registry, mounts)
    seed_handle_directory(registry, ResourceState.ACQUIRING, directory_created=True)

    await manager.release_all()

    assert transport.removed == [handle_root]
    assert persisted_handle_directory(registry)["state"] == ResourceState.RELEASED.value


async def test_release_proves_handle_absent(
    tmp_path: Path,
) -> None:
    """An absent claimed handle must release without masking a possible rmdir error."""
    handle_root = "/tmp/diavlos-session-handle/mounts"
    mounts = [
        ResolvedMount(
            MountSpec("/source", "/container"),
            f"{handle_root}/{TAGS[0]}",
            tag=TAGS[0],
            state=ResourceState.PLANNED,
        )
    ]
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, transport, registry = make_manager(
        tmp_path,
        provider,
        ["absent"],
        fail_rmdir_paths=frozenset({handle_root}),
    )
    seed_mounts(registry, mounts)
    seed_handle_directory(registry, ResourceState.ACQUIRING, directory_created=True)

    await manager.release_all()

    assert transport.removed == []
    assert persisted_handle_directory(registry)["state"] == ResourceState.RELEASED.value


def test_specs_reject_untyped() -> None:
    """Only MountSpec values may describe a mount."""
    with pytest.raises(MountConfigurationError, match="only MountSpec values"):
        MountManager.validate_specs(["/source:/target"])


async def test_reconcile_recreates_directory(
    tmp_path: Path,
) -> None:
    """A reboot can take the mount and the directory Diavlos made for it."""
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, transport, registry = make_manager(tmp_path, provider, ["absent"])
    seed_mounts(registry, resolved("/session", directory_created=True))

    result = await manager.reconcile()

    assert transport.created == ["/session"]
    assert [mount.host_path for mount in provider.mounted] == ["/session"]
    assert result[0].state is ResourceState.OWNED


async def test_reconcile_probes_concurrently(tmp_path: Path) -> None:
    """Health probes are independent reads, so they must overlap rather than queue."""
    mounts = resolved("/first", "/second", "/third")
    provider = RecordingProvider(
        MountHealth.HEALTHY,
        health_barrier=asyncio.Barrier(len(mounts)),
    )
    manager, _, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)

    result = await manager.reconcile()

    assert result == mounts
    assert sorted(provider.health_paths) == ["/first", "/second", "/third"]


async def test_reconcile_reports_first_failure(
    tmp_path: Path,
) -> None:
    """Whichever concurrent probe fails first, the reported mount is the earliest declared."""
    mounts = resolved("/first", "/second", "/third")
    provider = RecordingProvider(
        MountHealth.HEALTHY,
        fail_health_paths=frozenset({"/second", "/third"}),
    )
    manager, _, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, mounts)

    with pytest.raises(MountRecoveryError, match="'/second'"):
        await manager.reconcile()


async def test_health_keeps_order(tmp_path: Path) -> None:
    """A concurrent probe sweep must not reorder its results."""
    mounts = resolved("/first", "/second", "/third")
    provider = RecordingProvider(MountHealth.HEALTHY)
    manager, _, _ = make_manager(tmp_path, provider)

    assert await manager.health_all(mounts) == [MountHealth.HEALTHY] * 3
    assert await manager.health_all([]) == []


async def test_add_appends_and_records(tmp_path: Path) -> None:
    """A mount added to a running session joins the record behind what it already owns."""
    provider = RecordingProvider()
    manager, transport, registry = make_manager(tmp_path, provider, ["absent"])
    existing = resolved("/first")
    seed_mounts(registry, existing)
    added = await manager.add([MountSpec("/source/new", "/second")], SSHFS_CONFIG)

    assert added == [
        ResolvedMount(
            MountSpec("/source/new", "/second"),
            "/second",
            state=ResourceState.OWNED,
            directory_created=True,
            tag=added[0].tag,
        )
    ]
    assert added[0].tag is not None
    assert persisted_mounts(registry) == [*existing, *added]
    assert [mount.host_path for mount in provider.mounted] == ["/second"]
    assert transport.created == ["/second"]
    assert provider.states_at_mount == [ResourceState.ACQUIRING]


async def test_add_rejects_nested_target(tmp_path: Path) -> None:
    provider = RecordingProvider()
    manager, transport, registry = make_manager(tmp_path, provider)
    existing = resolved("/mnt")
    seed_mounts(registry, existing)

    with pytest.raises(MountConfigurationError, match="nested"):
        await manager.add([MountSpec("/b", "/mnt/child")], SSHFS_CONFIG)

    assert transport.commands == []
    assert persisted_mounts(registry) == existing


@pytest.mark.parametrize("cancelled", [False, True])
async def test_add_failure_keeps_existing(tmp_path: Path, *, cancelled: bool) -> None:
    """The mounts the session already owned stay recorded, also if the rollback is cancelled."""
    provider = RecordingProvider(fail_mount_index=1)
    manager, _, registry = make_manager(tmp_path, provider, ["empty", "empty"])
    existing = resolved("/first")
    seed_mounts(registry, existing)
    new = [MountSpec("/a", "/second"), MountSpec("/b", "/third")]

    if cancelled:
        await cancelled_during(provider, "unmount", manager.add(new, SSHFS_CONFIG))
    else:
        with pytest.raises(MountSetupError, match="Could not add mounts"):
            await manager.add(new, SSHFS_CONFIG)

    assert provider.unmounted == ["/second"]
    assert persisted_mounts(registry) == existing


@pytest.mark.parametrize("cancelled", [False, True])
async def test_remove_unmounts_one(tmp_path: Path, *, cancelled: bool) -> None:
    """A removal cancelled halfway would leave a record that mounts the source again."""
    provider = RecordingProvider(MountHealth.HEALTHY)
    manager, _, registry = make_manager(tmp_path, provider)
    mounts = resolved("/first", "/second")
    seed_mounts(registry, mounts)

    if cancelled:
        await cancelled_during(provider, "unmount", manager.remove("/second/"))
    else:
        assert await manager.remove("/second/") == mounts[:1]

    assert provider.unmounted == ["/second"]
    assert persisted_mounts(registry) == mounts[:1]


async def test_remove_rejects_unknown_target(tmp_path: Path) -> None:
    manager, _, _ = make_manager(tmp_path, RecordingProvider())

    with pytest.raises(MountConfigurationError, match="No mount"):
        await manager.remove("/elsewhere")


async def test_remove_needs_a_record_that_can_be_saved(tmp_path: Path) -> None:
    """A mount that is gone but still recorded would be made again."""

    def refuse(_data: dict[str, Any]) -> None:
        msg = "changed"
        raise RegistryConflictError(msg)

    provider = RecordingProvider(MountHealth.HEALTHY)
    manager, _, registry = make_manager(tmp_path, provider)
    mounts = resolved("/first")
    seed_mounts(registry, mounts)
    manager.registry = SessionRegistry(registry.data, on_change=refuse)

    with pytest.raises(MountCleanupError):
        await manager.remove("/first")

    assert provider.unmounted == []
    assert persisted_mounts(registry) == mounts


async def test_remove_failure_keeps_record(tmp_path: Path) -> None:
    """Remove keeps recording a mount it could not release."""
    provider = RecordingProvider(MountHealth.HEALTHY, fail_unmount_paths=frozenset({"/first"}))
    manager, _, registry = make_manager(tmp_path, provider)
    mounts = resolved("/first")
    seed_mounts(registry, mounts)

    with pytest.raises(MountCleanupError, match="could not be released") as caught:
        await manager.remove("/first")

    assert caught.value.failures[0].locator == "/first"
    assert persisted_mounts(registry) == mounts


def test_items_is_empty_without_a_record() -> None:
    assert MountManager(LocalTransport(), SessionRegistry(), "handle").items == []


@pytest.mark.parametrize("raw_mounts", [{}, False, [None], [[]]])
def test_items_rejects_malformed(tmp_path: Path, raw_mounts: object) -> None:
    registry = make_registry(tmp_path)
    registry.data["sessions"]["handle"]["data"]["mounts"] = raw_mounts

    with pytest.raises(MountConfigurationError):
        _ = MountManager(LocalTransport(), registry, "handle").items


async def test_items_sees_other_manager(tmp_path: Path) -> None:
    """The record, not the object, holds the mounts."""
    manager, _, registry = make_manager(tmp_path, RecordingProvider(), ["absent"])
    other = MountManager(manager.transport, registry, "handle", provider=RecordingProvider())

    await manager.add([MountSpec("/source", "/target")], SSHFS_CONFIG)

    assert [mount.spec.target_path for mount in other.items] == ["/target"]


async def test_add_records_the_first_configuration(tmp_path: Path) -> None:
    manager, _, registry = make_manager(tmp_path, RecordingProvider(), ["absent"])

    await manager.add([MountSpec("/source", "/target")], SSHFS_CONFIG)

    assert registry.get_session("handle")["data"]["mount_config"] == SSHFS_CONFIG.to_dict()


async def test_add_requires_configuration(tmp_path: Path) -> None:
    manager, transport, registry = make_manager(tmp_path, RecordingProvider())

    with pytest.raises(MountConfigurationError, match="first mount requires"):
        await manager.add([MountSpec("/source", "/target")])

    assert transport.commands == []
    assert "mount_config" not in registry.get_session("handle")["data"]


async def test_add_rejects_other_configuration(
    tmp_path: Path,
) -> None:
    """Add rejects a configuration that differs from the one the mounts use."""
    manager, transport, registry = make_manager(tmp_path, RecordingProvider())
    registry.update_session_data("handle", {"mount_config": SSHFS_CONFIG.to_dict()})
    seed_mounts(registry, resolved("/first"))

    with pytest.raises(MountConfigurationError, match="different SSHFSConfig"):
        await manager.add([MountSpec("/source", "/target")], SSHFSConfig(source_host="elsewhere"))

    assert transport.commands == []


async def test_add_uses_resolver(tmp_path: Path) -> None:
    provider = RecordingProvider()
    manager, _, _ = make_manager(tmp_path, provider, ["absent"])

    await manager.add(
        [MountSpec("/source", "/target")],
        SSHFS_CONFIG,
        resolve=lambda specs: [ResolvedMount(spec, "/staged/late/x") for spec in specs],
    )

    assert [mount.host_path for mount in provider.mounted] == ["/staged/late/x"]


async def test_reconcile_without_mounts(tmp_path: Path) -> None:
    """A session that never mounted anything has no provider to build."""
    registry = make_registry(tmp_path)

    assert await MountManager(LocalTransport(), registry, "handle").reconcile() == []


async def test_mount_requires_configuration(tmp_path: Path) -> None:
    """A recorded mount without configuration is rejected when used."""
    registry = make_registry(tmp_path)
    seed_mounts(registry, resolved("/target"))

    with pytest.raises(MountConfigurationError, match="SSHFSConfig"):
        await MountManager(LocalTransport(), registry, "handle").reconcile()


async def test_prepare_creates_late_directory(tmp_path: Path) -> None:
    """A container taking late mounts needs its directory before it starts."""
    manager, transport, registry = make_manager(tmp_path, RecordingProvider(), ["absent"])

    assert await manager.prepare([], staged=True, late=True) == []

    assert transport.created == [
        "/tmp/diavlos-session-handle/mounts",
        "/tmp/diavlos-session-handle/mounts/late",
    ]
    assert manager.late_directory == "/tmp/diavlos-session-handle/mounts/late"
    assert registry.get_session("handle")["data"]["mount_late_directory"] == {
        "path": "/tmp/diavlos-session-handle/mounts/late",
        "state": "owned",
    }


async def test_failed_late_directory_is_released(tmp_path: Path) -> None:
    """Its result can be lost, so the record must name it before it is made."""
    late = "/tmp/diavlos-session-handle/mounts/late"
    manager, transport, registry = make_manager(
        tmp_path,
        RecordingProvider(),
        ["absent", "empty", "empty"],
        fail_mkdir_paths=frozenset({late}),
    )
    transitions: list[str] = []

    def watch(data: Mapping[str, Any]) -> None:
        recorded = data["sessions"]["handle"]["data"].get("mount_late_directory")
        if recorded is not None and recorded["state"] not in transitions:
            transitions.append(recorded["state"])

    registry._on_change = watch

    with pytest.raises(MountSetupError):
        await manager.prepare([], staged=True, late=True)

    assert transport.removed == [late, "/tmp/diavlos-session-handle/mounts"]
    assert transitions == ["acquiring", "released"]


async def test_prepare_rejects_late_directory(
    tmp_path: Path,
) -> None:
    """Prepare rejects a late directory outside the staging directory."""
    manager, transport, _ = make_manager(tmp_path, RecordingProvider())

    with pytest.raises(MountConfigurationError, match="staging directory"):
        await manager.prepare([], staged=False, late=True)

    assert transport.commands == []


async def test_release_removes_late_directory(
    tmp_path: Path,
) -> None:
    """`release_all` removes the late directory before the handle directory."""
    manager, transport, registry = make_manager(tmp_path, RecordingProvider(), ["empty", "empty"])
    seed_handle_directory(registry, ResourceState.OWNED, directory_created=True)
    registry.update_session_data(
        "handle",
        {
            "mount_late_directory": {
                "path": "/tmp/diavlos-session-handle/mounts/late",
                "state": "owned",
            }
        },
    )

    await manager.release_all()

    assert transport.removed == [
        "/tmp/diavlos-session-handle/mounts/late",
        "/tmp/diavlos-session-handle/mounts",
    ]
    assert registry.get_session("handle")["data"]["mount_late_directory"]["state"] == "released"


async def test_reconcile_malformed_configuration(tmp_path: Path) -> None:
    """A session taking late mounts records its configuration before its first mount."""
    registry = make_registry(tmp_path)
    registry.data["sessions"]["handle"]["data"]["mount_config"] = "not a mapping"

    with pytest.raises(MountConfigurationError, match="SSHFSConfig"):
        await MountManager(LocalTransport(), registry, "handle").reconcile()


async def test_reconcile_drops_released_mount(tmp_path: Path) -> None:
    """An interrupted removal left the mount recorded released; it must not come back."""
    provider = RecordingProvider(MountHealth.ABSENT)
    manager, _, registry = make_manager(tmp_path, provider)
    seed_mounts(registry, resolved("/removed", state=ResourceState.RELEASED))

    assert await manager.reconcile() == []

    assert provider.mounted == []
    assert persisted_mounts(registry) == []


class SSHFSDestination(Transport):
    """Answer the SSHFS provider's probes for live mounts, recording each unmount."""

    def __init__(self, mounts: Sequence[ResolvedMount]) -> None:
        self.tags = {mount.host_path: mount.tag for mount in mounts}
        self.unmounted: list[str] = []

    async def run(self, command: str) -> str:
        if "__DIAVLOS_MOUNT_PRESENT__" in command:
            path = shlex.split(command.split("--mountpoint ", 1)[1])[0].removesuffix(";")
            return f"__DIAVLOS_MOUNT_PRESENT__\n{self.tags[path]}\n"
        if "__DIAVLOS_STAT_HEALTHY__" in command:
            return "__DIAVLOS_STAT_HEALTHY__\n"
        if "-u -- " in command:
            path = shlex.split(command.split("-u -- ", 1)[1])[0]
            self.unmounted.append(path.removesuffix(";"))
            return ""
        msg = f"unexpected command: {command}"
        raise AssertionError(msg)

    async def interactive(self, command: str) -> None:
        raise NotImplementedError

    async def push(self, local_path: str, remote_path: str) -> None:
        raise NotImplementedError

    async def pull(self, remote_path: str, local_path: str) -> None:
        raise NotImplementedError


UNUSABLE_MOUNT_CONFIGS = pytest.mark.parametrize(
    "mount_config",
    [
        pytest.param({**SSHFS_CONFIG.to_dict(), "identity_file": "/k ey"}, id="identity-space"),
        pytest.param({**SSHFS_CONFIG.to_dict(), "source_host": "a/b"}, id="host-slash"),
        pytest.param({"source_host": "caller", "port": "22"}, id="malformed"),
        pytest.param(None, id="missing"),
    ],
)


def record_mount_config(registry: SessionRegistry, mount_config: object) -> None:
    """Store a configuration the registry accepts but `SSHFSConfig` may not, or none."""
    data = registry.data["sessions"]["handle"]["data"]
    if mount_config is None:
        data.pop("mount_config", None)
    else:
        data["mount_config"] = mount_config


@UNUSABLE_MOUNT_CONFIGS
async def test_release_without_configuration(tmp_path: Path, mount_config: object) -> None:
    """A record whose configuration is malformed or missing still releases."""
    registry = make_registry(tmp_path)
    mounts = resolved("/first", "/second")
    seed_mounts(registry, mounts)
    record_mount_config(registry, mount_config)
    transport = SSHFSDestination(mounts)

    await MountManager(transport, registry, "handle").release_all()

    assert transport.unmounted == ["/second", "/first"]
    assert {mount.state for mount in persisted_mounts(registry)} == {ResourceState.RELEASED}


@UNUSABLE_MOUNT_CONFIGS
async def test_remove_without_configuration(tmp_path: Path, mount_config: object) -> None:
    registry = make_registry(tmp_path)
    mounts = resolved("/first", "/second")
    seed_mounts(registry, mounts)
    record_mount_config(registry, mount_config)
    transport = SSHFSDestination(mounts)

    remaining = await MountManager(transport, registry, "handle").remove("/first")

    assert transport.unmounted == ["/first"]
    assert [mount.host_path for mount in remaining] == ["/second"]
    assert persisted_mounts(registry) == remaining


async def test_remove_then_add(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider release builds without a configuration must not be reused to mount."""

    class ConfiguredProvider(RecordingProvider):
        configs: ClassVar[list[SSHFSConfig | None]] = []

        def __init__(self, _transport: Transport, config: SSHFSConfig | None = None) -> None:
            super().__init__()
            self._config = config

        async def mount(self, mount: ResolvedMount) -> None:
            self.configs.append(self._config)
            await super().mount(mount)

    monkeypatch.setattr("diavlos.mount.manager.SSHFSProvider", ConfiguredProvider)
    registry = make_registry(tmp_path)
    seed_mounts(registry, resolved("/first"))
    record_mount_config(registry, SSHFS_CONFIG.to_dict())
    manager = MountManager(RecordingTransport(["absent"]), registry, "handle")
    await manager.remove("/first")

    await manager.add([MountSpec("/source", "/target")])

    assert ConfiguredProvider.configs == [SSHFS_CONFIG]


MOUNT_LOGGER = "diavlos.mount.manager"


async def test_mount_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="diavlos")
    manager, _, _ = make_manager(tmp_path, RecordingProvider(), ["empty", "empty"])

    await manager.prepare([MountSpec("/a", "/first")], staged=False)
    await manager.add([MountSpec("/b", "/second")], SSHFS_CONFIG)

    assert caplog.record_tuples == [
        (MOUNT_LOGGER, logging.INFO, "Session 'handle': mounted '/a' at '/first'"),
        (MOUNT_LOGGER, logging.INFO, "Session 'handle': mounted '/b' at '/second'"),
    ]


async def test_a_failed_setup_logs_no_mount(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The first mount is made and then rolled back, and the exception reports the failure."""
    caplog.set_level(logging.INFO, logger="diavlos")
    manager, _, _ = make_manager(
        tmp_path, RecordingProvider(fail_mount_index=1), ["empty", "empty"]
    )

    with pytest.raises(MountSetupError):
        await manager.add([MountSpec("/a", "/first"), MountSpec("/b", "/second")], SSHFS_CONFIG)

    assert caplog.record_tuples == []


async def test_reconcile_and_remove_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="diavlos")
    provider = RecordingProvider([MountHealth.HEALTHY, MountHealth.STALE, MountHealth.HEALTHY])
    manager, _, registry = make_manager(tmp_path, provider, ["empty"])
    seed_mounts(registry, resolved("/first", "/second"))
    # One probe at a time, so that each mount gets the health meant for it.
    manager._HEALTH_PROBE_WORKERS = 1  # type: ignore[misc]

    await manager.reconcile()
    await manager.remove("/second")

    assert caplog.record_tuples == [
        (
            MOUNT_LOGGER,
            logging.INFO,
            "Session 'handle': restored the mount at '/second', which was stale",
        ),
        (MOUNT_LOGGER, logging.INFO, "Session 'handle': no longer owns a mount at '/second'"),
    ]


class SlowProvider(RecordingProvider):
    """A provider whose mount lasts until a test lets it end."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def mount(self, mount: ResolvedMount) -> None:
        self.started.set()
        await self.release.wait()
        await super().mount(mount)
        # The manager is cancelled before it records the mount, so only a probe finds it.
        self._ambiguous_mounts.add(mount.host_path)


@pytest.mark.parametrize("stuck", [False, True])
async def test_cancelled_prepare(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, *, stuck: bool
) -> None:
    """A mount it stopped waiting for could still be made, after a release looked for it."""
    provider = SlowProvider()
    if stuck:
        provider._fail_unmount_paths = frozenset({"/public-target"})
    manager, _, registry = make_manager(tmp_path, provider, ["empty"])
    preparing = asyncio.create_task(
        manager.prepare([MountSpec("/source", "/public-target")], staged=False)
    )
    await provider.started.wait()

    preparing.cancel()
    await asyncio.sleep(0.01)
    assert not preparing.done()

    provider.release.set()
    with pytest.raises(asyncio.CancelledError):
        await preparing
    assert [mount.host_path for mount in provider.mounted] == ["/public-target"]
    # Then the mount is released, as after a failure, but only the log can report what is left.
    assert provider.unmounted == ["/public-target"]
    state = ResourceState.ACQUIRING if stuck else ResourceState.RELEASED
    assert persisted_mounts(registry)[0].state is state
    left = "Session 'handle': could not release the sshfs at '/public-target': MountCleanupError"
    assert caplog.messages == ([left] if stuck else [])


async def test_cancelled_add(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Another error would hide the cancellation from a timeout or a task group."""
    provider = SlowProvider()
    manager, _, registry = make_manager(tmp_path, provider, ["empty"])
    adding = asyncio.create_task(
        manager.add([MountSpec("/source", "/public-target")], SSHFS_CONFIG)
    )
    await provider.started.wait()

    adding.cancel()
    registry._on_change = MagicMock(side_effect=OSError("disk full"))
    provider.release.set()

    with pytest.raises(asyncio.CancelledError):
        await adding
    assert "could not finish rolling back its mounts: OSError" in caplog.text


async def test_cancelled_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A directory made after a release looked for it would belong to no record."""
    manager, _, _ = make_manager(tmp_path, RecordingProvider(), [])
    started, release = asyncio.Event(), asyncio.Event()
    created: list[str] = []

    async def absent(_path: str) -> DirectoryState:
        return DirectoryState.ABSENT

    async def create(path: str, _session_root: PurePosixPath) -> None:
        started.set()
        await release.wait()
        created.append(path)

    monkeypatch.setattr(manager._directories, "state", absent)
    monkeypatch.setattr(manager._directories, "create", create)
    mount = ResolvedMount(MountSpec("/source", "/target"), "/target", directory_created=True)
    recovering = asyncio.create_task(manager._require_recovery_target(mount))
    await started.wait()

    recovering.cancel()
    await asyncio.sleep(0.01)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await recovering
    assert created == ["/target"]


@pytest.mark.parametrize("late", [False, True])
async def test_abandoned_mount_stays_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    late: bool,
) -> None:
    """It may still be made, so finding none now would not prove that it is gone."""
    monkeypatch.setattr(settled, "__kwdefaults__", {"grace": 0.01})
    provider = SlowProvider()
    manager, _, registry = make_manager(tmp_path, provider, ["absent"])
    specs = [MountSpec("/source", "/public-target")]
    mounting = asyncio.create_task(
        manager._add_resolved([ResolvedMount(specs[0], "/public-target")])
        if late
        else manager.prepare(specs, staged=False)
    )
    await provider.started.wait()

    mounting.cancel()

    with pytest.raises(asyncio.CancelledError):
        await mounting
    assert provider.unmounted == []
    assert [mount.state for mount in persisted_mounts(registry)] == [ResourceState.ACQUIRING]
    assert "may still be made" in caplog.text


async def test_add_after_failed_first_mount(tmp_path: Path) -> None:
    """A mistake in the configuration must not stay with the session for life."""
    provider = RecordingProvider(fail_mount_index=0)
    manager, _, registry = make_manager(tmp_path, provider, ["empty", "empty"])
    spec = MountSpec("/source", "/target")
    with pytest.raises(MountSetupError):
        await manager.add([spec], SSHFSConfig("typo"))

    provider._fail_mount_index = None
    await manager.add([spec], SSHFS_CONFIG)

    assert provider.capability_checks == 2

    assert [mount.state for mount in persisted_mounts(registry)] == [ResourceState.OWNED]
    record = registry.get_session("handle")
    assert record is not None
    assert record["data"]["mount_config"] == SSHFS_CONFIG.to_dict()


def test_provider_follows_configuration(tmp_path: Path) -> None:
    """Another manager of the session can have recorded a new configuration."""
    registry = make_registry(tmp_path)
    manager = MountManager(MagicMock(spec=Transport), registry, "handle")
    providers = []
    for config in (SSHFSConfig("typo"), SSHFS_CONFIG, SSHFS_CONFIG):
        registry.update_session_data("handle", {"mount_config": config.to_dict()})
        providers.append(manager._mount_provider())

    assert [provider._config for provider in providers] == [
        SSHFSConfig("typo"),
        SSHFS_CONFIG,
        SSHFS_CONFIG,
    ]
    assert providers[1] is providers[2]


async def test_rollback_that_cannot_be_recorded(tmp_path: Path) -> None:
    """The error of the registry must not hide why the setup failed, or what is left."""
    provider = RecordingProvider(fail_mount_index=1, fail_unmount_paths=frozenset({"/first"}))
    manager, _, registry = make_manager(tmp_path, provider, ["empty", "empty"])
    mount = provider.mount

    async def mount_until_the_disk_is_full(resolved_mount: ResolvedMount) -> None:
        if provider.mounted:
            registry._on_change = MagicMock(side_effect=OSError("disk full"))
        await mount(resolved_mount)

    provider.mount = mount_until_the_disk_is_full  # type: ignore[method-assign]

    with pytest.raises(MountSetupError, match="mount failed for /second") as caught:
        await manager.add([MountSpec("/a", "/first"), MountSpec("/b", "/second")], SSHFS_CONFIG)

    assert caught.value.cleanup_error is not None
    failures = caught.value.cleanup_error.failures
    assert ("mount", "/first") in [(failure.phase, failure.locator) for failure in failures]
    assert isinstance(failures[-1].error, OSError)
    assert failures[-1].phase == "registry"


@pytest.mark.parametrize("operation", ["prepare", "add", "reconcile", "release_all", "remove"])
async def test_waits_for_resource_lock(tmp_path: Path, operation: str) -> None:
    """Another manager of the session must not change the record at the same time."""
    provider = RecordingProvider(MountHealth.HEALTHY)
    manager, transport, registry = make_manager(tmp_path, provider, ["empty"])
    registry.update_session_data("handle", {"mount_config": SSHFS_CONFIG.to_dict()})
    mounts = [] if operation == "prepare" else resolved("/first")
    seed_mounts(registry, mounts)
    spec = MountSpec("/source", "/second")
    calls = {
        "prepare": lambda: manager.prepare([spec], staged=False),
        "add": lambda: manager.add([spec]),
        "remove": lambda: manager.remove("/first"),
    }
    # A new target must be free of mounts.
    provider._health = [MountHealth.ABSENT] if operation in {"prepare", "add"} else None

    async with registry.resource_lock("handle"):
        running = asyncio.create_task(calls.get(operation, getattr(manager, operation))())
        await asyncio.sleep(0.01)
        assert (provider.events, provider.capability_checks, transport.commands) == ([], 0, [])
        assert persisted_mounts(registry) == mounts
    await running

    assert provider.events != []


@pytest.mark.parametrize("operation", ["reconcile", "release_all"])
async def test_acts_on_recorded_tag(tmp_path: Path, operation: str) -> None:
    """Without the tag, a mount that replaced the recorded one would be unmounted."""
    provider = RecordingProvider(MountHealth.STALE)
    manager, _, registry = make_manager(tmp_path, provider, ["empty"])
    mounts = resolved("/target", state=ResourceState.RESTORING)
    seed_mounts(registry, mounts)

    await getattr(manager, operation)()

    assert provider.unmounted == ["/target"]
    assert provider.tags_used == [mounts[0].tag] * 3


@pytest.mark.parametrize("operation", ["add", "remove"])
async def test_release_time_is_limited(tmp_path: Path, operation: str) -> None:
    """On a host that stopped answering, a release must fail and keep its record."""
    provider = RecordingProvider(fail_mount_index=1)
    manager, _, registry = make_manager(tmp_path, provider, ["empty", "empty"])
    if operation == "add":
        with pytest.raises(MountSetupError):
            await manager.add([MountSpec("/a", "/first"), MountSpec("/b", "/second")], SSHFS_CONFIG)
    else:
        provider._default_health = MountHealth.HEALTHY
        seed_mounts(registry, resolved("/first"))
        await manager.remove("/first")

    assert provider.limits_at_unmount == [60]
