# SPDX-License-Identifier: Apache-2.0
"""Real SSHFS mount coverage for tmux, dtach, and Docker sessions."""

import contextlib
import shlex
import sys
import uuid
from pathlib import Path

import docker
import pytest

from diavlos import Diavlos
from diavlos.exceptions import (
    MountRecoveryError,
    MountSetupError,
    SessionCleanupError,
    SessionExecutionError,
    SessionSetupError,
    SessionStateError,
)
from diavlos.mount import MountAccess, MountManager, MountSpec, ResolvedMount
from diavlos.mount.sshfs import SSHFSProvider
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.session import SessionFactory
from diavlos.session_root import session_root_path
from diavlos.session_type import SessionType

from .. import support
from ..conftest import SSHFSEnvironment

pytestmark = [pytest.mark.integration, pytest.mark.local, pytest.mark.sshfs]


@pytest.fixture
def mounted_source(sshfs_environment: SSHFSEnvironment) -> tuple[str, str]:
    """Create a readable file in the caller source directory and yield its names."""
    name = f"diavlos-sshfs-{uuid.uuid4().hex}.txt"
    path = Path(sshfs_environment.source_path) / name
    path.write_text("mounted")
    try:
        yield name, path.read_text()
    finally:
        with contextlib.suppress(OSError):
            path.unlink()


@pytest.fixture
def diavlos(sshfs_environment: SSHFSEnvironment, isolated_registry: SessionRegistry) -> Diavlos:
    """Build a Diavlos bound to the probed destination and an isolated registry."""
    return Diavlos(sshfs_environment.transport, SessionFactory(), isolated_registry)


def _target(token: str) -> str:
    return f"/tmp/diavlos-sshfs-target-{token}"


def _cleanup(
    request: pytest.FixtureRequest,
    diavlos: Diavlos,
    sshfs_environment: SSHFSEnvironment,
    target: str,
) -> None:
    """Release anything a failing test left behind."""

    async def finalize() -> None:
        for handle_id in diavlos.list_sessions(include_incomplete=True):
            with contextlib.suppress(Exception):
                session = await diavlos.get_session(handle_id)
                if session is not None:
                    await session.terminate()
            with contextlib.suppress(Exception):
                await diavlos.cleanup_session(handle_id)
        with contextlib.suppress(Exception):
            await support.unmount(diavlos.transport, sshfs_environment.config, target)
        with contextlib.suppress(Exception):
            await diavlos.transport.run(f"rmdir -- {shlex.quote(target)}")

    support.add_finalizer(request, finalize)


async def test_tmux_session_reads_caller_source(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    mounted_source: tuple[str, str],
) -> None:
    """A tmux session mounts the caller directory and releases it on termination."""
    token = uuid.uuid4().hex
    target = _target(token)
    _cleanup(request, diavlos, sshfs_environment, target)
    name, contents = mounted_source

    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name=f"diavlos-{token}",
        workspace="/tmp",
        mounts=[MountSpec(sshfs_environment.source_path, target)],
        mount_config=sshfs_environment.config,
    )

    mounted_file = shlex.quote(f"{target}/{name}")
    assert await support.mount_is_present(sshfs_environment.transport, target)
    assert await sshfs_environment.transport.run(f"cat -- {mounted_file}") == contents

    await session.terminate()

    assert not await support.mount_is_present(sshfs_environment.transport, target)
    assert diavlos.list_sessions(include_incomplete=True) == []
    assert (
        await sshfs_environment.transport.run(f"test -e {shlex.quote(target)}; printf %s $?") == "1"
    )


