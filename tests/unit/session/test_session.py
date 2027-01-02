# SPDX-License-Identifier: Apache-2.0
import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Never, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from diavlos import DockerSession, DtachSession, TmuxSession
from diavlos.command import CommandResult
from diavlos.exceptions import (
    BatchSyncError,
    SessionExecutionError,
    SessionTimeoutError,
    TransportError,
)
from diavlos.mount import MountManager, MountSpec, ResolvedMount
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.runtime import RuntimeStatus
from diavlos.session.session import Session
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, Transport
from tests.unit.fakes import active_record, registry_mock, tmux_data
from tests.unit.session.fakes import exec_client, spooling_transport


class MockSession(Session):
    def __init__(
        self,
        transport: Transport | None = None,
        *,
        handle_id: str = "test-handle",
        registry: SessionRegistry | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            transport or MagicMock(spec=Transport),
            handle_id=handle_id,
            host=None,
            registry=registry or registry_mock(),
            **kwargs,
        )

    def runtime_data(self) -> dict:
        return {}

    @classmethod
    async def from_registry_data(cls, *args: Any, **kwargs: Any) -> None:
        pass

    @classmethod
    async def create(cls, *args: Any, **kwargs: Any) -> None:
        pass

    async def run_cmd(self, command) -> str:
        return ""

    async def exec_cmd(self, command, *, timeout=None) -> CommandResult:
        return CommandResult(command, 0, await self.run_cmd(command), "")

    async def capture_output(self, *, lines=200) -> str:
        return ""

    async def interactive_shell(self) -> None:
        pass

    async def terminate(self) -> None:
        pass


def _recorded_registry() -> SessionRegistry:
    """A registry with an active session that owns nothing."""
    registry = SessionRegistry()
    registry.set_session("handle", tmux_data("handle"), SessionType.TMUX)
    return registry


async def test_runtime_status() -> None:
    """A session inspects its runtime through the runtime class it declares."""

    class StubRuntime:
        @classmethod
        async def status(cls, data, transport) -> RuntimeStatus:
            root = {"path": str(session.session_root), "state": "owned"}
            assert data == {"locator": "value", "session_root": root}
            return RuntimeStatus.PRESENT

    class InspectableSession(MockSession):
        runtime_class = StubRuntime

        def runtime_data(self) -> dict:
            return {"locator": "value"}

    session = InspectableSession()
    assert await session.runtime_status() is RuntimeStatus.PRESENT


async def test_reconcile_mounts() -> None:
    """The manager reads and rewrites the record; the session keeps no copy."""
    reconciled = ResolvedMount(
        MountSpec("/caller", "/session"),
        "/session",
        state=ResourceState.OWNED,
    )

    class RecordingManager:
        def __init__(self) -> None:
            self.calls = 0

        @property
        def items(self) -> list[ResolvedMount]:
            return [reconciled] if self.calls else []

        async def reconcile(self) -> list[ResolvedMount]:
            self.calls += 1
            return [reconciled]

    manager = RecordingManager()
    session = MockSession(
        handle_id="handle",
        registry=_recorded_registry(),
        mount_manager=cast("MountManager", manager),
    )

    await session.reconcile_mounts()

    assert manager.calls == 1
    assert session.mounts == [reconciled]


async def test_reconcile_without_mounts() -> None:
    """Catch no-mount sessions requiring a provider or configuration to be usable."""
    session = MockSession(handle_id="handle", registry=_recorded_registry())

    await session.reconcile_mounts()

    assert session.mounts == []


async def test_context_avoids_session_shell(monkeypatch) -> None:
    """`run_cmd()` may only confirm a send, and `exec_cmd()` waits for a busy shell."""

    class LineSession(MockSession):
        async def run_cmd(self, command) -> str:
            return f"Command sent to session: {command}"

        async def exec_cmd(self, command, *, timeout=None) -> Never:
            pytest.fail(f"ran {command!r} in the session's shell")

    monkeypatch.setenv("HOME", "/home/with space")

    assert (await LineSession(LocalTransport()).get_context())["home"] == "/home/with space"


