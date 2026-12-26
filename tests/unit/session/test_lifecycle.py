# SPDX-License-Identifier: MIT
"""Behavior tests for shared crash-safe session lifecycle coordination."""

import asyncio
import copy
import logging
import os
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from itertools import chain, repeat
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from diavlos.exceptions import (
    ForwardCleanupError,
    MountCleanupError,
    RegistryDataError,
    SessionCleanupError,
    SessionSetupError,
    SessionStateError,
    TransportError,
)
from diavlos.forward import ForwardManager, ForwardSpec, ResolvedForward
from diavlos.mount import MountManager, MountSpec, ResolvedMount
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.runtime import RuntimeStatus
from diavlos.runtime.dtach import DtachRuntime
from diavlos.session import SessionLifecycle
from diavlos.session.lifecycle import create_session
from diavlos.session_root import SessionRoot
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, SSHTransport, Transport

TMUX_DATA = {
    "handle_id": "handle",
    "host": None,
    "session_name": "work",
    "workspace": "/w",
    "session_root": {"path": "/tmp/diavlos-session-handle", "state": "planned"},
}


def _releasing(events: list[str]) -> Callable[[], Awaitable[None]]:
    """A runtime release that records that it ran."""

    async def release() -> None:
        events.append("runtime:release")

    return release


class RecordingRegistry(SessionRegistry):
    """Real registry that exposes completed mutations as events."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.fail_delete = False
        super().__init__()

    def transition_state(
        self, handle_id: str, state: SessionRecordState, updates: dict[str, Any] | None = None
    ) -> None:
        super().transition_state(handle_id, state, updates)
        self.events.append(f"state:{state.value}")

    def update_session_data(self, handle_id: str, updates: dict[str, Any]) -> None:
        super().update_session_data(handle_id, updates)
        self.events.append(f"data:{','.join(updates)}")

    def delete_session(self, handle_id: str) -> None:
        if self.fail_delete:
            msg = "registry delete failed"
            raise OSError(msg)
        super().delete_session(handle_id)
        self.events.append("registry:delete")


class RecordingMountManager:
    """Small behavioral stand-in for the mount release boundary."""

    def __init__(self, events: list[str], *, release_error: Exception | None = None) -> None:
        self.events = events
        self.release_error = release_error

    async def release_all(self) -> None:
        self.events.append("mount:release")
        if self.release_error is not None:
            raise self.release_error


def make_registry(tmp_path: Path, events: list[str]) -> RecordingRegistry:
    """Create a real registry isolated to one behavior test."""
    return RecordingRegistry(events)


def seed_record(
    registry: SessionRegistry,
    *,
    state: SessionRecordState,
    mounts: Sequence[ResolvedMount] = (),
) -> None:
    """Persist one complete record in the requested lifecycle state."""
    registry.set_session(
        "handle",
        {
            "handle_id": "handle",
            "host": None,
            "session_name": "work",
            "workspace": "/workspace",
            "mounts": [mount.to_dict() for mount in mounts],
            "session_root": {"path": "/tmp/diavlos-session-handle", "state": "planned"},
        },
        SessionType.TMUX,
        state=state,
    )


def test_runtime_status_has_stable_public_values() -> None:
    """Catch runtime inspection results that cannot cross public boundaries."""
    assert RuntimeStatus.PRESENT == "present"
    assert RuntimeStatus.ABSENT == "absent"


def test_begin_creation_persists_complete_provisional_record(tmp_path: Path) -> None:
    """Catch external creation starting without complete durable ownership data."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    lifecycle = SessionLifecycle(registry)
    session_data = {**TMUX_DATA, "mounts": []}

    lifecycle.begin_creation("handle", SessionType.TMUX, session_data)

    assert registry.get_session("handle") == {
        "schema_version": 1,
        "type": "tmux",
        "state": "creating",
        "data": session_data,
        "user_data": None,
    }