async def test_add_remove_in_tmux(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    mounted_source: tuple[str, str],
) -> None:
    """A session created without mounts can mount a caller directory later, and drop it."""
    token = uuid.uuid4().hex
    target = _target(token)
    _cleanup(request, diavlos, sshfs_environment, target)
    name, contents = mounted_source

    session = await diavlos.create_session(
        SessionType.TMUX, session_name=f"diavlos-{token}", workspace="/tmp"
    )
    await session.add_mounts(
        [MountSpec(sshfs_environment.source_path, target)], sshfs_environment.config
    )

    mounted_file = shlex.quote(f"{target}/{name}")
    assert await sshfs_environment.transport.run(f"cat -- {mounted_file}") == contents

    await session.remove_mount(target)

    assert not await support.mount_is_present(sshfs_environment.transport, target)
    assert (
        await sshfs_environment.transport.run(f"test -e {shlex.quote(target)}; printf %s $?") == "1"
    )
    assert session.mounts == []
    await session.terminate()
    assert diavlos.list_sessions(include_incomplete=True) == []


async def _is_private_root(sshfs_environment: SSHFSEnvironment, root: str) -> bool:
    quoted = shlex.quote(root)
    found = await sshfs_environment.transport.run(
        f'find {quoted} -prune -type d -user "$(id -u)" -perm 700 2>/dev/null; true'
    )
    return found.strip() == root


def _remove_root_afterwards(
    request: pytest.FixtureRequest, sshfs_environment: SSHFSEnvironment, root: str
) -> None:
    """Remove a session root a failing test left, never descending into it."""

    async def finalize() -> None:
        with contextlib.suppress(Exception):
            await sshfs_environment.transport.run(f"rmdir -- {shlex.quote(root)}")

    support.add_finalizer(request, finalize)


async def test_mount_released_before_root(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    mounted_source: tuple[str, str],
) -> None:
    """The root is made at creation, holds a mount and the spool, and goes at termination."""
    token = uuid.uuid4().hex
    session = await diavlos.create_session(
        SessionType.TMUX, session_name=f"diavlos-{token}", workspace="/tmp"
    )
    root = str(session_root_path(session.handle_id))
    target = f"{root}/mnt"
    _remove_root_afterwards(request, sshfs_environment, root)
    _cleanup(request, diavlos, sshfs_environment, target)
    name, contents = mounted_source
    assert await _is_private_root(sshfs_environment, root)

    await session.add_mounts(
        [MountSpec(sshfs_environment.source_path, target)], sshfs_environment.config
    )
    assert (await session.exec_cmd(f"cat -- {shlex.quote(f'{target}/{name}')}")).stdout == contents
    await session.terminate()

    assert not await support.mount_is_present(sshfs_environment.transport, target)
    assert (
        await sshfs_environment.transport.run(f"test -e {shlex.quote(root)}; printf %s $?") == "1"
    )
    assert (Path(sshfs_environment.source_path) / name).read_text() == contents
    assert diavlos.list_sessions(include_incomplete=True) == []


async def test_leftover_mount_keeps_root(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    mounted_source: tuple[str, str],
) -> None:
    """A mount the session cannot release blocks the root's removal; nothing recurses into it."""
    token = uuid.uuid4().hex
    session = await diavlos.create_session(
        SessionType.TMUX, session_name=f"diavlos-{token}", workspace="/tmp"
    )
    root = str(session_root_path(session.handle_id))
    target = f"{root}/mnt"
    _remove_root_afterwards(request, sshfs_environment, root)
    _cleanup(request, diavlos, sshfs_environment, target)
    name, contents = mounted_source
    await session.add_mounts(
        [MountSpec(sshfs_environment.source_path, target)], sshfs_environment.config
    )
    # The session's mount vanishes and another takes its place, which it must leave alone.
    await support.unmount(sshfs_environment.transport, sshfs_environment.config, target)
    foreign = ResolvedMount(
        MountSpec(sshfs_environment.source_path, target),
        target,
        tag=f"diavlos-{uuid.uuid4().hex}",
    )
    await SSHFSProvider(sshfs_environment.transport, sshfs_environment.config).mount(foreign)

    with pytest.raises(SessionCleanupError):
        await session.terminate()

    assert await support.mount_is_present(sshfs_environment.transport, target)
    assert (
        await sshfs_environment.transport.run(f"cat -- {shlex.quote(f'{target}/{name}')}")
        == contents
    )
    assert (Path(sshfs_environment.source_path) / name).read_text() == contents
    assert await _is_private_root(sshfs_environment, root)

    await support.unmount(sshfs_environment.transport, sshfs_environment.config, target)
    await sshfs_environment.transport.run(f"rmdir -- {shlex.quote(target)}")
    await diavlos.cleanup_session(session.handle_id)

    assert (
        await sshfs_environment.transport.run(f"test -e {shlex.quote(root)}; printf %s $?") == "1"
    )
    assert diavlos.list_sessions(include_incomplete=True) == []