@pytest.mark.parametrize("home", [None, ""])
async def test_context_without_home(monkeypatch, caplog, home) -> None:
    """An empty home would turn `{home}/x` into `/x`."""
    if home is None:
        monkeypatch.delenv("HOME")
    else:
        monkeypatch.setenv("HOME", home)

    with caplog.at_level(logging.WARNING):
        context = await MockSession(LocalTransport()).get_context()

    assert context["home"] == "/root"
    assert caplog.record_tuples == [
        (
            "diavlos.session.session",
            logging.WARNING,
            "Session 'test-handle' has no home directory; using /root for {home} in manifest paths",
        )
    ]


async def test_context_undecodable_home() -> None:
    """The replaced text names another directory, which a sync would write to."""
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "/home/a\N{REPLACEMENT CHARACTER}b"

    with pytest.raises(SessionExecutionError, match="home directory"):
        await MockSession(transport).get_context()


async def test_context_unexpected_error() -> None:
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = RuntimeError("unexpected failure")

    with pytest.raises(RuntimeError, match="unexpected failure"):
        await MockSession(transport).get_context()


async def test_session_get_context_caching() -> None:
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "/home/user"
    session = MockSession(transport)

    assert (await session.get_context())["home"] == "/home/user"
    assert (await session.get_context())["home"] == "/home/user"

    assert transport.run.call_count == 1


class MockSyncSession(MockSession):
    """Session that records its transfers, and fails those of the sources in `fail_on`."""

    def __init__(self) -> None:
        super().__init__()
        self.transport.run.return_value = "/home/mock"
        self.sync_calls = []
        self.fail_on: set[str] = set()

    async def sync_local_to_remote(self, src, dest) -> None:
        if str(src) in self.fail_on:
            msg = "Sync failed"
            raise TransportError(msg)
        self.sync_calls.append((src, dest))


class BarrierSyncSession(MockSyncSession):
    """Sync session whose transfers only succeed while they overlap."""

    def __init__(self, transfers: int, *, timeout: float = 10.0) -> None:
        super().__init__()
        self.barrier = asyncio.Barrier(transfers)
        self.timeout = timeout

    async def sync_local_to_remote(self, src, dest) -> None:
        try:
            async with asyncio.timeout(self.timeout):
                await self.barrier.wait()
        except (TimeoutError, asyncio.BrokenBarrierError) as exc:
            msg = "the transfers did not overlap"
            raise TransportError(msg) from exc
        await super().sync_local_to_remote(src, dest)


def _manifest(tmp_path, count: int) -> Path:
    """Write a manifest of independent transfers and return its path."""
    manifest_path = tmp_path / "sync.json"
    manifest_path.write_text(
        json.dumps([{"src": f"file{index}.txt", "dest": f"/r/{index}"} for index in range(count)])
    )
    return manifest_path


async def test_manifest_sync_is_concurrent(tmp_path) -> None:
    """Independent transfers must overlap instead of running one after another."""
    session = BarrierSyncSession(transfers=3)

    await session.sync_from_manifest(str(_manifest(tmp_path, 3)))

    assert sorted(dest for _, dest in session.sync_calls) == ["/r/0", "/r/1", "/r/2"]


async def test_manifest_worker_limit(tmp_path) -> None:
    """A worker limit bounds concurrency, so overlapping transfers cannot all meet."""
    session = BarrierSyncSession(transfers=3, timeout=0.05)

    with pytest.raises(BatchSyncError) as excinfo:
        await session.sync_from_manifest(str(_manifest(tmp_path, 3)), max_workers=1)

    assert len(excinfo.value.errors) == 3