def test_activate_persists_runtime_data_before_active_state(tmp_path: Path) -> None:
    """Catch activation becoming visible before its runtime locator is durable."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    lifecycle = SessionLifecycle(registry)
    lifecycle.begin_creation("handle", SessionType.TMUX, {**TMUX_DATA, "session_name": "new"})

    lifecycle.activate("handle", {"session_name": "work"})

    record = registry.get_session("handle")
    assert record is not None
    assert events == ["data:session_name", "state:active"]
    assert record["state"] == "active"
    assert record["data"]["session_name"] == "work"


def test_activate_does_not_transition_when_runtime_data_write_fails(tmp_path: Path) -> None:
    """Catch activation continuing after its write-ahead data write fails."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    lifecycle = SessionLifecycle(registry)
    lifecycle.begin_creation("handle", SessionType.TMUX, TMUX_DATA)

    with pytest.raises(RegistryDataError, match="unknown fields: bogus"):
        lifecycle.activate("handle", {"bogus": "work"})

    assert events == []
    assert registry.get_session("handle") == {
        "schema_version": 1,
        "type": "tmux",
        "state": "creating",
        "data": TMUX_DATA,
        "user_data": None,
    }


@pytest.mark.parametrize(
    "state",
    [SessionRecordState.ACTIVE, SessionRecordState.CLEANUP_PENDING],
)
def test_activate_rejects_noncreating_record_without_mutating_runtime_data(
    tmp_path: Path,
    state: SessionRecordState,
) -> None:
    """Catch invalid activation overwriting durable runtime ownership first."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=state)
    original = copy.deepcopy(registry.get_session("handle"))
    lifecycle = SessionLifecycle(registry)

    with pytest.raises(SessionStateError, match=state.value):
        lifecycle.activate("handle", {"session_name": "replacement"})

    assert events == []
    assert registry.get_session("handle") == original


async def test_terminate_persists_pending_before_runtime_cleanup(tmp_path: Path) -> None:
    """Catch runtime mutation occurring before cleanup ownership is durable."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.ACTIVE)
    lifecycle = SessionLifecycle(registry)

    await lifecycle.terminate("handle", release_runtime=_releasing(events))

    assert events == ["state:cleanup_pending", "runtime:release", "registry:delete"]
    assert registry.get_session("handle") is None


async def test_terminate_registry_failure_performs_no_external_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catch cleanup proceeding when the ACTIVE-to-pending transition fails."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.ACTIVE)
    manager = RecordingMountManager(events)
    lifecycle = SessionLifecycle(registry, cast("MountManager", manager))

    def fail_transition(*args: object) -> None:
        msg = "transition failed"
        raise OSError(msg)

    monkeypatch.setattr(registry, "transition_state", fail_transition)

    with pytest.raises(SessionCleanupError) as caught:
        await lifecycle.terminate("handle", release_runtime=_releasing(events))

    assert events == []
    assert caught.value.failures == [
        {
            "phase": "registry",
            "resource_type": "registry",
            "locator": "handle",
            "error": caught.value.failures[0]["error"],
        }
    ]
    assert isinstance(caught.value.failures[0]["error"], OSError)
    assert registry.get_session("handle")["state"] == "active"


async def test_pending_terminate_retries_cleanup_on_same_lifecycle(tmp_path: Path) -> None:
    """Catch a retry becoming a no-op merely because pending was already persisted."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.CLEANUP_PENDING)
    lifecycle = SessionLifecycle(registry)

    await lifecycle.terminate("handle", release_runtime=_releasing(events))

    assert events == ["runtime:release", "registry:delete"]
    assert registry.get_session("handle") is None


async def test_cleanup_invokes_manager_for_empty_persisted_mount_list(tmp_path: Path) -> None:
    """Catch empty mount lists bypassing manager-owned handle-directory cleanup."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.ACTIVE)
    manager = RecordingMountManager(events)
    lifecycle = SessionLifecycle(registry, cast("MountManager", manager))

    await lifecycle.terminate("handle", release_runtime=_releasing(events))

    assert events == [
        "state:cleanup_pending",
        "runtime:release",
        "mount:release",
        "registry:delete",
    ]


async def test_terminate_missing_record_is_idempotent(tmp_path: Path) -> None:
    """Catch a completed cleanup retry invoking an external runtime callback."""
    events: list[str] = []
    lifecycle = SessionLifecycle(make_registry(tmp_path, events))

    await lifecycle.terminate("missing", release_runtime=_releasing(events))

    assert events == []