async def test_failed_mount_leaves_nothing(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
) -> None:
    """On macOS, an sshfs that can't mount doesn't exit, and neither does the server it started."""
    monkeypatch.setattr(SSHFSProvider, "macos_mount_timeout_seconds", 5)
    token = uuid.uuid4().hex
    target = _target(token)
    _cleanup(request, diavlos, sshfs_environment, target)

    with pytest.raises(SessionSetupError):
        await diavlos.create_session(
            SessionType.TMUX,
            session_name=f"diavlos-{token}",
            workspace="/tmp",
            mounts=[MountSpec(f"{sshfs_environment.source_path}/{token}", target)],
            mount_config=sshfs_environment.config,
        )

    assert not Path(target).exists()
    assert target not in await sshfs_environment.transport.run("ps -axww -o command=")
    assert diavlos.list_sessions(include_incomplete=True) == []


async def test_existing_target_is_kept(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    mounted_source: tuple[str, str],
) -> None:
    """The volume of a Mac ignores case, and its mount table has the name of the directory."""
    token = uuid.uuid4().hex
    directory = Path(_target(token))
    target = str(directory)
    if sys.platform == "darwin":
        target = str(directory.with_name(directory.name.upper()))
    directory.mkdir()
    _cleanup(request, diavlos, sshfs_environment, target)
    name, contents = mounted_source

    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name=f"diavlos-{token}",
        workspace="/tmp",
        mounts=[MountSpec(sshfs_environment.source_path, target)],
        mount_config=sshfs_environment.config,
    )

    assert (directory / name).read_text() == contents
    await session.reconcile_mounts()
    await session.terminate()
    assert list(directory.iterdir()) == []


async def test_targets_that_differ_in_case(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
) -> None:
    """On a Mac they are one directory, where two mounts couldn't be told apart."""
    token = uuid.uuid4().hex
    directory = Path(_target(token))
    targets = [str(directory), str(directory.with_name(directory.name.upper()))]
    directory.mkdir()
    for target in targets:
        _cleanup(request, diavlos, sshfs_environment, target)

    refused = sys.platform == "darwin"
    with pytest.raises(SessionSetupError) if refused else contextlib.nullcontext():
        session = await diavlos.create_session(
            SessionType.TMUX,
            session_name=f"diavlos-{token}",
            workspace="/tmp",
            mounts=[MountSpec(sshfs_environment.source_path, target) for target in targets],
            mount_config=sshfs_environment.config,
        )
        await session.terminate()

    for target in targets:
        assert not await support.mount_is_present(sshfs_environment.transport, target)
    assert list(directory.iterdir()) == []
    assert diavlos.list_sessions(include_incomplete=True) == []