async def test_manifest_failure_order(tmp_path) -> None:
    """Failures stop no other transfer, and are reported in the order of the manifest."""
    manifest_path = tmp_path / "sync.json"
    manifest_path.write_text(
        json.dumps(
            [
                {"src": "good.txt", "dest": "/r/good"},
                {"src": "first-bad.txt", "dest": "/r/first"},
                {"src": "second-bad.txt", "dest": "/r/second"},
            ]
        )
    )
    session = MockSyncSession()
    session.fail_on = {str(tmp_path / "first-bad.txt"), str(tmp_path / "second-bad.txt")}

    with pytest.raises(BatchSyncError) as excinfo:
        await session.sync_from_manifest(str(manifest_path))

    errors = excinfo.value.errors
    assert [error.mapping.dest for error in errors] == ["/r/first", "/r/second"]
    assert errors[0].mapping.src == str(tmp_path / "first-bad.txt")
    assert [dest for _, dest in session.sync_calls] == ["/r/good"]


async def test_manifest_rejects_bad_limit(tmp_path) -> None:
    """A worker limit that could never run a transfer is refused."""
    session = MockSyncSession()

    with pytest.raises(ValueError, match="max_workers"):
        await session.sync_from_manifest(str(_manifest(tmp_path, 1)), max_workers=0)

    assert session.sync_calls == []


async def test_empty_manifest(tmp_path) -> None:
    """A manifest with nothing to transfer does nothing."""
    session = MockSyncSession()

    await session.sync_from_manifest(str(_manifest(tmp_path, 0)))

    assert session.sync_calls == []


class SlowSyncSession(MockSyncSession):
    """Sync session whose transfers take long enough to be cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0
        self.started = asyncio.Event()

    async def sync_local_to_remote(self, src, dest) -> None:
        self.attempts += 1
        self.started.set()
        await asyncio.sleep(10)
        await super().sync_local_to_remote(src, dest)


async def test_cancelled_manifest_sync(tmp_path) -> None:
    """A cancellation, which is how an interrupt arrives, must not wait for the manifest."""
    session = SlowSyncSession()
    batch = asyncio.create_task(
        session.sync_from_manifest(str(_manifest(tmp_path, 20)), max_workers=1)
    )
    await session.started.wait()

    batch.cancel()

    with pytest.raises(asyncio.CancelledError):
        await batch
    assert session.attempts == 1
    assert session.sync_calls == []


def _backend_session(backend: str) -> Session:
    """Build a session of one backend whose commands all succeed."""
    registry = registry_mock()
    registry.get_session.return_value = active_record("h")
    fields = {"handle_id": "h", "host": None, "registry": registry}
    if backend == "tmux":
        return TmuxSession(spooling_transport(), session_name="s", workspace="/w", **fields)
    if backend == "dtach":
        return DtachSession(spooling_transport(), workspace="/w", **fields)
    client = exec_client(0)
    client.containers.get.return_value.exec_run.return_value = (0, b"")
    return DockerSession(
        MagicMock(spec=Transport), container_id="c", image="alpine", docker_client=client, **fields
    )


@pytest.mark.parametrize("backend", ["tmux", "dtach", "docker"])
@pytest.mark.parametrize("method", ["run_cmd", "exec_cmd"])
async def test_command_log(caplog, backend: str, method: str) -> None:
    """A command can hold a secret, such as a token in its arguments."""
    session = _backend_session(backend)

    with caplog.at_level(logging.DEBUG):
        await getattr(session, method)("login --token hunter2")

    assert [record.levelno for record in caplog.records] == [logging.DEBUG]
    assert "command" in caplog.text
    assert "'h'" in caplog.text
    assert "hunter2" not in caplog.text


@pytest.mark.parametrize("backend", ["tmux", "dtach"])
async def test_interrupt_reports_a_busy_shell(monkeypatch, backend: str) -> None:
    """A command that ignores the signal must not pass for one that was stopped."""
    session = _backend_session(backend)
    monkeypatch.setattr(session, "exec_cmd", AsyncMock(side_effect=SessionTimeoutError("secret")))
    monkeypatch.setattr(session, "list_jobs", AsyncMock(return_value=[]))

    with pytest.raises(SessionTimeoutError, match="still busy 3 seconds") as raised:
        await session.interrupt(timeout=3)

    assert "secret" not in str(raised.value)