async def test_terminate_rejects_creating_record_without_external_cleanup(tmp_path: Path) -> None:
    """Catch normal termination bypassing the creation-rollback state path."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.CREATING)
    lifecycle = SessionLifecycle(registry)

    with pytest.raises(SessionStateError, match="creating"):
        await lifecycle.terminate("handle", release_runtime=_releasing(events))

    assert events == []
    assert registry.get_session("handle")["state"] == "creating"


async def test_rollback_creation_marks_pending_before_cleanup(tmp_path: Path) -> None:
    """Catch rollback mutation starting while the record still appears creating."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.CREATING)
    manager = RecordingMountManager(events)
    lifecycle = SessionLifecycle(registry, cast("MountManager", manager))

    await lifecycle.rollback_creation("handle", _releasing(events))

    assert events == [
        "state:cleanup_pending",
        "runtime:release",
        "mount:release",
        "registry:delete",
    ]


async def test_rollback_creation_can_skip_runtime_that_was_never_created(tmp_path: Path) -> None:
    """Catch mount rollback requiring a nonexistent backend runtime callback."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.CREATING)
    manager = RecordingMountManager(events)
    lifecycle = SessionLifecycle(registry, cast("MountManager", manager))

    await lifecycle.rollback_creation("handle")

    assert events == ["state:cleanup_pending", "mount:release", "registry:delete"]


async def test_cleanup_flattens_exact_manager_failures_and_retains_pending(tmp_path: Path) -> None:
    """Catch mount failure identity being collapsed or the retry record being lost."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.ACTIVE)
    mount_error = RuntimeError("unmount failed")
    mount_failure = {
        "phase": "mount",
        "resource_type": "sshfs",
        "locator": "/session",
        "error": mount_error,
    }
    manager = RecordingMountManager(
        events,
        release_error=MountCleanupError("mount cleanup failed", [mount_failure]),
    )
    lifecycle = SessionLifecycle(registry, cast("MountManager", manager))

    with pytest.raises(SessionCleanupError) as caught:
        await lifecycle.terminate("handle", release_runtime=_releasing(events))

    assert caught.value.failures == [mount_failure]
    assert events == ["state:cleanup_pending", "runtime:release", "mount:release"]
    assert registry.get_session("handle")["state"] == "cleanup_pending"


async def test_cleanup_attempts_mount_release_after_runtime_failure(tmp_path: Path) -> None:
    """Catch one runtime failure preventing later owned mounts from being released."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    mount = make_mount()
    seed_record(registry, state=SessionRecordState.ACTIVE, mounts=[mount])
    mount_error = RuntimeError("unmount failed")
    mount_failure = {
        "phase": "mount",
        "resource_type": "sshfs",
        "locator": "/session",
        "error": mount_error,
    }
    manager = RecordingMountManager(
        events,
        release_error=MountCleanupError("mount cleanup failed", [mount_failure]),
    )
    lifecycle = SessionLifecycle(registry, cast("MountManager", manager))
    runtime_error = RuntimeError("runtime failed")

    def fail_runtime() -> None:
        events.append("runtime:release")
        raise runtime_error

    with pytest.raises(SessionCleanupError) as caught:
        await lifecycle.terminate("handle", release_runtime=fail_runtime)

    assert events == ["state:cleanup_pending", "runtime:release", "mount:release"]
    assert caught.value.failures == [
        {
            "phase": "runtime",
            "resource_type": "runtime",
            "locator": "handle",
            "error": runtime_error,
        },
        mount_failure,
    ]
    assert registry.get_session("handle")["state"] == "cleanup_pending"


async def test_cleanup_flattens_backend_runtime_resource_failures(tmp_path: Path) -> None:
    """Catch actionable backend resource failures becoming one opaque runtime error."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.ACTIVE)
    socket_error = RuntimeError("socket replaced")
    fifo_error = RuntimeError("fifo removal failed")
    runtime_failures = [
        {
            "phase": "runtime",
            "resource_type": "dtach_socket",
            "locator": "/tmp/session.sock",
            "error": socket_error,
        },
        {
            "phase": "runtime",
            "resource_type": "dtach_fifo",
            "locator": "/tmp/session.fifo",
            "error": fifo_error,
        },
    ]
    lifecycle = SessionLifecycle(registry)

    def fail_runtime_resources() -> None:
        handle_id = "handle"
        raise SessionCleanupError(handle_id, runtime_failures)

    with pytest.raises(SessionCleanupError) as caught:
        await lifecycle.terminate("handle", release_runtime=fail_runtime_resources)

    assert caught.value.failures == runtime_failures
    assert registry.get_session("handle")["state"] == "cleanup_pending"