async def test_staged_mount_point(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    mounted_source: tuple[str, str],
) -> None:
    """Each staged mount gets a point of its own in the session root, named by its tag.

    Only Docker sessions stage their mounts, and a Docker case needs `allow_root`, so this
    stages through the mount manager of a tmux session instead.
    """
    token = uuid.uuid4().hex
    session = await diavlos.create_session(
        SessionType.TMUX, session_name=f"diavlos-{token}", workspace="/tmp"
    )
    root = str(session_root_path(session.handle_id))
    _remove_root_afterwards(request, sshfs_environment, root)
    name, contents = mounted_source
    diavlos.registry.update_session_data(
        session.handle_id, {"mount_config": sshfs_environment.config.to_dict()}
    )
    manager = MountManager(sshfs_environment.transport, diavlos.registry, session.handle_id)
    specs = [MountSpec(sshfs_environment.source_path, f"/{token}/{i}") for i in range(2)]

    if sys.platform == "darwin":
        # A container runs in a virtual machine there, which doesn't see the mounts.
        with pytest.raises(MountSetupError, match="macOS session host"):
            await manager.prepare(specs, staged=True)
        return
    mounts = await manager.prepare(specs, staged=True)
    for mount in mounts:
        _cleanup(request, diavlos, sshfs_environment, mount.host_path)

    assert len({mount.host_path for mount in mounts}) == 2
    for mount in mounts:
        assert mount.host_path == f"{root}/mounts/{mount.tag}"
        source = await sshfs_environment.transport.run(
            SSHFSProvider(sshfs_environment.transport)._source_query(mount.host_path)
        )
        assert source.strip() == mount.tag
        path = shlex.quote(f"{mount.host_path}/{name}")
        assert await sshfs_environment.transport.run(f"cat -- {path}") == contents

    await session.terminate()

    for mount in mounts:
        assert not await support.mount_is_present(sshfs_environment.transport, mount.host_path)
    assert (
        await sshfs_environment.transport.run(f"test -e {shlex.quote(root)}; printf %s $?") == "1"
    )
    assert diavlos.list_sessions(include_incomplete=True) == []


async def test_read_only_mount_rejects_writes(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    mounted_source: tuple[str, str],
) -> None:
    """The default read-only mount refuses destination writes to caller storage."""
    token = uuid.uuid4().hex
    target = _target(token)
    _cleanup(request, diavlos, sshfs_environment, target)

    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name=f"diavlos-{token}",
        workspace="/tmp",
        mounts=[MountSpec(sshfs_environment.source_path, target)],
        mount_config=sshfs_environment.config,
    )

    status = (
        await sshfs_environment.transport.run(
            f"printf x > {shlex.quote(target)}/denied.txt 2>/dev/null; printf %s $?"
        )
    ).strip()

    await session.terminate()
    assert status != "0"


async def test_read_write_mount(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
) -> None:
    """A read-write mount writes through to the caller's filesystem."""
    token = uuid.uuid4().hex
    target = _target(token)
    _cleanup(request, diavlos, sshfs_environment, target)
    written = Path(sshfs_environment.source_path) / f"diavlos-rw-{token}.txt"

    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name=f"diavlos-{token}",
        workspace="/tmp",
        mounts=[MountSpec(sshfs_environment.source_path, target, access=MountAccess.READ_WRITE)],
        mount_config=sshfs_environment.config,
    )
    try:
        await sshfs_environment.transport.run(
            f"printf through > {shlex.quote(target)}/{written.name}"
        )
        assert written.read_text() == "through"
    finally:
        with contextlib.suppress(OSError):
            written.unlink()
        await session.terminate()


async def test_dtach_session_mounts_and_releases(
    request: pytest.FixtureRequest,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    local_dtach_transport: object,
    mounted_source: tuple[str, str],
) -> None:
    """A dtach session owns its mount for the runtime's lifetime."""
    token = uuid.uuid4().hex
    target = _target(token)
    _cleanup(request, diavlos, sshfs_environment, target)
    name, contents = mounted_source

    session = await diavlos.create_session(
        SessionType.DTACH,
        workspace="/tmp",
        mounts=[MountSpec(sshfs_environment.source_path, target)],
        mount_config=sshfs_environment.config,
    )

    assert await support.mount_is_present(sshfs_environment.transport, target)
    assert (
        await sshfs_environment.transport.run(f"cat -- {shlex.quote(f'{target}/{name}')}")
        == contents
    )

    await session.terminate()
    assert not await support.mount_is_present(sshfs_environment.transport, target)


