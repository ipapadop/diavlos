# SPDX-License-Identifier: Apache-2.0
"""Tests for adding and removing mounts and forwards while a session runs."""

import asyncio
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest

from diavlos import ForwardSpec, MountSpec, ReverseForwardSpec, SSHFSConfig, TmuxSession
from diavlos.exceptions import (
    ForwardConfigurationError,
    ForwardSetupError,
    MountConfigurationError,
    SessionStateError,
    TransportError,
)
from diavlos.mount import MountHealth, ResolvedMount
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.session_type import SessionType
from diavlos.transport import Transport


class RecordingRunner:
    """Caller-side runner that records SSH commands instead of running them."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    async def run(self, command: str) -> str:
        # Widen the window in which two unlocked additions would interleave.
        await asyncio.sleep(0.01)
        self.commands.append(command)
        return ""


class RecordingProvider:
    """SSHFS provider that records mounts instead of making them.

    The mount table is shared by every instance, as one destination host's would be.
    """

    mounted: ClassVar[list[str]] = []
    unmounted: ClassVar[list[str]] = []

    def __init__(self, _transport: object, config: SSHFSConfig | None = None) -> None:
        self.config = config

    async def check_capabilities(self) -> None:
        pass

    async def health(self, mount_path: str, tag: str | None = None) -> MountHealth:
        return MountHealth.HEALTHY if mount_path in self.mounted else MountHealth.ABSENT

    async def mount(self, mount: ResolvedMount) -> None:
        self.mounted.append(mount.host_path)

    async def stop_unfinished(self, tag: str) -> None:
        pass

    async def unmount(self, mount_path: str, tag: str) -> None:
        self.mounted.remove(mount_path)
        self.unmounted.append(mount_path)


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> RecordingRunner:
    recording = RecordingRunner()
    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", lambda: recording)
    return recording


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> type[RecordingProvider]:
    RecordingProvider.mounted = []
    RecordingProvider.unmounted = []
    monkeypatch.setattr("diavlos.mount.manager.SSHFSProvider", RecordingProvider)
    return RecordingProvider


def _transport() -> MagicMock:
    """Destination transport whose every target is an absent directory, and no tmux."""
    transport = MagicMock(spec=Transport)

    def run(command: Any) -> str:
        if "__DIAVLOS_DIRECTORY_" in str(command):
            return "__DIAVLOS_DIRECTORY_ABSENT__\n"
        if "__DIAVLOS_TMUX_PRESENT__" in str(command):
            return "__DIAVLOS_TMUX_ABSENT__"
        return ""

    transport.run.side_effect = run
    return transport


def _session(
    registry: SessionRegistry,
    *,
    host: str | None = "user@host",
    state: SessionRecordState = SessionRecordState.ACTIVE,
) -> TmuxSession:
    registry.set_session(
        "h",
        {
            "handle_id": "h",
            "host": host,
            "session_name": "diavlos-h",
            "workspace": "/w",
            "session_root": {"path": "/tmp/diavlos-session-h", "state": "planned"},
        },
        SessionType.TMUX,
        state=state,
    )
    return _handle(registry, host=host)


def _handle(registry: SessionRegistry, *, host: str | None = "user@host") -> TmuxSession:
    """Another object for the recorded session, as a second `get_session()` returns."""
    return TmuxSession(
        _transport(),
        handle_id="h",
        host=host,
        session_name="diavlos-h",
        workspace="/w",
        registry=registry,
    )


def _recorded(registry: SessionRegistry, key: str) -> list[dict[str, Any]]:
    return registry.get_session("h")["data"][key]


async def test_first_forward_starts_tunnel(
    runner: RecordingRunner,
) -> None:
    """`add_forwards` starts a tunnel for a session created without one."""
    registry = SessionRegistry()
    session = _session(registry)

    added = await session.add_forwards([ForwardSpec(remote_port=80, local_port=9001)])

    assert [forward.local_port for forward in added] == [9001]
    assert session.forwards == added
    assert runner.commands[1].endswith("-O forward -L 127.0.0.1:9001:127.0.0.1:80 -- user@host")
    assert [(r["local_port"], r["state"]) for r in _recorded(registry, "forwards")] == [
        (9001, "owned")
    ]


async def test_add_keeps_existing_forwards(
    runner: RecordingRunner,
) -> None:
    """`add_forwards` keeps the forwards the session already owns."""
    registry = SessionRegistry()
    session = _session(registry)
    await session.add_forwards([ForwardSpec(remote_port=80, local_port=9001)])

    await session.add_forwards([ForwardSpec(remote_port=443, local_port=9002)])

    assert [forward.local_port for forward in session.forwards] == [9001, 9002]
    assert [r["local_port"] for r in _recorded(registry, "forwards")] == [9001, 9002]


async def test_add_rejects_forwarded_port(runner: RecordingRunner) -> None:
    """`add_forwards` rejects a local port already forwarded."""
    session = _session(SessionRegistry())
    await session.add_forwards([ForwardSpec(remote_port=80, local_port=9001)])

    with pytest.raises(ForwardConfigurationError, match="already forwarded"):
        await session.add_forwards([ForwardSpec(remote_port=443, local_port=9001)])


async def test_concurrent_adds(runner: RecordingRunner) -> None:
    """Each addition rewrites the recorded list, so additions must not interleave."""
    registry = SessionRegistry()
    session = _session(registry)

    await asyncio.gather(
        *(
            session.add_forwards([ForwardSpec(remote_port=80, local_port=9000 + index)])
            for index in range(5)
        )
    )

    assert sorted(r["local_port"] for r in _recorded(registry, "forwards")) == [
        9000,
        9001,
        9002,
        9003,
        9004,
    ]


async def test_concurrent_adds_on_two_objects(
    runner: RecordingRunner,
) -> None:
    """The lock belongs to the session, not to one object built for it."""
    registry = SessionRegistry()
    handles = [_session(registry), _handle(registry)]

    await asyncio.gather(
        *(
            handles[index % 2].add_forwards([ForwardSpec(remote_port=80, local_port=9000 + index)])
            for index in range(4)
        )
    )

    assert sorted(r["local_port"] for r in _recorded(registry, "forwards")) == [
        9000,
        9001,
        9002,
        9003,
    ]


async def test_stale_reconcile_keeps_forward(
    runner: RecordingRunner,
) -> None:
    """Reconciling a stale object keeps a forward added through another."""
    registry = SessionRegistry()
    first = _session(registry)
    await first.add_forwards([ForwardSpec(remote_port=80, local_port=9001)])
    stale = await TmuxSession.from_registry_data(
        registry.get_session("h")["data"], _transport(), registry
    )
    await first.add_forwards([ForwardSpec(remote_port=443, local_port=9002)])

    await stale.reconcile_forwards()

    assert [r["local_port"] for r in _recorded(registry, "forwards")] == [9001, 9002]
    assert [forward.local_port for forward in stale.forwards] == [9001, 9002]


async def test_rebuild_with_a_broken_forward(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Otherwise only a termination could end a forward whose local port was taken."""

    class TakenPort(RecordingRunner):
        """The master of local port 9001 is gone, and another program has the port."""

        async def run(self, command: str) -> str:
            await super().run(command)
            if "fwd-h-9001 -O" in command and "-O exit" not in command:
                msg = "secret"
                raise TransportError(msg)
            return ""

    registry = SessionRegistry()
    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", RecordingRunner)
    session = _session(registry)
    await session.add_forwards([ForwardSpec(remote_port=80, local_port=9001)])
    await session.add_reverse_forwards([ReverseForwardSpec(local_port=1883, remote_port=4000)])
    monkeypatch.setattr("diavlos.forward.tunnel.LocalTransport", TakenPort)

    rebuilt = await TmuxSession.from_registry_data(
        registry.get_session("h")["data"], _transport(), registry
    )

    assert [forward.state.value for forward in rebuilt.forwards] == ["acquiring"]
    assert [forward.state.value for forward in rebuilt.reverse_forwards] == ["owned"]
    assert caplog.messages == [
        "Session 'h': Could not restore the forward of local port 9001: TransportError"
    ]
    with pytest.raises(ForwardSetupError, match="Could not restore"):
        await rebuilt.reconcile_forwards()
    await rebuilt.remove_forward(9001)
    assert rebuilt.forwards == []