async def test_cleanup_reports_registry_deletion_failure_and_keeps_record(tmp_path: Path) -> None:
    """Catch a failed final delete being reported as successful termination."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.ACTIVE)
    registry.fail_delete = True
    lifecycle = SessionLifecycle(registry)

    with pytest.raises(SessionCleanupError) as caught:
        await lifecycle.terminate("handle", release_runtime=_releasing(events))

    assert caught.value.failures[0] == {
        "phase": "registry",
        "resource_type": "registry",
        "locator": "handle",
        "error": caught.value.failures[0]["error"],
    }
    assert isinstance(caught.value.failures[0]["error"], OSError)
    assert registry.get_session("handle")["state"] == "cleanup_pending"


async def test_cleanup_wraps_unstructured_mount_failure(tmp_path: Path) -> None:
    """Catch an unexpected manager failure escaping without resource identity."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.ACTIVE)
    manager = RecordingMountManager(events, release_error=RuntimeError("manager failed"))
    lifecycle = SessionLifecycle(registry, cast("MountManager", manager))

    with pytest.raises(SessionCleanupError) as caught:
        await lifecycle.terminate("handle", release_runtime=AsyncMock())

    assert caught.value.failures[0] == {
        "phase": "mount",
        "resource_type": "mount",
        "locator": "handle",
        "error": caught.value.failures[0]["error"],
    }


def make_mount() -> ResolvedMount:
    """Return one literal resolved mount for lifecycle boundary tests."""
    return ResolvedMount(MountSpec("/caller", "/session"), "/session")


class RecordingForwardManager:
    """Small behavioral stand-in for the forward release boundary."""

    def __init__(self, events: list[str], *, release_error: Exception | None = None) -> None:
        self.events = events
        self.release_error = release_error

    async def release_all(self) -> None:
        """Record the release boundary, failing when the test asked it to."""
        self.events.append("forward:release")
        if self.release_error is not None:
            raise self.release_error


async def test_cleanup_releases_forwards_after_the_runtime_and_before_mounts(
    tmp_path: Path,
) -> None:
    """Ownership order decides release order, so a retry finds a predictable record."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    mount = make_mount()
    seed_record(registry, state=SessionRecordState.ACTIVE, mounts=[mount])
    lifecycle = SessionLifecycle(
        registry,
        cast("MountManager", RecordingMountManager(events)),
        cast("ForwardManager", RecordingForwardManager(events)),
    )

    await lifecycle.terminate("handle", release_runtime=_releasing(events))

    assert events == [
        "state:cleanup_pending",
        "runtime:release",
        "forward:release",
        "mount:release",
        "registry:delete",
    ]


async def test_cleanup_reports_a_forward_failure_and_still_releases_mounts(tmp_path: Path) -> None:
    """One stuck forward must not strand the mounts behind it."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    mount = make_mount()
    seed_record(registry, state=SessionRecordState.ACTIVE, mounts=[mount])
    failure = {
        "phase": "forward",
        "resource_type": "forward",
        "locator": "8080",
        "error": RuntimeError("stuck"),
    }
    lifecycle = SessionLifecycle(
        registry,
        cast("MountManager", RecordingMountManager(events)),
        cast(
            "ForwardManager",
            RecordingForwardManager(
                events, release_error=ForwardCleanupError("forward cleanup failed", [failure])
            ),
        ),
    )

    with pytest.raises(SessionCleanupError) as caught:
        await lifecycle.terminate("handle", release_runtime=None)

    assert caught.value.failures == [failure]
    assert events == ["state:cleanup_pending", "forward:release", "mount:release"]
    assert registry.get_session("handle")["state"] == "cleanup_pending"