@pytest.mark.docker
async def test_docker_bind(
    request: pytest.FixtureRequest,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    docker_client: docker.DockerClient,
    docker_image: str,
    mounted_source: tuple[str, str],
) -> None:
    """A Docker session binds its staged mount into the container."""
    token = uuid.uuid4().hex
    target = f"/workspace/{token}"
    _cleanup(request, diavlos, sshfs_environment, target)
    name, contents = mounted_source

    mount_config = await support.probe_sshfs_root_visible(
        sshfs_environment.transport,
        sshfs_environment.config,
        sshfs_environment.source_path,
        "docker sshfs integration",
    )

    session = await diavlos.create_session(
        SessionType.DOCKER,
        image=docker_image,
        mounts=[MountSpec(sshfs_environment.source_path, target)],
        mount_config=mount_config,
    )
    mount = session.mounts[0]
    staged = mount.host_path
    root = str(session_root_path(session.handle_id))
    assert staged == f"{root}/mounts/{mount.tag}"

    try:
        assert await support.mount_is_present(sshfs_environment.transport, staged)
        assert await session.run_cmd(["cat", f"{target}/{name}"]) == contents
        with pytest.raises(SessionExecutionError):
            await session.run_cmd(["sh", "-c", f"printf x > {target}/denied.txt"])
    finally:
        await session.terminate()

    assert not await support.mount_is_present(sshfs_environment.transport, staged)
    assert (
        await sshfs_environment.transport.run(f"test -e {shlex.quote(root)}; printf %s $?") == "1"
    )
    assert diavlos.list_sessions(include_incomplete=True) == []


async def test_rebuild_restores_mount(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    mounted_source: tuple[str, str],
) -> None:
    """Rebuilding a session remounts a target that disappeared underneath it."""
    token = uuid.uuid4().hex
    target = _target(token)
    _cleanup(request, diavlos, sshfs_environment, target)
    name, contents = mounted_source

    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name=f"diavlos-{token}",
        workspace="/tmp",
        mounts=[MountSpec(sshfs_environment.source_path, target)],
        mount_config=sshfs_environment.config,
    )
    handle_id = session.handle_id
    await support.unmount(sshfs_environment.transport, sshfs_environment.config, target)
    assert not await support.mount_is_present(sshfs_environment.transport, target)

    rebuilt = await diavlos.get_session(handle_id)

    assert rebuilt is not None
    assert await support.mount_is_present(sshfs_environment.transport, target)
    assert (
        await sshfs_environment.transport.run(f"cat -- {shlex.quote(f'{target}/{name}')}")
        == contents
    )
    await rebuilt.terminate()


async def test_old_record_spares_new_mount(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
) -> None:
    """Once a session's mount vanished, a newer mount at its target is not the session's."""
    token = uuid.uuid4().hex
    target = _target(token)
    _cleanup(request, diavlos, sshfs_environment, target)
    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name=f"diavlos-{token}",
        workspace="/tmp",
        mounts=[MountSpec(sshfs_environment.source_path, target)],
        mount_config=sshfs_environment.config,
    )
    await support.unmount(sshfs_environment.transport, sshfs_environment.config, target)
    newer = ResolvedMount(
        MountSpec(sshfs_environment.source_path, target),
        target,
        tag=f"diavlos-{uuid.uuid4().hex}",
    )
    await SSHFSProvider(sshfs_environment.transport, sshfs_environment.config).mount(newer)

    with pytest.raises(MountRecoveryError, match="not the one Diavlos made"):
        await diavlos.get_session(session.handle_id)
    await session.terminate()

    assert await support.mount_is_present(sshfs_environment.transport, target)
    assert diavlos.list_sessions(include_incomplete=True) == []


