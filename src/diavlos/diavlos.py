# SPDX-License-Identifier: Apache-2.0
"""Main diavlos module for managing sessions across multiple hosts."""

import logging
from collections.abc import Iterable, Sequence
from enum import StrEnum
from types import EllipsisType
from typing import Any, Literal, NamedTuple, overload

from . import automatic

# The module, because it imports `DockerSession`, and with it the Docker SDK, on first use only.
from . import session as session_package
from .concurrency import map_bounded
from .container_options import ContainerOptions
from .exceptions import RegistryDataError, SessionHostError, SessionStateError
from .forward import ForwardSpec, ReverseForwardSpec
from .mount import MountSpec, SSHFSConfig
from .registry import SessionRecordState, SessionRegistry
from .registry.schema import validate_handle_id
from .runtime import Runtime, RuntimeStatus
from .session import (
    DtachSession,
    EndedSession,
    ScreenSession,
    Session,
    SessionFactory,
    TmuxSession,
)
from .session_type import SessionType
from .tool_check import check_host
from .tools import Feature, ToolStatus
from .transport import SSHTransport, Transport
from .unrecorded import (
    UnrecordedReport,
    UnrecordedSession,
    find_unrecorded,
    terminate_unrecorded,
)

logger = logging.getLogger(__name__)


class SessionStatus(StrEnum):
    """What a registry record and its runtime together say about one session."""

    UNKNOWN = "unknown"
    """No record is stored under the handle."""

    ACTIVE = "active"
    """The record is active and its runtime is present."""

    ENDED = "ended"
    """The record is active but its runtime is gone."""

    INCOMPLETE = "incomplete"
    """The record is still being created, or its cleanup was interrupted."""

    UNUSABLE = "unusable"
    """The record can't be read, or not as a session of its own type, or its handle is unsafe."""


class ReconcileReport(NamedTuple):
    """What one sweep of the registry found and did.

    Attributes:
        active: The handles whose runtime is present.
        released: The handles whose resources were released and records deleted.
        incomplete: The handles left for `release_incomplete_session()`, untouched by this sweep.
        failed: The exception for each handle that couldn't be probed or released.
    """

    active: list[str]
    released: list[str]
    incomplete: list[str]
    failed: dict[str, Exception]