async def test_cleanup_wraps_an_unstructured_forward_failure(tmp_path: Path) -> None:
    """An error the forward manager did not aggregate is still attributed to a forward."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.ACTIVE)
    error = RuntimeError("ssh vanished")
    lifecycle = SessionLifecycle(
        registry,
        None,
        cast("ForwardManager", RecordingForwardManager(events, release_error=error)),
    )

    with pytest.raises(SessionCleanupError) as caught:
        await lifecycle.terminate("handle", release_runtime=None)

    assert caught.value.failures == [
        {
            "phase": "forward",
            "resource_type": "forward",
            "locator": "handle",
            "error": error,
        }
    ]


async def test_cleanup_retry_resumes_from_the_recorded_release_progress(tmp_path: Path) -> None:
    """A retry asks the record what is left, so a forward closed once is not closed again."""
    events: list[str] = []
    registry = make_registry(tmp_path, events)
    seed_record(registry, state=SessionRecordState.ACTIVE)
    forwards = [
        ResolvedForward(
            ForwardSpec(80),
            9001,
            f"/run/diavlos-ssh-{os.getuid()}/fwd-handle-9001",
            ResourceState.OWNED,
        ),
        ResolvedForward(
            ForwardSpec(80),
            9002,
            f"/run/diavlos-ssh-{os.getuid()}/fwd-handle-9002",
            ResourceState.OWNED,
        ),
    ]
    registry.update_session_data(
        "handle", {"forwards": [forward.to_dict() for forward in forwards]}
    )
    exits: list[str] = []

    class StuckOnceRunner(LocalTransport):
        async def run(self, command: Any) -> str:
            rendered = str(command)
            if "-O exit" in rendered:
                exits.append(rendered)
                if "9002" in rendered and len(exits) == 2:
                    msg = "stuck"
                    raise TransportError(msg)
            return ""

    manager = ForwardManager("user@host", registry, "handle", StuckOnceRunner())
    lifecycle = SessionLifecycle(registry, None, manager)

    with pytest.raises(SessionCleanupError):
        await lifecycle.terminate("handle", release_runtime=None)
    await lifecycle.terminate("handle", release_runtime=None)

    assert [command.split(" -S ")[1].split()[0] for command in exits] == [
        f"/run/diavlos-ssh-{os.getuid()}/fwd-handle-9001",
        f"/run/diavlos-ssh-{os.getuid()}/fwd-handle-9002",
        f"/run/diavlos-ssh-{os.getuid()}/fwd-handle-9002",
    ]
    assert registry.get_session("handle") is None


LIFECYCLE_LOGGER = "diavlos.session.lifecycle"


async def test_a_release_is_logged_only_once_the_record_is_deleted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    registry = make_registry(tmp_path, [])
    seed_record(registry, state=SessionRecordState.ACTIVE)
    caplog.set_level(logging.INFO, "diavlos")

    registry.fail_delete = True
    with pytest.raises(SessionCleanupError):
        await SessionLifecycle(registry).terminate("handle", None)
    assert caplog.record_tuples == []

    registry.fail_delete = False
    await SessionLifecycle(registry).terminate("handle", None)
    assert caplog.record_tuples == [(LIFECYCLE_LOGGER, logging.INFO, "Released session 'handle'")]


async def test_a_creation_is_logged_with_its_type_handle_and_locator(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, "diavlos")
    runtime = DtachRuntime(MagicMock(spec=Transport), SessionRegistry(), workspace="/w")

    handle_id = await create_session(runtime)

    message = f"Created dtach session {handle_id!r} ({runtime.locator})"
    assert caplog.record_tuples == [(LIFECYCLE_LOGGER, logging.INFO, message)]


async def test_an_incomplete_rollback_is_logged_without_the_text_of_its_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, "diavlos")
    registry = SessionRegistry()
    # The session root is created; the runtime then fails to start and to be released.
    error = TransportError("failed: s3cret")
    error.__cause__ = subprocess.CalledProcessError(1, "run s3cret")
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = chain([""], repeat(error))

    with pytest.raises(SessionSetupError) as caught:
        await create_session(DtachRuntime(transport, registry, workspace="/w"))

    handle_id = caught.value.handle_id
    assert registry.list_sessions(include_incomplete=True) == [handle_id]
    message = (
        f"Rollback of session {handle_id!r} is incomplete; its record is kept for "
        f"cleanup_session(). Not released: runtime {handle_id!r} (TransportError)"
    )
    warnings = [entry for entry in caplog.record_tuples if entry[1] >= logging.WARNING]
    assert warnings == [
        (
            LIFECYCLE_LOGGER,
            logging.WARNING,
            message,
        )
    ]
    assert "failed with TransportError; rolling back" in caplog.text
    assert "s3cret" not in caplog.text


def _creating() -> tuple[SessionRegistry, asyncio.Task[str]]:
    """Start creating a dtach session on a host where every command succeeds."""
    registry = SessionRegistry()
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""
    runtime = DtachRuntime(transport, registry, workspace="/w")
    return registry, asyncio.create_task(create_session(runtime))


async def test_a_cancelled_creation_waits_for_the_step_it_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A command it stopped waiting for could still start the runtime, after a cleanup looked."""
    started, release = asyncio.Event(), asyncio.Event()
    acquired: list[str] = []

    async def acquire(_self: DtachRuntime, handle_id: str, _mounts: Sequence[ResolvedMount]) -> str:
        started.set()
        await release.wait()
        acquired.append(handle_id)
        return "locator"

    released: list[str] = []

    async def release_own(_self: DtachRuntime, handle_id: str, _data: dict[str, Any]) -> None:
        released.append(handle_id)

    monkeypatch.setattr(DtachRuntime, "acquire", acquire)
    monkeypatch.setattr(DtachRuntime, "release_own", release_own)
    registry, creating = _creating()
    await started.wait()

    creating.cancel()
    await asyncio.sleep(0.01)
    assert not creating.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await creating
    # The caller never learns the handle, so what the creation made is released as after a failure.
    assert len(acquired) == 1
    assert released == acquired
    assert registry.list_sessions(include_incomplete=True) == []


