# SPDX-License-Identifier: Apache-2.0
"""Shared crash-safe lifecycle coordination for session-owned resources."""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from diavlos.concurrency import settled, was_abandoned
from diavlos.exceptions import (
    CleanupFailure,
    ForwardCleanupError,
    MountCleanupError,
    MountConfigurationError,
    SessionCleanupError,
    SessionNameError,
    SessionSetupError,
    SessionStateError,
    SetupStep,
)
from diavlos.forward.manager import ForwardManager
from diavlos.forward.models import ForwardSpec, ResolvedForward, ReverseForwardSpec
from diavlos.forward.reverse import ReverseForwardManager
from diavlos.mount import MountSpec, SSHFSConfig
from diavlos.mount.manager import MountManager
from diavlos.mount.models import ResolvedMount
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.runtime.runtime import Runtime, recorded_stop_timeout
from diavlos.session_root import SessionRoot, check_session_root_parent
from diavlos.transport.releasing import releasing

logger = logging.getLogger(__name__)


class SessionLifecycle:
    """Coordinator of recorded session state and the resources the session owns."""

    def __init__(
        self,
        registry: SessionRegistry,
        mount_manager: MountManager,
        forward_manager: ForwardManager,
        reverse_forward_manager: ReverseForwardManager,
        session_root: SessionRoot,
    ) -> None:
        """Initialize lifecycle dependencies.

        All are required: a cleanup deletes the record, and what it wasn't given to release would
        then be left with nothing that names it.

        Args:
            registry: The persistent session ownership registry.
            mount_manager: The manager of the session's mounts.
            forward_manager: The manager of the session's port forwards.
            reverse_forward_manager: The manager of the session's reverse port forwards.
            session_root: The session's root on the destination host. It is removed last, once
                everything in it is released.
        """
        self.registry = registry
        self.mount_manager = mount_manager
        self.forward_manager = forward_manager
        self.reverse_forward_manager = reverse_forward_manager
        self.session_root = session_root

    def begin_creation(
        self,
        handle_id: str,
        session_type: str,
        session_data: dict[str, Any],
    ) -> None:
        """Persist a complete provisional record before external mutation.

        Args:
            handle_id: The preallocated session handle.
            session_type: The backend type that owns the runtime.
            session_data: The complete validated provisional ownership data.
        """
        self.registry.set_record(
            handle_id,
            session_data,
            session_type,
            state=SessionRecordState.CREATING,
        )

    def activate(self, handle_id: str, runtime_data: dict[str, Any]) -> None:
        """Persist runtime locators and then expose the session as active.

        Args:
            handle_id: The provisional session handle.
            runtime_data: The backend runtime data learned during creation.

        Raises:
            SessionStateError: If the session isn't registered or isn't being created.
        """
        record = self.registry.get_record(handle_id)
        if record is None:
            message = f"Session {handle_id!r} is not registered"
            raise SessionStateError(message)
        state = SessionRecordState(record["state"])
        if state is not SessionRecordState.CREATING:
            message = f"Session {handle_id!r} cannot activate from lifecycle state {state.value!r}"
            raise SessionStateError(message)

        self.registry.update_session_data(handle_id, runtime_data)
        self.registry.transition_state(handle_id, SessionRecordState.ACTIVE)

    async def rollback_creation(
        self,
        handle_id: str,
        release_runtime: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Mark an incomplete creation for cleanup and release owned resources.

        Args:
            handle_id: The provisional session handle.
            release_runtime: An optional idempotent backend cleanup callback.

        Raises:
            SessionCleanupError: If durable transition or resource cleanup fails.
            SessionStateError: If the record is already active.
        """
        if not self._begin_cleanup(handle_id, expected_state=SessionRecordState.CREATING):
            return
        await self._limited_cleanup(handle_id, release_runtime)

    async def terminate(
        self,
        handle_id: str,
        release_runtime: Callable[[], Awaitable[None]] | None,
        updates: dict[str, Any] | None = None,
    ) -> None:
        """Durably begin termination and release all session-owned resources.

        Args:
            handle_id: The active or cleanup-pending session handle.
            release_runtime: An idempotent backend cleanup callback, or `None`.
            updates: The session data that a retry needs, saved together with the state that says
                that termination began. Ignored if it began before.

        Raises:
            SessionCleanupError: If durable transition or resource cleanup fails.
            SessionStateError: If the record is still being created.
        """
        if not self._begin_cleanup(
            handle_id, expected_state=SessionRecordState.ACTIVE, updates=updates
        ):
            return
        await self._limited_cleanup(handle_id, release_runtime)

    def _begin_cleanup(
        self,
        handle_id: str,
        *,
        expected_state: SessionRecordState,
        updates: dict[str, Any] | None = None,
    ) -> bool:
        """Persist cleanup-pending state before allowing external mutation.

        Args:
            handle_id: The session handle being cleaned up.
            expected_state: The state the record must be in, unless cleanup already began.
            updates: The session data to save together with the new state.

        Returns:
            `True` if cleanup may proceed; `False` if the record is already gone.

        Raises:
            SessionStateError: If the record is in another lifecycle state.
            SessionCleanupError: If the transition can't be recorded.
        """
        record = self.registry.get_record(handle_id)
        if record is None:
            return False

        state = SessionRecordState(record["state"])
        if state is SessionRecordState.CLEANUP_PENDING:
            logger.debug("Resuming cleanup of session %r", handle_id)
            return True
        if state is not expected_state:
            message = (
                f"Session {handle_id!r} is {state.value!r}; expected "
                f"{expected_state.value!r} before cleanup"
            )
            raise SessionStateError(message)

        try:
            self.registry.transition_state(handle_id, SessionRecordState.CLEANUP_PENDING, updates)
        except Exception as exc:
            raise SessionCleanupError(
                handle_id,
                [CleanupFailure("registry", "registry", handle_id, exc)],
            ) from exc
        return True

    async def _limited_cleanup(
        self, handle_id: str, release_runtime: Callable[[], Awaitable[None]] | None
    ) -> None:
        """Run `_cleanup` with a limit on the time of each command.

        Args:
            handle_id: The session handle being cleaned up.
            release_runtime: An idempotent backend cleanup callback, or `None`.
        """
        record = self.registry.get_record(handle_id)
        stop_timeout = recorded_stop_timeout(record["data"]) if record is not None else None
        await releasing(self._cleanup(handle_id, release_runtime), stop_timeout or 0)

    async def _cleanup(
        self,
        handle_id: str,
        release_runtime: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """Attempt cleanup in ownership order and aggregate failures.

        The session root is removed only once the runtime, forwards, and mounts are all
        released: a runtime still running may write into it, and a mount still under it
        must keep its directory. If the directory that holds the root is absent, the mounts
        wait too, because their directories in the root would be taken for removed ones.

        Args:
            handle_id: The session handle being cleaned up.
            release_runtime: An idempotent backend cleanup callback, or `None`.

        Raises:
            SessionCleanupError: If any resource couldn't be released; the record is kept
                cleanup-pending so cleanup can be retried.
        """
        failures: list[CleanupFailure] = []
        if release_runtime is not None:
            try:
                await release_runtime()
            except SessionCleanupError as exc:
                failures.extend(exc.failures)
            except Exception as exc:
                failures.append(CleanupFailure("runtime", "runtime", handle_id, exc))

        owned: list[tuple[str, ForwardManager | ReverseForwardManager | MountManager]] = [
            ("forward", self.forward_manager),
            ("reverse_forward", self.reverse_forward_manager),
        ]
        try:
            await self.session_root.check_parent()
        except Exception as exc:
            locator = str(self.session_root.path)
            failures.append(CleanupFailure("session_root", "directory", locator, exc))
        else:
            owned.append(("mount", self.mount_manager))
        for kind, manager in owned:
            try:
                await manager.release_all()
            except (ForwardCleanupError, MountCleanupError) as exc:
                failures.extend(exc.failures)
            except Exception as exc:
                failures.append(CleanupFailure(kind, kind, handle_id, exc))

        if failures:
            raise SessionCleanupError(handle_id, failures)

        try:
            await self.session_root.release()
        except Exception as exc:
            locator = str(self.session_root.path)
            failures.append(CleanupFailure("session_root", "directory", locator, exc))
            raise SessionCleanupError(handle_id, failures) from exc

        try:
            self.registry.delete_record(handle_id)
        except Exception as exc:
            failures.append(CleanupFailure("registry", "registry", handle_id, exc))
            raise SessionCleanupError(handle_id, failures) from exc
        logger.info("Released session %r", handle_id)


def validate_mount_config(
    session_type: str,
    mounts: Sequence[MountSpec],
    mount_config: object,
    *,
    late_mounts: bool = False,
) -> SSHFSConfig | None:
    """Check the declared mounts and return the configuration they need.

    Args:
        session_type: The backend type the mounts belong to.
        mounts: The declared mounts, empty for a session that owns none.
        mount_config: The candidate SSHFS configuration.
        late_mounts: `True` if the session will take mounts once its runtime runs; `False`
            otherwise.

    Returns:
        The typed configuration, or `None` when there are no declared or late mounts.

    Raises:
        MountConfigurationError: If the mounts or SSHFS configuration are untyped, or two
            targets are duplicate or nested.
    """
    config: SSHFSConfig | None = None
    if mounts or late_mounts:
        if not isinstance(mount_config, SSHFSConfig):
            what = "mounts" if mounts else "late mounts"
            msg = f"Nonempty {session_type} {what} require a typed SSHFSConfig"
            raise MountConfigurationError(msg)
        config = mount_config
    MountManager.validate_specs(mounts)
    return config


def _failure_summary(failures: Sequence[CleanupFailure]) -> str:
    """Summarize cleanup failures for a log record.

    An error's text can hold a command and its output, so only its type is named.

    Args:
        failures: The records of the cleanup error.

    Returns:
        The type and locator of each resource, with the type of its error.
    """
    return ", ".join(
        f"{failure.resource_type} {failure.locator!r} ({type(failure.error).__name__})"
        for failure in failures
    )


async def _roll_back(
    lifecycle: SessionLifecycle,
    runtime: Runtime,
    handle_id: str,
    error: BaseException,
    release_runtime: Callable[[], Awaitable[None]] | None,
) -> SessionCleanupError | None:
    """Release what a failed creation acquired, logging a rollback that is incomplete.

    Args:
        lifecycle: The lifecycle of the session being created.
        runtime: The backend runtime. If it can still start, nothing is released.
        handle_id: The provisional session handle.
        error: The failure that ended the creation.
        release_runtime: An idempotent backend cleanup callback, or `None` if the runtime was never
            attempted.

    Returns:
        The cleanup failure, or `None` if everything was released.
    """
    logger.debug(
        "Creation of session %r failed with %s; rolling back", handle_id, type(error).__name__
    )
    if was_abandoned(error):
        logger.warning(
            "Creation of session %r was cancelled during a step that may still take effect; "
            "its record is kept for release_incomplete_session()",
            handle_id,
        )
        return None
    if runtime.may_still_start:
        return _keep_record(handle_id, runtime.locator, error)
    try:
        await lifecycle.rollback_creation(handle_id, release_runtime)
    except SessionCleanupError as exc:
        logger.warning(
            "Rollback of session %r is incomplete; its record is kept for "
            "release_incomplete_session(). Not released: %s",
            handle_id,
            _failure_summary(exc.failures),
        )
        return exc
    return None


def _keep_record(handle_id: str, locator: str, error: BaseException) -> SessionCleanupError:
    """Report a failed creation whose runtime can still start, so that nothing is released yet.

    Args:
        handle_id: The provisional session handle, whose record stays in the state `creating`.
        locator: The locator of the runtime.
        error: The failure that ended the creation.

    Returns:
        The cleanup failure for the caller.
    """
    logger.warning(
        "Creation of session %r failed with %s, but its runtime may still start; "
        "its record is kept for release_incomplete_session()",
        handle_id,
        type(error).__name__,
    )
    cause = (
        error if isinstance(error, Exception) else SessionSetupError("The creation was cancelled")
    )
    return SessionCleanupError(handle_id, [CleanupFailure("runtime", "runtime", locator, cause)])


async def _prepare_mounts(
    runtime: Runtime,
    manager: MountManager,
    specs: Sequence[MountSpec],
) -> list[ResolvedMount]:
    """Make the declared mounts, and the late-mount directory if the runtime takes one.

    Args:
        runtime: The backend runtime the mounts are for.
        manager: The manager making the mounts.
        specs: The declared mounts.

    Returns:
        The mounts, owned.
    """
    late = runtime.takes_late_mounts
    if specs or late:
        await runtime.check_staged_mounts()
    mounts = await manager.prepare(specs, staged=runtime.stages_mounts, late=late)
    if late:
        runtime.bind_late_mounts(manager.late_directory)
    return mounts


async def _start_reverse_forwards(
    runtime: Runtime,
    manager: ReverseForwardManager,
    specs: Sequence[ReverseForwardSpec],
) -> None:
    """Start the declared reverse forwards of a runtime that has just started.

    They start only once the runtime runs, since a container reaches its host at an
    address it learns then. Each is recorded before it starts.

    Args:
        runtime: The backend runtime, already started.
        manager: The manager of the session's reverse forwards.
        specs: The declared reverse forwards, empty for a session that owns none.
    """
    if specs:
        await manager.start(await runtime.connect_reverse_forwards(manager.resolve(specs)))


def _planned_data(
    runtime: Runtime,
    handle_id: str,
    session_root: SessionRoot,
    config: SSHFSConfig | None,
    specs: Sequence[MountSpec],
) -> dict[str, Any]:
    """Build the data of the record that exists before anything external changes.

    Args:
        runtime: The backend runtime to start.
        handle_id: The provisional session handle.
        session_root: The session's root on the destination host.
        config: The SSHFS configuration, or `None` for a session with no mounts.
        specs: The declared mounts.

    Returns:
        The session data.
    """
    data = runtime.plan(handle_id) | session_root.planned()
    if config is not None:
        mounts = (
            []
            if runtime.stages_mounts
            else [ResolvedMount(spec, spec.target_path) for spec in specs]
        )
        data |= {
            "mount_config": config.to_dict(),
            "mounts": [mount.to_dict() for mount in mounts],
        }
    return data


async def _release_attempt(runtime: Runtime, handle_id: str) -> None:
    """Release whatever runtime a failed creation may have started."""
    record = runtime.registry.get_record(handle_id)
    if record is not None:
        await runtime.release_own(handle_id, record["data"])


async def _preflight(runtime: Runtime) -> None:
    """Reject a creation that can't succeed, before anything external changes.

    Args:
        runtime: The backend runtime to start.

    Raises:
        SessionSetupError: If the backend refuses, or the chosen parent directory of the session
            root isn't safe.
    """
    step: SetupStep = "preflight"
    try:
        await runtime.preflight()
        # `/tmp` isn't checked, because its safety is up to the host and not to the caller.
        if runtime.session_root_parent is not None:
            step = "session_root"
            await check_session_root_parent(runtime.transport, runtime.session_root_parent)
    except SessionSetupError as exc:
        exc.failed_step = step
        raise


def _new_lifecycle(runtime: Runtime, handle_id: str) -> SessionLifecycle:
    """Build the managers of a new session, and the lifecycle that releases them.

    Args:
        runtime: The backend runtime to start.
        handle_id: The provisional session handle.

    Returns:
        The lifecycle, with nothing recorded yet.
    """
    transport = runtime.transport
    registry = runtime.registry
    return SessionLifecycle(
        registry,
        MountManager(transport, registry, handle_id),
        ForwardManager(runtime.host, registry, handle_id),
        ReverseForwardManager(
            runtime.host,
            registry,
            handle_id,
            check=partial(runtime.check_reverse_forward, transport),
        ),
        SessionRoot(transport, registry, handle_id, runtime.session_root(handle_id)),
    )


@dataclass(slots=True)
class _Creation:
    """The steps of one creation that change the host, and how far they got.

    Attributes:
        runtime: The backend runtime to start.
        lifecycle: The lifecycle of the session, whose provisional record exists.
        handle_id: The provisional session handle.
        step: The step that runs, which a failure is reported for, or `None` if a failure now says
            nothing about a step.
        runtime_attempted: `True` once the runtime may have been started.
    """

    runtime: Runtime
    lifecycle: SessionLifecycle
    handle_id: str
    step: SetupStep | None = None
    runtime_attempted: bool = False

    async def run(
        self,
        mounts: Sequence[MountSpec],
        forwards: Sequence[ResolvedForward],
        reverse_forwards: Sequence[ReverseForwardSpec],
    ) -> str:
        """Create the session root, take the mounts, start the runtime, and connect the forwards.

        A failure releases nothing.

        Args:
            mounts: The declared mounts.
            forwards: The forwards returned by `bind_forwards`.
            reverse_forwards: The declared reverse port forwards.

        Returns:
            The locator of the runtime, whose session is now active.
        """
        runtime = self.runtime
        lifecycle = self.lifecycle
        # A command that a cancellation stops waiting for can still take effect on the
        # destination, after a cleanup has looked for what it makes. So each of these steps
        # ends before a cancellation is raised, as each mount does.
        self.step = "session_root"
        await settled(lifecycle.session_root.create())
        self.step = "mounts"
        resolved_mounts = await _prepare_mounts(runtime, lifecycle.mount_manager, mounts)
        # A failure of the registry says nothing about the tool.
        self.step = None
        runtime.mark_acquiring(self.handle_id)
        self.runtime_attempted = True
        self.step = "runtime"
        locator = await settled(
            runtime.acquire(self.handle_id, resolved_mounts), grace=runtime.acquire_grace
        )
        self.step = "forwards"
        if forwards:
            await lifecycle.forward_manager.start(await runtime.connect_forwards(forwards))
        await _start_reverse_forwards(runtime, lifecycle.reverse_forward_manager, reverse_forwards)
        self.step = None
        lifecycle.activate(self.handle_id, runtime.activation_payload(locator))
        return locator


async def create_session(
    runtime: Runtime,
    *,
    specs: Sequence[MountSpec] = (),
    mount_config: object = None,
    forwards: Sequence[ForwardSpec] = (),
    reverse_forwards: Sequence[ReverseForwardSpec] = (),
) -> str:
    """Create one session: record it, create its root, take its mounts, then start it.

    The session root is created before anything on the destination names the handle, so no
    other user can create the root, or anything inside it, first. Every step is recorded
    before it happens, so an interrupted creation can be cleaned up from the registry alone.
    A failure rolls back whatever this attempt acquired.

    Args:
        runtime: The backend runtime to start, already configured for this session.
        specs: The declared mounts, empty for a session that owns none.
        mount_config: The typed `SSHFSConfig`, required when `specs` is non-empty or the runtime
            takes late mounts.
        forwards: The declared port forwards, empty for a session that owns none.
        reverse_forwards: The declared reverse port forwards, empty for a session that owns none.

    Returns:
        The new session's handle.

    Raises:
        ForwardConfigurationError: If two forwards ask for the same local port, or two
            reverse forwards collide.
        ForwardSetupError: If a forward can't be resolved to a local port, or has no private
            directory for its control socket.
        MountConfigurationError: If the mounts or SSHFS configuration are untyped, or two
            targets are duplicate or nested.
        SessionNameError: If the name of the session is taken.
        SessionSetupError: If preflight or any step fails; its `failed_step` names the step,
            and its `cleanup_error` holds any rollback failure.
    """
    session_type = runtime.session_type
    mounts = list(specs)
    config = validate_mount_config(
        session_type, mounts, mount_config, late_mounts=runtime.takes_late_mounts
    )
    forward_specs = list(forwards)
    ForwardManager.validate_specs(forward_specs)
    reverse_specs = list(reverse_forwards)
    ReverseForwardManager.validate_specs(reverse_specs)
    await _preflight(runtime)

    handle_id = str(uuid.uuid4())
    lifecycle = _new_lifecycle(runtime, handle_id)
    session_data = _planned_data(runtime, handle_id, lifecycle.session_root, config, mounts)

    # Local ports are chosen this early because a backend that publishes its own ports,
    # such as Docker, must know them while it creates the runtime.
    resolved_forwards = (
        lifecycle.forward_manager.resolve(forward_specs, published=runtime.publishes_ports)
        if forward_specs
        else []
    )
    resolved_forwards = runtime.bind_forwards(resolved_forwards)
    if resolved_forwards:
        session_data |= {"forwards": [forward.to_dict() for forward in resolved_forwards]}

    logger.debug("Creating %s session %r (%s)", session_type, handle_id, runtime.locator)
    lifecycle.begin_creation(handle_id, session_type, session_data)

    creation = _Creation(runtime, lifecycle, handle_id)
    try:
        locator = await creation.run(mounts, resolved_forwards, reverse_specs)
    # A cancellation too: its caller never learns the handle that names what was made. The
    # rollback is bounded by the timeout of the transport. A cancellation that meets it
    # gives it a grace to end, and then leaves the record for `release_incomplete_session()`.
    except (Exception, asyncio.CancelledError) as exc:
        release = (
            partial(_release_attempt, runtime, handle_id) if creation.runtime_attempted else None
        )
        cleanup_error = await settled(_roll_back(lifecycle, runtime, handle_id, exc, release))
        if isinstance(exc, asyncio.CancelledError):
            raise
        msg = f"Failed to create {session_type} session {runtime.locator!r}: {exc}"
        error_class = SessionNameError if isinstance(exc, SessionNameError) else SessionSetupError
        raise error_class(
            msg, handle_id=handle_id, cleanup_error=cleanup_error, failed_step=creation.step
        ) from exc
    logger.info("Created %s session %r (%s)", session_type, handle_id, locator)
    return handle_id