async def test_stale_terminate_releases_all(
    runner: RecordingRunner, provider: type[RecordingProvider]
) -> None:
    """An object built before the session owned anything still releases all it owns."""
    registry = SessionRegistry()
    stale = _session(registry)
    first = _handle(registry)
    await first.add_forwards([ForwardSpec(remote_port=80, local_port=9001)])
    await first.add_mounts([MountSpec("/src", "/mnt/src")], SSHFSConfig("caller"))

    await stale.terminate()

    assert registry.get_session("h") is None
    assert provider.unmounted == ["/mnt/src"]
    assert any("-O exit" in command and "fwd-h-9001" in command for command in runner.commands)


async def test_no_changes_during_cleanup(runner: RecordingRunner) -> None:
    session = _session(SessionRegistry(), state=SessionRecordState.CLEANUP_PENDING)

    for reconcile in (
        session.reconcile_mounts,
        session.reconcile_forwards,
        session.reconcile_reverse_forwards,
    ):
        with pytest.raises(SessionStateError, match="not active"):
            await reconcile()
    with pytest.raises(SessionStateError, match="not active"):
        await session.add_forwards([ForwardSpec(remote_port=80)])
    with pytest.raises(SessionStateError, match="not active"):
        await session.add_mounts([MountSpec("/src", "/mnt/src")], SSHFSConfig("caller"))
    assert runner.commands == []


