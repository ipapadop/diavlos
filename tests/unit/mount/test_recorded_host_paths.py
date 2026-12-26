# SPDX-License-Identifier: MIT
"""Tests that a recorded mount acts only on the host path Diavlos resolved for it.

Release and reconcile unmount, create, and remove the recorded `host_path`, so a tampered
or stale record must not point them at a directory the session never owned.
"""

import pytest

from diavlos.exceptions import MountConfigurationError, MountRecoveryError
from diavlos.mount import MountHealth, MountManager, MountSpec, ResolvedMount, SSHFSConfig
from diavlos.mount.provider import MountProvider
from diavlos.registry import SessionRegistry
from diavlos.session_type import SessionType
from diavlos.transport import Transport

STAGING = "/tmp/diavlos-session-handle/mounts"
TAG = "diavlos-" + "a" * 32
OTHER_TAG = "diavlos-" + "b" * 32


class RecordingTransport(Transport):
    """Destination transport that records every command and reports empty directories."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    async def run(self, command: str) -> str:
        self.commands.append(command)
        if "__DIAVLOS_DIRECTORY_" in command:
            return "__DIAVLOS_DIRECTORY_EMPTY__\n"
        return ""

    async def interactive(self, command: str) -> None:
        raise NotImplementedError

    async def push(self, local_path: str, remote_path: str) -> None:
        raise NotImplementedError

    async def pull(self, remote_path: str, local_path: str) -> None:
        raise NotImplementedError


class RecordingProvider(MountProvider):
    """Provider that records every path it is asked to touch."""

    def __init__(self, health: MountHealth = MountHealth.HEALTHY) -> None:
        self.touched: list[tuple[str, str]] = []
        self._health = health

    async def check_capabilities(self) -> None:
        return None

    async def health(self, mount_path: str, tag: str | None = None) -> MountHealth:
        self.touched.append(("health", mount_path))
        return self._health

    async def mount(self, mount: ResolvedMount) -> None:
        self.touched.append(("mount", mount.host_path))

    async def stop_unfinished(self, tag: str) -> None:
        pass

    async def unmount(self, mount_path: str, tag: str) -> None:
        self.touched.append(("unmount", mount_path))


def _registry(mounts: list[dict[str, object]]) -> SessionRegistry:
    registry = SessionRegistry()
    registry.set_session(
        "handle",
        {
            "handle_id": "handle",
            "host": None,
            "session_name": "diavlos-test",
            "workspace": "/workspace",
            "mounts": mounts,
            "mount_config": SSHFSConfig(source_host="caller").to_dict(),
            "session_root": {"path": "/tmp/diavlos-session-handle", "state": "planned"},
        },
        SessionType.TMUX,
    )
    return registry


def _record(target_path: str, host_path: str) -> dict[str, object]:
    return {
        "spec": {"source_path": "/source", "target_path": target_path, "access": "ro"},
        "host_path": host_path,
        "provider_type": "sshfs",
        "state": "owned",
        "directory_created": True,
        "tag": TAG,
    }


@pytest.mark.parametrize(
    ("target_path", "host_path"),
    [
        ("/session", "/home/user"),
        ("/session", "/tmp/diavlos-session-other/mounts/0"),
        ("/session", f"{STAGING}/0"),
        ("/session", f"{STAGING}/{TAG}/../../other/0"),
        ("/session", f"{STAGING}/{OTHER_TAG}"),
        ("/session", f"{STAGING}/x"),
        ("/session", f"{STAGING}/late"),
        ("/session", f"{STAGING}/late/other"),
        ("/session", f"{STAGING}/late/session/deeper"),
        ("/session", "/session/../home/user"),
        ("/session", "/session/"),
    ],
)
async def test_a_host_path_diavlos_did_not_resolve_is_refused_before_any_command(
    target_path: str, host_path: str
) -> None:
    registry = _registry([_record(target_path, host_path)])
    transport = RecordingTransport()
    provider = RecordingProvider()
    manager = MountManager(transport, registry, "handle", provider=provider)

    for action in (
        manager.release_all,
        manager.reconcile,
        lambda: manager.remove(target_path),
    ):
        with pytest.raises(MountConfigurationError, match="host_path"):
            await action()

    assert transport.commands == []
    assert provider.touched == []


@pytest.mark.parametrize(
    ("target_path", "host_path"),
    [
        ("/session", "/session"),
        ("/session/", "/session/"),
        ("/srv/../session", "/srv/../session"),
        ("/session", f"{STAGING}/{TAG}"),
        ("/late-root/cache", f"{STAGING}/late/cache"),
    ],
)
async def test_host_paths_diavlos_resolves_still_load_and_release(
    target_path: str, host_path: str
) -> None:
    registry = _registry([_record(target_path, host_path)])
    transport = RecordingTransport()
    provider = RecordingProvider()
    manager = MountManager(transport, registry, "handle", provider=provider)

    assert [mount.host_path for mount in manager.items] == [host_path]
    await manager.release_all()
    assert ("unmount", host_path) in provider.touched


def test_mounts_resolved_by_this_code_round_trip() -> None:
    registry = _registry([])
    manager = MountManager(RecordingTransport(), registry, "handle")
    specs = [MountSpec("/a", "/x"), MountSpec("/b", "/y")]

    for staged in (True, False):
        resolved = manager._resolve(specs, staged=staged)
        registry.update_session_data("handle", {"mounts": [m.to_dict() for m in resolved]})
        assert manager.items == resolved


def test_a_late_mount_resolved_under_the_late_directory_round_trips() -> None:
    registry = _registry([])
    manager = MountManager(RecordingTransport(), registry, "handle")
    late = ResolvedMount(MountSpec("/a", "/late-root/cache"), f"{manager.late_directory}/cache")
    registry.update_session_data("handle", {"mounts": [late.to_dict()]})

    assert manager.items == [late]


def _docker_registry(mounts: list[dict[str, object]]) -> SessionRegistry:
    registry = SessionRegistry()
    registry.set_session(
        "handle",
        {
            "handle_id": "handle",
            "host": None,
            "container_id": "c",
            "image": "alpine:3.20",
            "stop_timeout": 1,
            "mounts": mounts,
            "mount_config": SSHFSConfig(source_host="caller").to_dict(),
            "session_root": {"path": "/tmp/diavlos-session-handle", "state": "planned"},
        },
        SessionType.DOCKER,
    )
    return registry


async def test_a_docker_record_cannot_name_its_target_as_the_host_path() -> None:
    """A Docker session stages every mount, so a host path equal to the target is forged."""
    registry = _docker_registry([_record("/home/user/data", "/home/user/data")])
    transport = RecordingTransport()
    provider = RecordingProvider()

    with pytest.raises(MountConfigurationError, match="host_path"):
        await MountManager(transport, registry, "handle", provider=provider).release_all()

    assert transport.commands == []
    assert provider.touched == []


def test_a_late_mount_whose_target_is_named_late_still_loads() -> None:
    registry = _docker_registry([_record("/mnt/late", f"{STAGING}/late/late")])

    [mount] = MountManager(RecordingTransport(), registry, "handle").items

    assert mount.host_path == f"{STAGING}/late/late"


class AbsentTransport(RecordingTransport):
    """Destination transport that reports every inspected directory absent."""

    async def run(self, command: str) -> str:
        self.commands.append(command)
        if "__DIAVLOS_DIRECTORY_" in command:
            return "__DIAVLOS_DIRECTORY_ABSENT__\n"
        return ""


async def test_a_staged_mount_is_made_at_the_point_its_tag_names() -> None:
    registry = _docker_registry([])
    provider = RecordingProvider(MountHealth.ABSENT)
    manager = MountManager(AbsentTransport(), registry, "handle", provider=provider)

    first, second = await manager.prepare(
        [MountSpec("/a", "/x"), MountSpec("/b", "/y")], staged=True
    )

    for mount in (first, second):
        assert mount.host_path == f"{STAGING}/{mount.tag}"
        assert ("mount", mount.host_path) in provider.touched
    assert first.tag != second.tag
    assert manager.items == [first, second]


@pytest.mark.parametrize(
    "host_path",
    [
        f"{STAGING}/0",
        f"{STAGING}/{OTHER_TAG}",
        f"{STAGING}/{TAG}/deeper",
    ],
)
async def test_a_staged_mount_is_refused_at_any_other_point(host_path: str) -> None:
    registry = _docker_registry([_record("/work", host_path)])
    transport = RecordingTransport()
    provider = RecordingProvider()
    manager = MountManager(transport, registry, "handle", provider=provider)

    for action in (manager.release_all, manager.reconcile):
        with pytest.raises(MountConfigurationError, match="host_path"):
            await action()

    assert transport.commands == []
    assert provider.touched == []


def test_a_late_mount_keeps_its_target_name() -> None:
    """The container sees a late mount by its name, so the point cannot follow the tag."""
    host_path = f"{STAGING}/late/cache"
    registry = _docker_registry([_record("/mnt/late/cache", host_path)])

    [mount] = MountManager(RecordingTransport(), registry, "handle").items

    assert mount.host_path == host_path


@pytest.mark.parametrize("health", [MountHealth.ABSENT, MountHealth.STALE])
async def test_a_tag_named_mount_is_never_made_again_at_its_point(health: MountHealth) -> None:
    """A new mount needs a new tag, so it would need a point the container does not bind."""
    registry = _docker_registry([_record("/work", f"{STAGING}/{TAG}")])
    provider = RecordingProvider(health)
    manager = MountManager(RecordingTransport(), registry, "handle", provider=provider)

    with pytest.raises(MountRecoveryError, match="named by its tag"):
        await manager.reconcile()

    assert [action for action, _ in provider.touched] == ["health"]
    assert manager.items[0].tag == TAG


async def test_a_foreign_mount_at_a_tag_named_point_is_reported_as_foreign() -> None:
    registry = _docker_registry([_record("/work", f"{STAGING}/{TAG}")])
    provider = RecordingProvider(MountHealth.FOREIGN)
    manager = MountManager(RecordingTransport(), registry, "handle", provider=provider)

    with pytest.raises(MountRecoveryError, match="not the one Diavlos made"):
        await manager.reconcile()


async def test_a_mount_resolved_with_a_tag_elsewhere_is_mounted_under_a_new_one() -> None:
    """Only a point named by its tag keeps the tag; any other mount gets a fresh one."""
    registry = _docker_registry([])
    registry.update_session_data("handle", {"mounts": []})
    provider = RecordingProvider(MountHealth.ABSENT)
    manager = MountManager(AbsentTransport(), registry, "handle", provider=provider)
    late = f"{STAGING}/late/cache"

    [mount] = await manager.add(
        [MountSpec("/a", "/mnt/late/cache")],
        resolve=lambda specs: [ResolvedMount(specs[0], late, tag=TAG)],
    )

    assert mount.host_path == late
    assert mount.tag != TAG