class Diavlos:
    """Main entry point for managing the sessions of one host.

    Every operation goes through the one transport. A session recorded on a host other than `host`
    or the host of an `SSHTransport` is refused with `SessionHostError`, because through the wrong
    host a running session looks ended. An application with several hosts uses one `Diavlos` for
    each; they can share a registry.

    Attributes:
        host: The host that `create_session()` uses when the caller gives none, or `None` for the
            local machine.
        transport: The transport instance (SSH or Local).
        registry: The in-memory session registry; the caller owns its serialization.
        factory: The session factory instance.
    """

    DEFAULT_RECONCILE_CONCURRENCY = 4
    """Runtimes a sweep probes at once when the caller names no limit."""

    host: str | None
    transport: Transport
    registry: SessionRegistry
    factory: SessionFactory

    def __init__(
        self,
        transport: Transport,
        factory: SessionFactory,
        registry: SessionRegistry | None = None,
        host: str | None = None,
    ) -> None:
        """Initialize the `Diavlos` instance.

        Args:
            transport: The transport instance (SSH or Local).
            factory: The session factory instance.
            registry: An optional session registry. Defaults to a new, empty in-memory
                `SessionRegistry` that isn't persisted.
            host: The host string, such as `user@address`, that `create_session()` uses when the
                caller gives none. Defaults to the host of an `SSHTransport`, and to `None`, the
                local machine, for any other transport. It must be the host that the transport
                reaches, which isn't checked.
        """
        if host is None and isinstance(transport, SSHTransport):
            # A session recorded as local would look ended to a `Diavlos` of this machine.
            host = transport.host
        self.host = host
        self.transport = transport
        self.registry = registry if registry is not None else SessionRegistry()
        self.factory = factory

    @overload
    async def create_session(
        self,
        session_type: Literal[SessionType.DOCKER, "docker"],
        *,
        image: str,
        name: str | None = ...,
        host: str | None = ...,
        mounts: Sequence[MountSpec] = ...,
        mount_config: SSHFSConfig | None = ...,
        forwards: Sequence[ForwardSpec] = ...,
        reverse_forwards: Sequence[ReverseForwardSpec] = ...,
        late_mount_root: str | None = ...,
        stop_timeout: int = ...,
        options: ContainerOptions | None = ...,
        session_root_parent: str | None = ...,
        user_data: object = ...,
    ) -> "session_package.DockerSession": ...

    @overload
    async def create_session(
        self,
        session_type: Literal[SessionType.TMUX, "tmux"],
        *,
        name: str,
        workspace: str,
        host: str | None = ...,
        mounts: Sequence[MountSpec] = ...,
        mount_config: SSHFSConfig | None = ...,
        forwards: Sequence[ForwardSpec] = ...,
        reverse_forwards: Sequence[ReverseForwardSpec] = ...,
        session_root_parent: str | None = ...,
        user_data: object = ...,
    ) -> TmuxSession: ...

    @overload
    async def create_session(
        self,
        session_type: Literal[SessionType.SCREEN, "screen"],
        *,
        name: str,
        workspace: str,
        host: str | None = ...,
        mounts: Sequence[MountSpec] = ...,
        mount_config: SSHFSConfig | None = ...,
        forwards: Sequence[ForwardSpec] = ...,
        reverse_forwards: Sequence[ReverseForwardSpec] = ...,
        user_data: object = ...,
    ) -> ScreenSession: ...

    @overload
    async def create_session(
        self,
        session_type: Literal[SessionType.DTACH, "dtach"],
        *,
        workspace: str,
        shell: str = ...,
        keep_log: bool = ...,
        host: str | None = ...,
        mounts: Sequence[MountSpec] = ...,
        mount_config: SSHFSConfig | None = ...,
        forwards: Sequence[ForwardSpec] = ...,
        reverse_forwards: Sequence[ReverseForwardSpec] = ...,
        stop_timeout: int = ...,
        session_root_parent: str | None = ...,
        enter_workspace: bool = ...,
        user_data: object = ...,
    ) -> DtachSession: ...

    @overload
    async def create_session(self, session_type: SessionType | str, **kwargs: Any) -> Session: ...

    async def create_session(self, session_type: SessionType | str, **kwargs: Any) -> Session:
        """Create a session of any type.

        Args:
            session_type: The type of session to create: a `SessionType`, or the name a custom
                backend registered with `register_session_type`.
            **kwargs: The arguments of the session class's `create()`. `host` defaults to the `host`
                of this instance. An optional `user_data` value is stored in the registry alongside
                the session.

        Returns:
            A new session instance.

        Raises:
            ForwardConfigurationError: If the forwards or reverse forwards are invalid.
            ForwardSetupError: If no local port or control socket is available for a forward.
            MountConfigurationError: If the mounts or their configuration are invalid.
            SessionHostError: If `host` isn't one this instance reaches.
            SessionSetupError: If the session can't be created. Its `cleanup_error` holds any
                rollback failure.
            ValueError: If the session type is unknown or `stop_timeout` or
                `session_root_parent` is invalid.
        """
        self._check_host(kwargs.setdefault("host", self.host))
        return await self.factory.create(session_type, self.transport, self.registry, **kwargs)

    async def create_auto_session(
        self,
        *,
        workspace: str,
        required_features: Iterable[Feature | str] = (),
        image: str | None = None,
        host: str | EllipsisType | None = ...,
        mounts: Sequence[MountSpec] = (),
        mount_config: SSHFSConfig | None = None,
        forwards: Sequence[ForwardSpec] = (),
        reverse_forwards: Sequence[ReverseForwardSpec] = (),
        session_root_parent: str | None = None,
        name: str | None = None,
        session_types: Iterable[SessionType | str] | None = None,
        user_data: object = None,
    ) -> Session:
        """Create a session without naming its type.

        The first type that works on the host is used: tmux, screen, dtach, and then each custom
        type that sets `automatic`, in the order of registration. If a tool fails to start the
        session and nothing is left of the attempt, the next type is tried. After any other
        failure, the call stops. `Session.session_type` names the picked type.

        Docker, and any custom type that isolates its sessions, takes part only if
        `required_features` has `Feature.ISOLATION`. The workspace is then a directory in the
        container, which doesn't hold the files of the host.

        Args:
            workspace: The directory the session starts in. It must exist, unless it is in one of
                the `mounts` or the session is isolated.
            required_features: The features that the session must have, as `Feature` values or their
                names.
            image: The image of the container, which Docker needs. Only with `Feature.ISOLATION`.
            host: The host string, such as `user@address`, or `None` for the local machine.
                Defaults to the `host` of this instance.
            mounts: The caller directories the session mounts.
            mount_config: The SSHFS configuration, required when `mounts` is non-empty.
            forwards: The ports of the session to make reachable on the caller's machine.
            reverse_forwards: The ports of the caller's machine to make reachable from the session.
            session_root_parent: The absolute directory on the host that holds the session root,
                or `None` for `/tmp`. A type that can't use it is passed over.
            name: The name of the tmux or screen session, or of the container. Defaults to a
                generated name. A type whose sessions have no name, such as dtach, ignores it.
            session_types: The types that may be picked, as `SessionType` values or their names.
                This doesn't change their order. Defaults to all types that take part.
            user_data: A value stored in the registry alongside the session.

        Returns:
            A new session instance.

        Raises:
            ForwardConfigurationError: If the forwards or reverse forwards are invalid.
            ForwardSetupError: If no local port or control socket is available for a forward.
            MountConfigurationError: If the mounts or their configuration are invalid.
            NoUsableToolError: If no type can start the session. Its `tools` holds the reason for
                each type.
            SessionNameError: If `name` is taken, or not valid for one of the types that
                could be picked. No other type is tried.
            SessionHostError: If `host` isn't one this instance reaches.
            SessionSetupError: If the workspace can't be entered, or the creation fails in a way
                that another tool can't repair. Its `cleanup_error` holds any rollback failure.
            TransportError: If the command that checks the host fails.
            ValueError: If `workspace`, `name`, or `session_types` is empty, `required_features` has
                an unknown feature, `session_types` names a type that takes no part, `image` is
                given without `Feature.ISOLATION`, or `session_root_parent` is invalid.
        """
        session_host = self.host if isinstance(host, EllipsisType) else host
        self._check_host(session_host)
        request = automatic.make_request(
            workspace=workspace,
            required_features=required_features,
            image=image,
            mounts=mounts,
            mount_config=mount_config,
            forwards=forwards,
            reverse_forwards=reverse_forwards,
            session_root_parent=session_root_parent,
            name=name,
        )
        return await automatic.create(
            request,
            session_types=session_types,
            transport=self.transport,
            factory=self.factory,
            host=session_host,
            user_data=user_data,
            create_session=self.create_session,
        )

    async def check_tools(self) -> list[ToolStatus]:
        """Check which session types can be used on the host of this instance.

        The shell tools are checked with one command on the host, and Docker through its daemon.
        Nothing is created or recorded. A type is left out if its class doesn't set `automatic`,
        or its runtime has no check.

        Returns:
            The status of each type, in the order that automatic creation prefers them.

        Raises:
            TransportError: If the command on the host fails.
        """
        classes = await self.factory.automatic_classes(docker=True)
        runtimes = [session_class.runtime_class for session_class in classes]

        async def check(runtime: type[Runtime] | None) -> list[ToolStatus]:
            """Check the service of one runtime, or for `None` all shell tools."""
            if runtime is None:
                return list((await check_host(self.transport, runtimes)).tools.values())
            status = await runtime.check_service(self.host)
            return [] if status is None else [status]

        found = await map_bounded(len(runtimes) + 1, check, [None, *runtimes])
        statuses = {status.session_type: status for group in found for status in group}
        return [
            statuses[runtime.session_type]
            for runtime in runtimes
            if runtime.session_type in statuses
        ]

    def list_handles(self, *, include_incomplete: bool = False) -> list[str]:
        """List session handle IDs.

        Args:
            include_incomplete: If `True`, also lists creating and cleanup-pending sessions, which
                need `release_incomplete_session()`.

        Returns:
            A list of session handle IDs.
        """
        return self.registry.list_handles(include_incomplete=include_incomplete)

    async def get_session(self, handle_id: str) -> Session | None:
        """Retrieve an existing session by its handle ID.

        Args:
            handle_id: The unique handle identifier for the session.

        Returns:
            A `Session` instance if found and its runtime is present, otherwise `None`. If the
            runtime is gone, nothing is released and the record is kept: `get_ended_session()`
            finds the jobs that are left, and `terminate_session()` or `reconcile()` releases the
            rest. A record whose handle isn't a safe path component, or whose data
            can't be used, is logged and ignored. So is a forward that can't be restored; its
            `state` is then no longer `owned`, unless its tunnel still runs.

        Raises:
            SessionHostError: If the session is on another host.
            SessionStateError: If the session is still being created or cleaned up; release it
                with `release_incomplete_session()`.
            SessionSetupError: If the runtime can't be inspected; a backend that can't answer is
                never treated as one that is gone.
            TransportError: If the command that inspects a tmux, screen, or dtach runtime fails.
            MountConfigurationError: If the recorded mounts or their configuration are malformed.
            MountRecoveryError: If a mount of a rebuilt session can't be verified or restored;
                release the session with `terminate_session()`.
            ForwardConfigurationError: If the recorded forwards or reverse forwards are
                malformed.
        """
        status = await self.session_status(handle_id)
        if status in {SessionStatus.UNKNOWN, SessionStatus.UNUSABLE, SessionStatus.ENDED}:
            return None
        record = self.registry.get_record(handle_id)
        if record is None:
            return None  # Released while its runtime was inspected.
        if status is SessionStatus.INCOMPLETE:
            msg = (
                f"Session {handle_id!r} is {record['state']!r}; release it with "
                "release_incomplete_session()"
            )
            raise SessionStateError(msg)
        try:
            return await self.factory.rebuild(
                record["type"], record["data"], self.transport, self.registry
            )
        except (ValueError, KeyError) as exc:
            # No traceback: it would show a command error that the caller is handling.
            logger.warning("Ignoring session %r that could not be rebuilt: %r", handle_id, exc)
            return None

    async def get_ended_session(self, handle_id: str) -> EndedSession | None:
        """Find what is left of a session whose runtime is gone.

        The files of its jobs stay on the session host until the session is released, and a job
        can still run. This method changes nothing.

        Args:
            handle_id: The unique handle identifier for the session.

        Returns:
            The ended session, or `None` if its status isn't `SessionStatus.ENDED`, or if its
            jobs went with its runtime, as in a Docker session.

        Raises:
            SessionHostError: If the session is on another host.
            SessionSetupError: If the runtime can't be inspected.
            TransportError: If the command that inspects a tmux, screen, or dtach runtime fails.
        """
        if await self.session_status(handle_id) is not SessionStatus.ENDED:
            return None
        record = self.registry.get_record(handle_id)
        if record is None:
            return None  # Released while its runtime was inspected.
        return await self.factory.ended_session(record, self.transport)

    async def session_status(self, handle_id: str) -> SessionStatus:
        """Report what is known about one session without changing anything.

        Unlike `get_session()`, this method distinguishes a handle with no record from one
        whose runtime is gone and one whose record can't be used.

        Args:
            handle_id: The unique handle identifier for the session.

        Returns:
            The observed status.

        Raises:
            SessionHostError: If the session is on another host.
            SessionSetupError: If the runtime can't be inspected; a backend that can't answer is
                never reported as one that is gone.
            TransportError: If the command that inspects a tmux, screen, or dtach runtime fails.
        """
        try:
            record = self.registry.get_record(handle_id)
            if record is not None:
                validate_handle_id(handle_id)
        except RegistryDataError as exc:
            logger.warning("Session record is unusable: %s", exc)
            return SessionStatus.UNUSABLE
        if not record or "type" not in record or "data" not in record:
            return SessionStatus.UNKNOWN
        self._check_record_host(record)
        if SessionRecordState(record.get("state", SessionRecordState.ACTIVE)) is not (
            SessionRecordState.ACTIVE
        ):
            return SessionStatus.INCOMPLETE
        try:
            runtime_status = await self.factory.runtime_status(record, self.transport)
        except (ValueError, KeyError) as exc:
            logger.warning("Session %r has unusable registry data: %r", handle_id, exc)
            return SessionStatus.UNUSABLE
        if runtime_status is RuntimeStatus.PRESENT:
            return SessionStatus.ACTIVE
        return SessionStatus.ENDED

    async def reconcile(
        self,
        *,
        include_incomplete: bool = False,
        max_concurrency: int | None = None,
    ) -> ReconcileReport:
        """Sweep every record, releasing the resources of sessions that are gone.

        `get_session()` never releases a session, so records whose runtime is gone
        accumulate. A sweep probes every record and cleans up the ones that no longer
        have a runtime.

        Probes run concurrently, since each is an independent round trip. The releases that
        follow run one at a time, because sequential ownership is what makes cleanup
        crash-safe. A handle that can't be probed or released is reported rather than
        aborting the sweep. A session on another host is reported too, with a
        `SessionHostError`, and kept. So is a record that the registry can't read, with a
        `RegistryDataError`.

        Incomplete records are left alone unless `include_incomplete` is set. In the registry,
        a creating record left by a crash looks the same as one for a creation in progress,
        and releasing the second would break that creation.

        Args:
            include_incomplete: If `True`, also releases records left creating or cleanup-pending.
                Safe only when no session is being created against this registry.
            max_concurrency: The maximum number of runtimes to probe at once. Defaults to
                `DEFAULT_RECONCILE_CONCURRENCY`.

        Returns:
            The report of what the sweep found and did.

        Raises:
            ValueError: If `max_concurrency` isn't positive.
        """
        if max_concurrency is not None and max_concurrency < 1:
            msg = "max_concurrency must be a positive integer"
            raise ValueError(msg)

        handle_ids = self.registry.list_handles(include_incomplete=True)
        handle_ids += self.registry.unreadable
        if not handle_ids:
            return ReconcileReport([], [], [], {})

        async def probe(handle_id: str) -> SessionStatus | Exception:
            """Return one status, or the error, so that one handle can't abort the sweep."""
            try:
                return await self.session_status(handle_id)
            except Exception as exc:
                return exc

        statuses = await map_bounded(
            max_concurrency or self.DEFAULT_RECONCILE_CONCURRENCY, probe, handle_ids
        )

        report = ReconcileReport([], [], [], {})
        stale: list[tuple[str, SessionStatus]] = []
        for handle_id, status in zip(handle_ids, statuses, strict=True):
            if isinstance(status, Exception):
                report.failed[handle_id] = status
                continue
            if status is SessionStatus.ACTIVE:
                report.active.append(handle_id)
            elif status is SessionStatus.INCOMPLETE and not include_incomplete:
                report.incomplete.append(handle_id)
            elif status is not SessionStatus.UNKNOWN:
                stale.append((handle_id, status))

        for handle_id, status in stale:
            try:
                record = self.registry.get_record(handle_id)
                if record is None:
                    continue
                logger.info("Session %r is %s; trying to release it", handle_id, status)
                await self.factory.cleanup(handle_id, record, self.transport, self.registry)
            except Exception as exc:
                report.failed[handle_id] = exc
            else:
                report.released.append(handle_id)
        return report

    async def release_incomplete_session(
        self, handle_id: str, *, kill_children: bool = True
    ) -> None:
        """Release the resources of an interrupted session and delete its record.

        Rolls back a session left in the creating state or resumes cleanup of one left
        cleanup-pending, for example after a crash. Missing handles are ignored.

        Args:
            handle_id: The unique handle identifier for the session.
            kill_children: If `True`, also kills the processes that outlive the terminal of a tmux,
                screen, or dtach session, as `Session.terminate()` does. If `False`, leaves them
                running.
                Pass `False` if every retry fails because they can't be killed.

        Raises:
            SessionHostError: If the session is on another host.
            SessionStateError: If the session is active; terminate it through
                `Session.terminate()` or `terminate_session()` instead.
            RegistryDataError: If the record can't be read, or the handle isn't a safe path
                component; nothing is released and the record is kept.
            SessionCleanupError: If any resource can't be released; the record is kept
                cleanup-pending so cleanup can be retried.
            ValueError: If `kill_children` is `False` for a Docker session.
        """
        record = self.registry.get_record(handle_id)
        if record is None:
            return
        if record["state"] == SessionRecordState.ACTIVE:
            msg = (
                f"Session {handle_id!r} is active; terminate it through Session.terminate() or "
                "Diavlos.terminate_session()"
            )
            raise SessionStateError(msg)
        self._check_record_host(record)
        await self.factory.cleanup(
            handle_id, record, self.transport, self.registry, kill_children=kill_children
        )

    async def terminate_session(self, handle_id: str, *, kill_children: bool = True) -> None:
        """Release the resources of a session in any state and delete its record.

        The session isn't rebuilt, so this method also releases one that `get_session()`
        can't return, for example because a mount can't be restored. Missing handles are
        ignored.

        Args:
            handle_id: The unique handle identifier for the session.
            kill_children: If `True`, also kills the processes that outlive the terminal of a tmux,
                screen, or dtach session, as `Session.terminate()` does. If `False`, leaves them
                running.
                Pass `False` if every retry fails because they can't be killed.

        Raises:
            RegistryDataError: If the record can't be read, or the handle isn't a safe path
                component; nothing is released and the record is kept.
            SessionCleanupError: If any resource can't be released; the record is kept
                cleanup-pending so cleanup can be retried.
            ValueError: If `kill_children` is `False` for a Docker session.
            SessionHostError: If the session is on another host.
        """
        record = self.registry.get_record(handle_id)
        if record is not None:
            self._check_record_host(record)
            await self.factory.cleanup(
                handle_id, record, self.transport, self.registry, kill_children=kill_children
            )

    async def find_unrecorded_sessions(
        self, *, session_root_parent: str | None = None
    ) -> UnrecordedReport:
        """Find the sessions on the host of this instance that the registry doesn't name.

        After a registry is lost, its sessions go on. This method finds them by what Diavlos marks:
        tmux sessions and containers with a handle, and the session roots, which also lead to dtach
        and screen sessions. It only reads.

        Another registry can hold the record of a session that this method returns, for example
        that of another agent. A `FileSessionRegistry` also doesn't know the sessions that another
        process recorded after it was built.

        Args:
            session_root_parent: A directory to search for session roots besides `/tmp`: the one
                that the sessions were created with.

        Returns:
            The sessions, and the types that couldn't be searched.

        Raises:
            SessionSetupError: If `session_root_parent` doesn't exist or isn't safe.
            TransportError: If the command that lists the session roots fails.
            ValueError: If `session_root_parent` isn't a usable absolute path.
        """
        recorded = {
            *self.registry.list_handles(include_incomplete=True),
            *self.registry.unreadable,
        }
        return await find_unrecorded(
            self.transport, self.factory, self.host, recorded, session_root_parent
        )

    async def terminate_unrecorded_session(
        self,
        handle_id: str,
        *,
        session_root_parent: str | None = None,
        kill_children: bool = True,
    ) -> UnrecordedSession:
        """End a session that the registry doesn't name, and remove its session root.

        Only the caller can know that the session is theirs, because its record can be in another
        registry. The forwards and mounts of the session aren't known, so they stay. If anything is
        mounted in the session root, the session ends, but the root stays too.

        Args:
            handle_id: The whole handle of the session.
            session_root_parent: A directory to search for the session root besides `/tmp`: the one
                that the session was created with.
            kill_children: If `True`, also kills the processes that outlive the terminal. If
                `False`, leaves them running.

        Returns:
            What was found before the session was ended. If its `session_root` is `None`, no root
            was found, and one in another directory stays.

        Raises:
            RegistryDataError: If the handle isn't a safe path component, or the registry has a
                record for it that can't be read.
            SessionCleanupError: If the runtime or the root can't be released. No record is made,
                so call this method again to retry.
            SessionSetupError: If `session_root_parent` doesn't exist or isn't safe.
            SessionStateError: If the registry has a record of the session, the host has no such
                session, or it can't be ended safely.
            TransportError: If the command that lists the session roots fails.
            ValueError: If `session_root_parent` is invalid, or `kill_children` is `False` for a
                Docker session.
        """
        if self.registry.get_record(handle_id) is not None:
            msg = f"Session {handle_id!r} has a record; end it with terminate_session()"
            raise SessionStateError(msg)
        return await terminate_unrecorded(
            handle_id,
            self.transport,
            self.factory,
            self.host,
            session_root_parent,
            kill_children=kill_children,
        )

    def _check_record_host(self, record: dict[str, Any]) -> None:
        """Check that a recorded session is on a host this instance reaches.

        A record without a host is malformed, and is left for the caller to find unusable.

        Args:
            record: The registry record.

        Raises:
            SessionHostError: If the session is on another host.
        """
        self._check_host(record["data"].get("host", self.host))

    def _check_host(self, host: str | None) -> None:
        """Check that a host is one this instance reaches.

        Args:
            host: The host string, such as `user@address`, or `None` for the local machine.

        Raises:
            SessionHostError: If it is another host.
        """
        reached = [self.host]
        if isinstance(self.transport, SSHTransport):
            reached.append(self.transport.host)
        if host not in reached:
            msg = (
                f"The session is on {host or 'the local machine'!r}, but this Diavlos reaches "
                f"{reached[-1] or 'the local machine'!r}"
            )
            raise SessionHostError(msg)