async def test_remove_forward(runner: RecordingRunner) -> None:
    registry = SessionRegistry()
    session = _session(registry)
    await session.add_forwards(
        [
            ForwardSpec(remote_port=80, local_port=9001),
            ForwardSpec(remote_port=443, local_port=9002),
        ]
    )

    await session.remove_forward(9001)

    assert [forward.local_port for forward in session.forwards] == [9002]
    assert [r["local_port"] for r in _recorded(registry, "forwards")] == [9002]
    assert any("-O exit" in command and "fwd-h-9001" in command for command in runner.commands)


async def test_remove_rejects_unknown_port(
    runner: RecordingRunner,
) -> None:
    """`remove_forward` rejects a port the session does not forward."""
    session = _session(SessionRegistry())

    with pytest.raises(ForwardConfigurationError, match="No forward"):
        await session.remove_forward(9001)


async def test_a_first_mount_needs_a_configuration(provider: type[RecordingProvider]) -> None:
    registry = SessionRegistry()
    session = _session(registry)

    with pytest.raises(MountConfigurationError, match="first mount requires"):
        await session.add_mounts([MountSpec("/src", "/mnt/src")])

    assert "mounts" not in registry.get_session("h")["data"]


async def test_add_no_mounts(provider: type[RecordingProvider]) -> None:
    registry = SessionRegistry()
    session = _session(registry)

    assert await session.add_mounts([], SSHFSConfig("caller")) == []

    data = registry.get_session("h")["data"]
    assert "mount_config" not in data
    assert "mounts" not in data


async def test_add_mounts_records(
    provider: type[RecordingProvider],
) -> None:
    registry = SessionRegistry()
    session = _session(registry)

    added = await session.add_mounts([MountSpec("/src", "/mnt/src")], SSHFSConfig("caller"))

    assert [mount.host_path for mount in added] == ["/mnt/src"]
    assert session.mounts == added
    assert provider.mounted == ["/mnt/src"]
    data = registry.get_session("h")["data"]
    assert data["mount_config"] == SSHFSConfig("caller").to_dict()
    assert [(m["host_path"], m["state"]) for m in data["mounts"]] == [("/mnt/src", "owned")]


async def test_add_mounts_other_configuration(
    provider: type[RecordingProvider],
) -> None:
    """One session mounts everything through one SSHFS configuration."""
    session = _session(SessionRegistry())
    await session.add_mounts([MountSpec("/src", "/mnt/src")], SSHFSConfig("caller"))

    with pytest.raises(MountConfigurationError, match="different SSHFSConfig"):
        await session.add_mounts([MountSpec("/other", "/mnt/other")], SSHFSConfig("someone-else"))

    await session.add_mounts([MountSpec("/other", "/mnt/other")])
    assert [mount.host_path for mount in session.mounts] == ["/mnt/src", "/mnt/other"]


async def test_remove_mount(provider: type[RecordingProvider]) -> None:
    registry = SessionRegistry()
    session = _session(registry)
    await session.add_mounts(
        [MountSpec("/src", "/mnt/src"), MountSpec("/other", "/mnt/other")], SSHFSConfig("caller")
    )

    await session.remove_mount("/mnt/src")

    assert provider.unmounted == ["/mnt/src"]
    assert [mount.host_path for mount in session.mounts] == ["/mnt/other"]
    assert [m["host_path"] for m in _recorded(registry, "mounts")] == ["/mnt/other"]


async def test_remove_mount_unknown_target(
    provider: type[RecordingProvider],
) -> None:
    """`remove_mount` rejects a target the session does not mount."""
    session = _session(SessionRegistry())

    with pytest.raises(MountConfigurationError, match="No mount"):
        await session.remove_mount("/mnt/src")


async def test_rebuild_drops_planned_mount(
    provider: type[RecordingProvider],
) -> None:
    """A planned mount touched nothing on the host, so there is nothing to restore."""
    registry = SessionRegistry()
    _session(registry)
    planned = ResolvedMount(MountSpec("/src", "/mnt/src"), "/mnt/src")
    registry.update_session_data(
        "h", {"mount_config": SSHFSConfig("caller").to_dict(), "mounts": [planned.to_dict()]}
    )

    rebuilt = await TmuxSession.from_registry_data(
        registry.get_session("h")["data"], _transport(), registry
    )

    assert rebuilt.mounts == []
    assert _recorded(registry, "mounts") == []
    assert provider.mounted == []


async def test_rebuild_releases_additions(
    runner: RecordingRunner, provider: type[RecordingProvider]
) -> None:
    """Additions are recorded like declarations, so a later process can release them."""
    registry = SessionRegistry()
    session = _session(registry)
    await session.add_forwards([ForwardSpec(remote_port=80, local_port=9001)])
    await session.add_mounts([MountSpec("/src", "/mnt/src")], SSHFSConfig("caller"))

    rebuilt = await TmuxSession.from_registry_data(
        registry.get_session("h")["data"], _transport(), registry
    )
    await rebuilt.terminate()

    assert registry.get_session("h") is None
    assert provider.unmounted == ["/mnt/src"]
    assert any("-O exit" in command and "fwd-h-9001" in command for command in runner.commands)