async def test_cleanup_interrupted_mount(
    request: pytest.FixtureRequest,
    local_tmux_transport: object,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
) -> None:
    """A session interrupted mid-termination is released by cleanup_session()."""
    token = uuid.uuid4().hex
    target = _target(token)
    _cleanup(request, diavlos, sshfs_environment, target)

    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name=f"diavlos-{token}",
        workspace="/tmp",
        mounts=[MountSpec(sshfs_environment.source_path, target)],
        mount_config=sshfs_environment.config,
    )
    handle_id = session.handle_id
    diavlos.registry.transition_state(handle_id, SessionRecordState.CLEANUP_PENDING)

    with pytest.raises(SessionStateError, match="cleanup_session"):
        await diavlos.get_session(handle_id)

    await diavlos.cleanup_session(handle_id)

    assert not await support.mount_is_present(sshfs_environment.transport, target)
    assert diavlos.list_sessions(include_incomplete=True) == []
    assert (
        await sshfs_environment.transport.run(
            f"tmux has-session -t diavlos-{token} 2>/dev/null; printf %s $?"
        )
    ).strip() != "0"


@pytest.mark.docker
async def test_add_to_running_container(
    request: pytest.FixtureRequest,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    docker_client: docker.DockerClient,
    docker_image: str,
) -> None:
    """The late-mount root propagates host mounts made after the container started.

    Only the container's mount table is checked, so this needs no `allow_root`: reading
    through the mount does, as it does for a declared one.
    """
    token = uuid.uuid4().hex
    target = f"/mnt/late/{token}"
    _cleanup(request, diavlos, sshfs_environment, target)

    session = await diavlos.create_session(
        SessionType.DOCKER,
        image=docker_image,
        late_mount_root="/mnt/late",
        mount_config=sshfs_environment.config,
    )

    async def mounted_in_container() -> list[str]:
        table = (await session.exec_cmd("cut -d' ' -f2 /proc/mounts")).check().stdout
        return [line for line in table.splitlines() if line.startswith("/mnt/late/")]

    try:
        assert await mounted_in_container() == []
        await session.add_mounts([MountSpec(sshfs_environment.source_path, target)])
        assert await mounted_in_container() == [target]
        await session.remove_mount(target)
        assert await mounted_in_container() == []
    finally:
        await session.terminate()

    assert diavlos.list_sessions(include_incomplete=True) == []


@pytest.mark.docker
async def test_access_mode_survives_restart(
    request: pytest.FixtureRequest,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    docker_client: docker.DockerClient,
    docker_image: str,
) -> None:
    """The read-only bind of the late-mount root must not extend to the mounts below it."""
    target = f"/mnt/late/{uuid.uuid4().hex}"
    _cleanup(request, diavlos, sshfs_environment, target)
    session = await diavlos.create_session(
        SessionType.DOCKER,
        image=docker_image,
        late_mount_root="/mnt/late",
        mount_config=sshfs_environment.config,
    )

    async def options() -> list[str]:
        table = (await session.exec_cmd("cut -d' ' -f2,4 /proc/mounts")).check().stdout
        rows = dict(line.split(" ") for line in table.splitlines())
        return rows[target].split(",")

    await session.add_mounts(
        [MountSpec(sshfs_environment.source_path, target, MountAccess.READ_WRITE)]
    )
    assert "rw" in await options()

    docker_client.containers.get(session.container_id).restart(timeout=1)

    assert "rw" in await options()
    await session.terminate()
    assert diavlos.list_sessions(include_incomplete=True) == []


@pytest.mark.docker
async def test_late_directory_is_read_only(
    request: pytest.FixtureRequest,
    sshfs_environment: SSHFSEnvironment,
    diavlos: Diavlos,
    docker_client: docker.DockerClient,
    docker_image: str,
) -> None:
    """A link there would redirect a mount on the host, and a file would block the release."""
    _cleanup(request, diavlos, sshfs_environment, f"/mnt/late/{uuid.uuid4().hex}")
    session = await diavlos.create_session(
        SessionType.DOCKER,
        image=docker_image,
        late_mount_root="/mnt/late",
        mount_config=sshfs_environment.config,
    )

    for command in ("mkdir /mnt/late/data", "ln -s /tmp /mnt/late/data"):
        result = await session.exec_cmd(command)
        assert "Read-only file system" in result.stderr

    await session.terminate()
    assert diavlos.list_sessions(include_incomplete=True) == []