async def test_a_cancellation_lets_the_rollback_of_a_failed_creation_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cut short, it would leave what the creation made, and its caller no handle."""
    rolling_back, release = asyncio.Event(), asyncio.Event()
    released: list[str] = []

    async def acquire(_self: DtachRuntime, _handle: str, _mounts: Sequence[ResolvedMount]) -> str:
        msg = "no dtach"
        raise SessionSetupError(msg)

    async def release_own(_self: DtachRuntime, handle_id: str, _data: dict[str, Any]) -> None:
        rolling_back.set()
        await release.wait()
        released.append(handle_id)

    monkeypatch.setattr(DtachRuntime, "acquire", acquire)
    monkeypatch.setattr(DtachRuntime, "release_own", release_own)
    registry, creating = _creating()
    await rolling_back.wait()

    creating.cancel()
    await asyncio.sleep(0.01)
    assert not creating.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await creating
    assert len(released) == 1
    assert registry.list_sessions(include_incomplete=True) == []


async def test_a_creation_that_abandons_its_start_keeps_the_record(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The runtime may still appear, so finding none now would not prove that it is gone."""
    started = asyncio.Event()
    release_own = AsyncMock()

    async def acquire(_self: DtachRuntime, _handle: str, _mounts: Sequence[ResolvedMount]) -> str:
        started.set()
        await asyncio.sleep(10)
        return "locator"

    monkeypatch.setattr(DtachRuntime, "acquire", acquire)
    monkeypatch.setattr(DtachRuntime, "acquire_grace", 0.01)
    monkeypatch.setattr(DtachRuntime, "release_own", release_own)
    registry, creating = _creating()
    await started.wait()

    creating.cancel()

    with pytest.raises(asyncio.CancelledError):
        await creating
    release_own.assert_not_called()
    [handle_id] = registry.list_sessions(include_incomplete=True)
    assert handle_id in caplog.text


async def test_a_release_on_a_host_that_stopped_answering_fails_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a limit it would wait for as long as the host is stuck."""
    stuck = tmp_path / "stuck"
    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"#!/bin/sh\n[ -e {stuck} ] && exec sleep 60\n"
        'for command; do :; done\nexec sh -c "$command"\n'
    )
    ssh.chmod(0o700)
    monkeypatch.setattr(SSHTransport, "executable", str(ssh))
    transport = SSHTransport("host", multiplex=False, cleanup_timeout=0.3)
    registry = SessionRegistry()
    root = SessionRoot(transport, registry, "h")
    registry.set_session(
        "h",
        {
            "handle_id": "h",
            "host": "host",
            "session_name": "s",
            "workspace": "/w",
            "session_root": {"path": str(root.path), "state": "owned"},
        },
        SessionType.TMUX,
    )
    lifecycle = SessionLifecycle(registry, session_root=root)
    stuck.touch()

    async with asyncio.timeout(10):
        with pytest.raises(SessionCleanupError):
            await lifecycle.terminate("h", None)
    record = registry.get_session("h")
    assert record is not None
    assert record["state"] == SessionRecordState.CLEANUP_PENDING

    stuck.unlink()
    await lifecycle.terminate("h", None)
    assert registry.get_session("h") is None
