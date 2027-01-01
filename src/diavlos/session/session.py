# SPDX-License-Identifier: Apache-2.0
"""The base class of all sessions."""

import logging
import os
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from functools import partial
from pathlib import PurePosixPath
from types import TracebackType
from typing import Any, ClassVar, Self

from diavlos.automatic_request import AutomaticRequest
from diavlos.command import CommandResult, validate_command_scope
from diavlos.concurrency import SETTLE_SECONDS, call_in_thread, map_bounded, settled
from diavlos.exceptions import (
    BatchSyncError,
    ForwardSetupError,
    SessionExecutionError,
    SessionStateError,
    SessionTimeoutError,
    SyncFailure,
)
from diavlos.forward.manager import ForwardManager
from diavlos.forward.models import (
    ForwardSpec,
    ResolvedForward,
    ResolvedReverseForward,
    ReverseForwardSpec,
)
from diavlos.forward.reverse import ReverseForwardManager
from diavlos.manifest import SyncMapping, resolve_manifest
from diavlos.mount.manager import MountManager
from diavlos.mount.models import MountSpec, ResolvedMount, SSHFSConfig
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.registry.resource_lock import ResourceLock
from diavlos.registry.resources import OwnedResource, ResourceState
from diavlos.registry.schema import validate_handle_id
from diavlos.runtime.process_sessions import (
    PROCESS_SESSIONS_FIELD,
    ProcessSessions,
    processes_to_kill,
)
from diavlos.runtime.runtime import Runtime, RuntimeStatus, recorded_stop_timeout
from diavlos.session.job import Job, JobHost, find_job, find_jobs
from diavlos.session.job_files import write_job_command
from diavlos.session.lifecycle import SessionLifecycle
from diavlos.session_root import (
    SESSION_ROOT_FIELD,
    SessionRoot,
    recorded_session_root,
    session_root_path,
)
from diavlos.transport import Transport
from diavlos.transport.releasing import releasing

logger = logging.getLogger(__name__)

JOB_LAUNCH_GRACE_SECONDS = SETTLE_SECONDS
"""Seconds that a cancelled `start_job()` still waits for the session to take the job.

Module scope because the tests patch it to cancel a launch at once.
"""


class Session(ABC):
    """Abstract base class for all sessions.

    Attributes:
        registry_schema: The TypedDict describing the data the session stores in the registry.
        automatic: `True` if the type takes part in the check of tools and in automatic creation;
            `False` otherwise. Only the value that a class sets itself counts, so a registered
            subclass of such a class has to set it again. The class also defines
            `automatic_options()`, unless it inherits one that fits.
        handle_id: The unique handle identifier for the session.
        host: The host string the session runs on, or `None` for the local machine.
        registry: The registry holding the session's record.
        transport: The transport for shell and file operations.
        session_root: The private directory on the session host that holds the working files.
    """

    DEFAULT_SYNC_WORKERS: ClassVar[int] = 4
    """Transfers a manifest sync runs at once when the caller names no limit."""

    DEFAULT_CAPTURE_LINES: ClassVar[int] = 200
    """Trailing lines `capture_output()` returns when the caller names no limit."""

    DEFAULT_INTERRUPT_TIMEOUT: ClassVar[float] = 10
    """Seconds that `interrupt()` gives the shell when the caller names no limit."""

    registry_schema: ClassVar[type]
    runtime_class: ClassVar[type[Runtime]]
    automatic: ClassVar[bool] = False
    _HOME_COMMAND: ClassVar[str] = 'printf %s "${HOME-}"'
    handle_id: str
    host: str | None
    registry: SessionRegistry
    transport: Transport
    session_root: PurePosixPath

    def __init__(
        self,
        transport: Transport,
        *,
        handle_id: str,
        host: str | None,
        registry: SessionRegistry,
        mount_manager: MountManager | None = None,
        forward_manager: ForwardManager | None = None,
        reverse_forward_manager: ReverseForwardManager | None = None,
    ) -> None:
        """Initialize the session with transport and the managers of what it owns.

        Args:
            transport: The command and file-transfer backend for the session.
            handle_id: The unique handle identifier for the session.
            host: The host string, such as `user@address`, or `None` for local.
            registry: The session registry instance for persistence.
            mount_manager: The manager of the session's mounts. Defaults to one built from the
                session's transport, registry, and handle.
            forward_manager: The manager of the session's port forwards. Defaults to one built from
                the session's host, registry, and handle.
            reverse_forward_manager: The manager of the session's reverse port forwards. Defaults to
                one built from the session's host, registry, and handle. Its `check` is replaced
                with the session's own, since only the session knows where its host is reached.

        Raises:
            RegistryDataError: If the handle isn't a safe path component.
            SessionSetupError: If the record of the session names no usable session root.
        """
        self.transport = transport
        self.handle_id = validate_handle_id(handle_id)
        self.host = host
        self.registry = registry
        # Kept, because `terminate()` also has to find the root when the record is gone.
        record = registry.get_session(self.handle_id)
        self.session_root = (
            session_root_path(self.handle_id)
            if record is None
            else recorded_session_root(record["data"], self.handle_id)
        )
        self._remote_home: str | None = None
        self._mount_manager = (
            mount_manager
            if mount_manager is not None
            else MountManager(transport, registry, self.handle_id)
        )
        self._forward_manager = (
            forward_manager
            if forward_manager is not None
            else ForwardManager(host, registry, self.handle_id)
        )
        if reverse_forward_manager is None:
            reverse_forward_manager = ReverseForwardManager(host, registry, self.handle_id)
        reverse_forward_manager.check = self._check_reverse_forward
        self._reverse_forward_manager = reverse_forward_manager

    @classmethod
    @abstractmethod
    async def from_registry_data(
        cls, data: dict[str, Any], transport: Transport, registry: SessionRegistry
    ) -> Self:
        """Reconstruct a session instance from registry data.

        Args:
            data: The raw data from the session registry.
            transport: The transport instance to use for the session.
            registry: The session registry instance.

        Returns:
            A reconstructed session instance.
        """

    @classmethod
    @abstractmethod
    async def create(
        cls,
        transport: Transport,
        registry: SessionRegistry,
        *args: Any,
        **kwargs: Any,
    ) -> Self:
        """Create a new session instance and initialize the remote environment.

        Subclasses declare their configuration as explicit keyword-only parameters.

        Args:
            transport: The transport instance to use for session initialization.
            registry: The session registry instance for storing metadata.
            *args: The implementation-specific configuration for the session.
            **kwargs: The implementation-specific configuration for the session.

        Returns:
            A newly created and initialized session instance.
        """

    @classmethod
    def automatic_options(cls, request: AutomaticRequest) -> dict[str, Any]:
        """Map the arguments of an automatic creation to those of `create()`.

        A type that sets `automatic` defines this method. It is called before anything is created,
        and must not reach the host. Refuse what the type can't take, rather than ignore it.

        Args:
            request: The arguments of the automatic creation.

        Returns:
            The keyword arguments of `create()`, except `host`, which is always passed.

        Raises:
            ValueError: If the type can't take an argument. It is then passed over, with the message
                as the reason. A `DiavlosError` has the same effect.
            NotImplementedError: If the type doesn't define the method.
        """
        msg = f"{cls.__name__} sets automatic but does not define automatic_options()"
        raise NotImplementedError(msg)

    @abstractmethod
    async def run_cmd(self, command: str) -> str:
        """Run a command in the session.

        Docker runs the command synchronously and returns its output. Backends
        that only send it to a detached shell, such as tmux, screen, and dtach,
        return a confirmation string instead.

        Args:
            command: The command string to execute.

        Returns:
            The standard output and standard error of the command, combined, or a confirmation
            that it was sent.

        Raises:
            SessionExecutionError: If a backend that runs the command synchronously can't run it, or
                if the command exits non-zero.
            TransportError: If the command can't be sent to a detached shell.
        """

    @abstractmethod
    async def exec_cmd(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        max_output_bytes: int | None = None,
    ) -> CommandResult:
        """Run a command to completion and report how it ended.

        Unlike `run_cmd()`, this method behaves the same on every backend. The command runs
        through a shell in the session, and its exit code and output are reported rather than
        interpreted. A non-zero exit isn't an error; call `CommandResult.check()` to treat
        it as one.

        `cwd` and `env` apply to this command only. On tmux, screen, and dtach, a command
        given either runs in a subshell, so nothing it changes in its shell outlives it. Without
        them, it runs in the session's own shell.

        Args:
            command: The command string to run.
            cwd: The absolute path of the directory to run the command in. If it can't be entered,
                the command doesn't run, and the result has a non-zero exit code.
            env: The environment variables to set for the command, over those of the session. Don't
                put secrets in it: on tmux, screen, and dtach, other users of the host can see the
                values.
            timeout: The number of seconds to wait for the command to finish, or `None` to wait
                indefinitely.
            max_output_bytes: The most bytes of each output stream to return, or `None` for all. Of
                a longer one, the result has the end, and its full size.

        Returns:
            The command's exit code and captured output.

        Raises:
            ValueError: If `cwd` isn't absolute, `env` has an invalid variable name, or
                `max_output_bytes` is negative.
            SessionTimeoutError: If the command doesn't finish before `timeout` elapses. The command
                itself keeps running.
            SessionExecutionError: If the session can't report the command's outcome.
        """

    async def start_job(
        self, command: str, *, cwd: str | None = None, env: Mapping[str, str] | None = None
    ) -> Job:
        """Start a command in the background, which runs on after this process exits.

        The job keeps its output and its exit code in the session. Save `Job.id`, and pass it to
        `get_job()` to find the job again, also from another process.

        On tmux, screen, and dtach, the job starts with the directory and the exported variables of
        the session's shell, and changes neither. If the shell runs a foreground command, the job
        starts once that command ends.

        Args:
            command: The command string to run. Its standard input is empty.
            cwd: The absolute path of the directory to run the command in. If it can't be entered,
                the command doesn't run, and the job has a non-zero exit code.
            env: The environment variables to set for the command, over those of the session. Don't
                put secrets in it: on tmux, screen, and dtach, other users of the host can see the
                values.

        Returns:
            The job.

        Raises:
            ValueError: If `cwd` isn't absolute, or `env` has an invalid variable name.
            SessionStateError: If the session isn't active, for example because it was terminated.
            SessionExecutionError: If the backend has no jobs, a Docker session can't start one, or
                a tmux, screen, or dtach session ends before it takes the job.
            TransportError: If the job can't be written, or handed to the session's shell.
        """
        validate_command_scope(cwd, env)
        host = self._job_host()
        job = Job(host, uuid.uuid4().hex, command)
        async with self._while_active():
            try:
                # Ended before a cancellation frees the session, as in `spool.py`.
                await settled(host.run(write_job_command(job.paths, command, cwd, env)))
            except BaseException:
                # The files can exist even if the write failed, for example if SSH disconnected.
                await self._abandon_job(job)
                raise
        try:
            # Outside the context, because a write to a dtach FIFO can block.
            await settled(host.launch(job.paths), grace=JOB_LAUNCH_GRACE_SECONDS)
        except BaseException:
            await self._abandon_job(job)
            raise
        logger.info("Session %r: started job %s", self.handle_id, job.id)
        return job

    async def get_job(self, job_id: str) -> Job | None:
        """Find a job of this session, which any process can have started.

        Args:
            job_id: The ID of the job.

        Returns:
            The job, or `None` if the session has no such job.

        Raises:
            ValueError: If the ID isn't valid.
            SessionExecutionError: If the backend has no jobs, or a Docker session can't read them.
            TransportError: If the session host can't be reached.
        """
        return await find_job(self._job_host(), job_id)

    async def list_jobs(self) -> list[Job]:
        """Return the jobs of this session, oldest first.

        Returns:
            The jobs that weren't removed.

        Raises:
            SessionExecutionError: If the backend has no jobs, or a Docker session can't read them.
            TransportError: If the session host can't be reached.
        """
        return await find_jobs(self._job_host())

    async def interrupt(
        self,
        *,
        timeout: float = DEFAULT_INTERRUPT_TIMEOUT,  # noqa: ARG002
    ) -> None:
        """Stop the command that keeps the session's shell busy, as Ctrl+C does.

        Use it if `exec_cmd()` timed out and its command still runs, because the next command
        waits for the shell. Running jobs go on. The call returns once the shell is free.

        Only a backend whose commands share one shell can do this. In a Docker session, commands
        don't wait for each other.

        Args:
            timeout: The number of seconds to wait for the shell to become free.

        Raises:
            SessionTimeoutError: If the shell is still busy when `timeout` elapses, for example
                because the command ignores the signal.
            SessionExecutionError: If the backend has no shared shell, or the session ended.
            SessionStateError: If the session isn't active.
            TransportError: If the session host can't be reached.
        """
        msg = f"The commands of this {type(self).__name__} share no shell that can be interrupted"
        raise SessionExecutionError(msg)

    @abstractmethod
    async def capture_output(self, *, lines: int = DEFAULT_CAPTURE_LINES) -> str:
        """Return what the session has written out, most recent last.

        The result is the session's own scrollback, not the output of any one command. To get
        the output of one command, use `exec_cmd()`.

        Args:
            lines: The maximum number of trailing lines to return. A tmux session returns the lines
                of its visible pane in addition to these.

        Returns:
            The captured output.

        Raises:
            ValueError: If `lines` isn't positive.
            SessionExecutionError: If the session keeps no output to capture, or a Docker or dtach
                session can't read it.
            TransportError: If a tmux session can't read its pane.
        """

    @abstractmethod
    async def interactive_shell(self) -> None:
        """Open an interactive shell in the session."""

    async def sync_local_to_remote(
        self, local_path: str | os.PathLike[str], remote_path: str
    ) -> None:
        """Copy a local file or directory to the session.

        Args:
            local_path: The path to the local file or directory.
            remote_path: The target path on the session.

        Raises:
            TransportError: If the transfer fails.
        """
        await self.transport.push(local_path, remote_path)

    async def sync_remote_to_local(
        self, remote_path: str, local_path: str | os.PathLike[str]
    ) -> None:
        """Copy a file or directory from the session to the local machine.

        Args:
            remote_path: The path to the remote file or directory.
            local_path: The target path on the local machine.

        Raises:
            TransportError: If the transfer fails.
        """
        await self.transport.pull(remote_path, local_path)

    @property
    def session_type(self) -> str:
        """The name of the session's type.

        Returns:
            The name, such as `tmux`.
        """
        return str(self.runtime_class.session_type)

    @property
    def forwards(self) -> list[ResolvedForward]:
        """The port forwards this session owns, naming the local port of each.

        Read from the session record on each access, so it reflects changes made through
        any object built for this session, and is empty once the session is terminated.

        Returns:
            The resolved forwards.

        Raises:
            ForwardConfigurationError: If the recorded forwards are malformed.
        """
        return self._forward_manager.items

    async def reconcile_forwards(self) -> None:
        """Restart any forward of this session whose tunnel is gone or whose endpoint has moved.

        Raises:
            ForwardConfigurationError: If the recorded forwards are malformed.
            ForwardSetupError: If a forward can't be restarted. The others are restarted first.
            SessionStateError: If the session isn't active.
        """
        async with self._while_active():
            await self._forward_manager.reconcile(await self._forward_retarget())

    @property
    def reverse_forwards(self) -> list[ResolvedReverseForward]:
        """The reverse port forwards this session owns, naming where the session reaches each.

        Read from the session record on each access, so it reflects changes made through
        any object built for this session, and is empty once the session is terminated.

        Returns:
            The resolved reverse forwards.

        Raises:
            ForwardConfigurationError: If the recorded reverse forwards are malformed.
        """
        return self._reverse_forward_manager.items

    async def reconcile_reverse_forwards(self) -> None:
        """Restart any reverse forward of this session whose tunnel is gone or has moved.

        Raises:
            ForwardConfigurationError: If the recorded reverse forwards are malformed.
            ForwardSetupError: If a reverse forward can't be restarted. The others are restarted
                first.
            SessionStateError: If the session isn't active.
        """
        async with self._while_active():
            await self._reverse_forward_manager.reconcile(await self._reverse_forward_retarget())

    async def reconcile_mounts(self) -> None:
        """Verify or restore every resolved mount owned by this session.

        Raises:
            MountConfigurationError: If the recorded mounts or their configuration are
                malformed.
            MountRecoveryError: If a mount can't be inspected or safely restored, or its path holds
                a mount Diavlos didn't make.
            SessionStateError: If the session isn't active.
        """
        async with self._while_active():
            await self._mount_manager.reconcile()

    @property
    def mounts(self) -> list[ResolvedMount]:
        """The mounts this session owns, naming the destination path of each.

        Read from the session record on each access, so it reflects changes made through
        any object built for this session, and is empty once the session is terminated.

        Returns:
            The resolved mounts.

        Raises:
            MountConfigurationError: If the recorded mounts are malformed.
        """
        return self._mount_manager.items

    async def add_forwards(self, specs: Sequence[ForwardSpec]) -> list[ResolvedForward]:
        """Start more port forwards while the session runs.

        Each forward is recorded before it starts, like one declared at creation, and is
        released with the session.

        Args:
            specs: The forwards to add.

        Returns:
            The new forwards, naming the local port of each.

        Raises:
            ForwardConfigurationError: If a local port is asked for twice, or is already
                forwarded by this session, or a session on the local machine is asked for a
                forward that needs a tunnel.
            ForwardSetupError: If a forward can't be started; the ones this call started are closed
                first.
            SessionStateError: If the session isn't active.
        """
        async with self._resources_lock:
            self._require_active()
            manager = self._forward_manager
            published = self.runtime_class.publishes_ports
            resolved = manager.resolve(specs, published=published)
            return await manager.start(await self._bind_late_forwards(resolved))

    async def remove_forward(self, local_port: int) -> None:
        """Close one port forward while the session runs.

        Args:
            local_port: The local port the forward is offered on.

        Raises:
            ForwardConfigurationError: If no forward is offered on `local_port`, or the backend
                can't take it back while it runs.
            ForwardCleanupError: If the forward couldn't be closed; it stays owned.
            SessionStateError: If the session isn't active.
        """
        async with self._resources_lock:
            self._require_active()
            forward = next((f for f in self.forwards if f.local_port == local_port), None)
            if forward is not None:
                self._require_removable_forward(forward)
            # Raises for a port this session doesn't forward.
            await self._forward_manager.remove(local_port)

    async def add_reverse_forwards(
        self, specs: Sequence[ReverseForwardSpec]
    ) -> list[ResolvedReverseForward]:
        """Make more ports of the caller's machine reachable from the running session.

        Each reverse forward is recorded before it starts, like one declared at creation,
        and is released with the session.

        Args:
            specs: The reverse forwards to add.

        Returns:
            The new reverse forwards, naming where the session reaches each.

        Raises:
            ForwardConfigurationError: If a local or remote port is asked for twice, or
                one is already taken by this session.
            ForwardSetupError: If a reverse forward can't be started; the ones this call started are
                closed first.
            SessionStateError: If the session isn't active.
        """
        async with self._resources_lock:
            self._require_active()
            manager = self._reverse_forward_manager
            return await manager.start(
                await self._bind_late_reverse_forwards(manager.resolve(specs))
            )

    async def remove_reverse_forward(self, local_port: int) -> None:
        """Close one reverse port forward while the session runs.

        Args:
            local_port: The port of the caller's machine the reverse forward reaches.

        Raises:
            ForwardConfigurationError: If no reverse forward reaches `local_port`.
            ForwardCleanupError: If the reverse forward couldn't be closed; it stays owned.
            SessionStateError: If the session isn't active.
        """
        async with self._resources_lock:
            self._require_active()
            await self._reverse_forward_manager.remove(local_port)

    async def add_mounts(
        self, specs: Sequence[MountSpec], mount_config: SSHFSConfig | None = None
    ) -> list[ResolvedMount]:
        """Mount more caller directories while the session runs.

        Each mount is recorded before it is made, like one declared at creation, and is
        released with the session.

        Args:
            specs: The mounts to add.
            mount_config: The SSHFS configuration, required only if the session has none yet. A
                session mounts everything with one configuration, so a different one is rejected.

        Returns:
            The new mounts.

        Raises:
            MountConfigurationError: If a target duplicates or nests with another, or the
                configuration is missing or differs from the session's.
            MountSetupError: If a mount can't be made; the ones this call made are released first.
            SessionStateError: If the session isn't active.
        """
        async with self._resources_lock:
            self._require_active()
            return await self._mount_manager.add(
                specs, mount_config, resolve=self._resolve_late_mounts
            )

    async def remove_mount(self, target_path: str) -> None:
        """Unmount one mount while the session runs.

        Args:
            target_path: The declared target of the mount.

        Raises:
            MountConfigurationError: If no mount has that target, or the backend can't take it back
                while it runs.
            MountCleanupError: If the mount couldn't be released; it stays owned.
            SessionStateError: If the session isn't active.
        """
        async with self._resources_lock:
            self._require_active()
            self._require_removable_mount(target_path)
            await self._mount_manager.remove(target_path)

    async def runtime_status(self) -> RuntimeStatus:
        """Inspect this session's runtime without changing it.

        Returns:
            The observed runtime status.

        Raises:
            SessionSetupError: If the runtime can't be inspected.
            TransportError: If the command that inspects a tmux, screen, or dtach runtime fails.
        """
        return await self.record_runtime_status(self._locating_data(), self.transport)

    @abstractmethod
    def runtime_data(self) -> dict[str, Any]:
        """Return the locators naming this session's runtime.

        `runtime_status()` inspects the runtime these locators name. `terminate()` uses them
        to release the runtime when the registry record is already gone.

        Returns:
            The session data naming the runtime.
        """

    async def terminate(self, *, kill_children: bool = True) -> None:
        """Release this session's runtime, owned resources, and session root crash-safely.

        If the registry holds no record of the session, only the runtime and the session root
        are released, and an error from either release propagates unchanged.

        Args:
            kill_children: If `True`, also kills the processes that outlive the terminal of a tmux,
                screen, or dtach session, such as one started with `nohup`. If `False`, leaves
                them running. A process that started a session of its own, for example with
                `setsid`, can't be found and keeps running. If the release fails or is cancelled, a
                retry kills those that are left, unless it passes `False`. A Docker session rejects
                `False`.

        Raises:
            SessionCleanupError: If any resource can't be released; the record is kept
                cleanup-pending so `terminate()` can be retried.
            SessionStateError: If the session is still being created.
        """
        logger.debug("Terminating session %r", self.handle_id)
        async with self._resources_lock:
            record = self.registry.get_session(self.handle_id)
            data = self._locating_data() if record is None else record["data"]

            release_runtime = partial(
                self._release_with_children,
                self.handle_id,
                data,
                self.transport,
                self.registry,
                partial(self._release_runtime, data),
                kill_children=kill_children,
            )

            if record is None:
                # No record to transition or delete, but the runtime and root may still exist.
                logger.debug(
                    "Session %r has no record; releasing only its runtime and root", self.handle_id
                )
                await releasing(release_runtime(), recorded_stop_timeout(data) or 0)
                await releasing(self._owned_root().release())
                return
            await self._terminate_owned_resources(
                release_runtime, processes_to_kill() if kill_children else None
            )

    @classmethod
    async def _release_with_children(
        cls,
        handle_id: str,
        data: dict[str, Any],
        transport: Transport,
        registry: SessionRegistry,
        release_runtime: Callable[[], Awaitable[None]],
        *,
        kill_children: bool = True,
    ) -> None:
        """Release a runtime, then kill the processes that outlived it unless they are kept.

        The record names the processes before the runtime is released, so that a retry can
        find them. Before they are known it already says, with `processes_to_kill()`, that they are
        to be killed, because a retry from the record alone doesn't know what was asked for.

        Args:
            handle_id: The handle of the session.
            data: The session data naming the runtime.
            transport: The transport used to find and kill the processes.
            registry: The registry that may hold a record of the session.
            release_runtime: A callback releasing the runtime.
            kill_children: `True` to kill the processes; `False` to leave them running, also on a
                retry.
        """
        if not kill_children:
            cls._record_process_sessions(registry, handle_id, None)
            await release_runtime()
            return
        record = registry.get_session(handle_id)
        raw = (data if record is None else record["data"]).get(PROCESS_SESSIONS_FIELD)
        recorded = ProcessSessions() if raw is None else ProcessSessions.from_record(raw)
        if raw is None:
            # A retry of a release that was to leave them running.
            cls._record_process_sessions(registry, handle_id, recorded)
        sessions = await cls.runtime_class.process_sessions(data, transport)
        # A shell that has ended leads to nothing, even if another one of its runtime still runs.
        jobs = await cls._find_job_sessions(data, transport)
        sessions = list(dict.fromkeys([*sessions, *jobs]))
        sessions += await cls.runtime_class.left_process_sessions(
            data, transport, recorded, sessions
        )
        if sessions:
            seen = await ProcessSessions.seen_now(transport, sessions)
            cls._record_process_sessions(registry, handle_id, seen)
        stop_timeout = recorded_stop_timeout(data)

        async def release() -> None:
            """Release the runtime, then kill what is left in its process sessions."""
            await release_runtime()
            if sessions:
                logger.debug("Session %r: killing any processes that outlived it", handle_id)
                await cls.runtime_class.kill_process_sessions(transport, sessions, stop_timeout)
                cls._record_process_sessions(registry, handle_id, ProcessSessions())

        # One step, so that a cancelled release seldom leaves processes to a retry. The
        # runtime and the processes can each use up the stop timeout.
        await settled(release(), grace=SETTLE_SECONDS + 2 * (stop_timeout or 0))

    @classmethod
    async def _find_job_sessions(
        cls,
        data: dict[str, Any],  # noqa: ARG003
        transport: Transport,  # noqa: ARG003
    ) -> list[int]:
        """Return the IDs of the POSIX sessions in which jobs still run; none by default.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the session host.
        """
        return []

    @staticmethod
    def _record_process_sessions(
        registry: SessionRegistry, handle_id: str, sessions: ProcessSessions | None
    ) -> None:
        """Record the processes a release has to kill, if the session has a record.

        Args:
            registry: The registry that may hold a record of the session.
            handle_id: The handle of the session.
            sessions: The processes, or `None` if they are to be left running.
        """
        record = registry.get_session(handle_id)
        value = None if sessions is None else sessions.to_dict()
        if record is not None and record["data"].get(PROCESS_SESSIONS_FIELD) != value:
            registry.update_session_data(handle_id, {PROCESS_SESSIONS_FIELD: value})

    def _locating_data(self) -> dict[str, Any]:
        """Return what locates the runtime and the session root when the record is gone."""
        root = OwnedResource(str(self.session_root), ResourceState.OWNED)
        return self.runtime_data() | {SESSION_ROOT_FIELD: root.to_dict("path")}

    def _owned_root(self) -> SessionRoot:
        """Return the session root of this session, to release it."""
        return SessionRoot(self.transport, self.registry, self.handle_id, self.session_root)

    async def _release_runtime(self, data: dict[str, Any]) -> None:
        """Release this session's runtime, reusing any connection it already holds.

        Args:
            data: The session data from the registry record, or from `_locating_data()` when
                the record is gone.
        """
        await self.runtime_class.release(self.transport, self.registry, self.handle_id, data)

    @classmethod
    async def record_runtime_status(
        cls, data: dict[str, Any], transport: Transport
    ) -> RuntimeStatus:
        """Inspect the runtime described by registry data without rebuilding the session.

        Args:
            data: The session data from the registry record.
            transport: The transport used to inspect the runtime.

        Returns:
            The observed runtime status.
        """
        return await cls.runtime_class.status(data, transport)

    @classmethod
    def record_job_host(cls, data: dict[str, Any], transport: Transport) -> JobHost | None:  # noqa: ARG003
        """Return access to the jobs of a session whose runtime is gone.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the session host.

        Returns:
            The access, or `None` if the jobs of this backend go with its runtime.
        """
        return None

    @classmethod
    async def cleanup_record(
        cls,
        handle_id: str,
        record: dict[str, Any],
        transport: Transport,
        registry: SessionRegistry,
        *,
        kill_children: bool = True,
    ) -> None:
        """Release everything a registry record owns, then delete the record.

        A creating record is rolled back, an active one is terminated together with the
        processes that outlive its runtime, and a cleanup-pending one resumes cleanup. Mounts
        are released without being reconciled first. The release holds the session's resource
        lock, as `terminate()` does, so no task can create a resource or working directory
        while it runs.

        Args:
            handle_id: The handle of the record.
            record: The registry record.
            transport: The transport used to release resources.
            registry: The registry holding the record.
            kill_children: If `True`, also kills the processes that outlive the runtime, unless an
                earlier release was to leave them running. If `False`, leaves them running, and also
                gives up those that an earlier release couldn't kill.

        Raises:
            SessionCleanupError: If any resource can't be released; the record is kept
                cleanup-pending so cleanup can be retried.
        """
        async with registry.resource_lock(handle_id):
            # Another task may have changed or released the session since the caller read it.
            record = registry.get_session(handle_id) or record
            data = record["data"]
            lifecycle = SessionLifecycle(
                registry,
                MountManager(transport, registry, handle_id),
                ForwardManager(data.get("host"), registry, handle_id),
                ReverseForwardManager(data.get("host"), registry, handle_id),
                SessionRoot(transport, registry, handle_id),
            )

            release_runtime = partial(
                cls.runtime_class.release, transport, registry, handle_id, data
            )
            if record["state"] == SessionRecordState.CREATING:
                await lifecycle.rollback_creation(handle_id, release_runtime)
                return
            if (
                record["state"] == SessionRecordState.CLEANUP_PENDING
                and data.get(PROCESS_SESSIONS_FIELD) is None
            ):
                # The caller chose to keep child processes, or a creation was rolled back.
                kill_children = False
            await lifecycle.terminate(
                handle_id,
                partial(
                    cls._release_with_children,
                    handle_id,
                    data,
                    transport,
                    registry,
                    release_runtime,
                    kill_children=kill_children,
                ),
                processes_to_kill() if kill_children else None,
            )

    async def sync_from_manifest(
        self,
        manifest_path: str | os.PathLike[str],
        base_path: str | os.PathLike[str] | None = None,
        *,
        max_workers: int | None = None,
    ) -> None:
        """Copy the files a JSON manifest lists to the session.

        Transfers run concurrently, since each one is an independent copy that spends its
        time waiting on the network. Manifest order therefore doesn't decide which
        transfer lands last: entries that overwrite one another, such as a file copied
        over a directory copied earlier, need `max_workers=1` to resolve predictably.
        Failures are reported in manifest order.

        A subclass that overrides `sync_local_to_remote` must make it safe to run several
        calls at once.

        Args:
            manifest_path: The path to the JSON manifest file.
            base_path: The base directory for relative source paths. Defaults to the directory of
                the manifest.
            max_workers: The maximum number of transfers to run at once. Defaults to
                `DEFAULT_SYNC_WORKERS`; pass 1 to transfer serially, in manifest order.

        Raises:
            ValueError: If `max_workers` isn't positive, or the manifest can't be read or is
                malformed.
            BatchSyncError: If one or more transfers fail.
        """
        if max_workers is not None and max_workers < 1:
            msg = "max_workers must be a positive integer"
            raise ValueError(msg)

        context = await self.get_context()
        resolved_mappings = await call_in_thread(
            partial(resolve_manifest, manifest_path, base_path, context)
        )
        if not resolved_mappings:
            return

        logger.debug(
            "Session %r: copying %d manifest entries", self.handle_id, len(resolved_mappings)
        )
        workers = max_workers or self.DEFAULT_SYNC_WORKERS

        async def transfer(mapping: SyncMapping) -> SyncFailure | None:
            """Copy one entry, returning its failure rather than raising it."""
            try:
                await self.sync_local_to_remote(mapping.src, mapping.dest)
            except Exception as e:
                return SyncFailure(mapping, e)
            return None

        outcomes = await map_bounded(workers, transfer, resolved_mappings)
        errors = [outcome for outcome in outcomes if outcome is not None]

        if errors:
            msg = f"{len(errors)} transfers failed during batch sync"
            raise BatchSyncError(msg, errors)

    async def get_context(self) -> dict[str, str]:
        """Return the session-specific variables substituted into manifest paths.

        If the session has no home directory, a warning is logged and `home` is `/root`.

        Returns:
            The mapping of variable names, such as `handle_id` and `home`, to values.

        Raises:
            DiavlosError: If the home directory can't be looked up, for example because the
                connection was lost, or if its path can't be decoded.
        """
        context = self._context_vars()

        if self._remote_home is None:
            # A failed lookup raises: a guess would send the caller's files somewhere else.
            home = await self._resolve_home()
            if "\N{REPLACEMENT CHARACTER}" in home:
                msg = f"The path of the home directory cannot be decoded: {home!r}"
                raise SessionExecutionError(msg)
            if not home:
                logger.warning(
                    "Session %r has no home directory; using /root for {home} in manifest paths",
                    self.handle_id,
                )
            self._remote_home = home or "/root"

        context["home"] = self._remote_home

        return context

    @staticmethod
    def _capture_lines(lines: int) -> int:
        """Validate a requested capture length.

        Args:
            lines: The maximum number of trailing lines requested.

        Returns:
            The same value, once it is known to be usable.

        Raises:
            ValueError: If `lines` isn't positive.
        """
        if lines < 1:
            msg = "lines must be a positive integer"
            raise ValueError(msg)
        return lines

    def _context_vars(self) -> dict[str, str]:
        """Return the session-specific variables this backend substitutes into paths.

        Returns:
            The mapping of variable names to values.
        """
        return {"handle_id": self.handle_id}

    async def _abandon_job(self, job: Job) -> None:
        """Keep a job from starting whose caller gets no ID to cancel it with.

        A launch that failed or was cancelled may still take effect. A failure is logged, not
        raised, so it can't hide why the job wasn't started.

        Args:
            job: The job.
        """
        try:
            await job.cancel()
        except Exception as exc:
            logger.warning(
                "Session %r: could not cancel job %s, which was not started: %s",
                self.handle_id,
                job.id,
                type(exc).__name__,
            )

    def _job_host(self) -> JobHost:
        """Return where this session keeps its jobs, and how it starts one.

        Returns:
            The access to the jobs.

        Raises:
            SessionExecutionError: If the backend has no jobs, which is the default.
        """
        msg = f"A {type(self).__name__} has no jobs"
        raise SessionExecutionError(msg)

    async def _resolve_home(self) -> str:
        """Read the home directory on the filesystem this session's file syncs reach.

        The transport is asked rather than the session's shell, which may be busy with
        another command and would show this one to the user.

        Returns:
            The home directory, empty if it is unset.

        Raises:
            DiavlosError: If the lookup fails.
        """
        return (await self.transport.run(self._HOME_COMMAND)).strip()

    def close(self) -> None:
        """Release any connection this session holds open; a no-op by default."""

    def __enter__(self) -> Self:
        """Enter a context that closes the session's connections on exit.

        Returns:
            This session.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the session's connections.

        Args:
            exc_type: The type of any exception raised in the context.
            exc: Any exception raised in the context.
            traceback: The traceback of any exception raised in the context.
        """
        self.close()

    async def _bind_late_forwards(self, forwards: list[ResolvedForward]) -> list[ResolvedForward]:
        """Point forwards added to a running session at the address that reaches their ports.

        Args:
            forwards: The forwards resolved to their local ports.

        Returns:
            The forwards; unchanged unless the backend reaches its ports elsewhere.
        """
        return forwards

    async def _forward_retarget(self) -> Callable[[ResolvedForward], ResolvedForward] | None:
        """Return how to point a recorded forward at where its port is reached now.

        Returns:
            The function, or `None` if the backend's ports don't move.
        """
        return None

    async def _reverse_forward_retarget(
        self,
    ) -> Callable[[ResolvedReverseForward], ResolvedReverseForward] | None:
        """Return how to point a recorded reverse forward at where its host is reached now.

        Returns:
            The function, or `None` if the session always reaches its host at the same address.
        """
        return None

    async def _bind_late_reverse_forwards(
        self, forwards: list[ResolvedReverseForward]
    ) -> list[ResolvedReverseForward]:
        """Point late reverse forwards at the address where the session reaches its host.

        Args:
            forwards: The reverse forwards resolved for this session.

        Returns:
            The reverse forwards; unchanged unless the backend reaches its host elsewhere.
        """
        return forwards

    async def _check_reverse_forward(self, forward: ResolvedReverseForward) -> None:
        """Confirm the session can reach an opened reverse forward.

        Args:
            forward: A reverse forward, open on the session's host.
        """
        await self.runtime_class.check_reverse_forward(self.transport, forward)

    def _require_removable_forward(self, forward: ResolvedForward) -> None:
        """Reject removing a forward the backend can't take back while it runs.

        Args:
            forward: The forward to remove.
        """

    def _resolve_late_mounts(self, specs: Sequence[MountSpec]) -> list[ResolvedMount]:
        """Resolve mounts added to a running session to their destination-host paths.

        Args:
            specs: The mounts to add.

        Returns:
            The mounts, each made at its declared target.
        """
        return [ResolvedMount(spec, spec.target_path) for spec in specs]

    def _require_removable_mount(self, target_path: str) -> None:
        """Reject removing a mount the backend can't take back while it runs.

        Args:
            target_path: The declared target of the mount to remove.
        """

    async def _reconcile_resources(self) -> None:
        """Verify or restore every mount, forward, and reverse forward this session owns.

        A rebuilt session calls this once its fields are set, since the backend's
        reconciliation may read them. A forward that can't be restored is only logged: commands
        don't need it, and only a rebuilt session can remove it.
        """
        await self.reconcile_mounts()
        for reconcile in (self.reconcile_forwards, self.reconcile_reverse_forwards):
            try:
                await reconcile()
            except ForwardSetupError as exc:
                logger.warning(
                    # The message holds only fixed text, port numbers, and a container ID.
                    "Session %r: %s: %s",
                    self.handle_id,
                    exc,
                    type(exc.__cause__ or exc).__name__,
                )

    def _require_active(self) -> None:
        """Reject creating or changing the resources of a session that isn't active.

        Raises:
            SessionStateError: If the record is gone or not active.
        """
        record = self.registry.get_session(self.handle_id)
        if record is None or record["state"] != SessionRecordState.ACTIVE:
            msg = f"Session {self.handle_id!r} is not active"
            raise SessionStateError(msg)

    @asynccontextmanager
    async def _while_active(self, timeout: float | None = None) -> AsyncGenerator[None]:
        """Hold off the session's release, after checking that it hasn't begun.

        Creating a working directory creates the session root if it is absent, as when
        `/tmp` was cleaned. After a release, no record is left from which to remove that
        root again, so creation runs in this context. Longer work must not, because
        `terminate()` waits for it.

        Args:
            timeout: The number of seconds to wait for other work on the session's resources, such
                as a mount being added, or `None` to wait indefinitely.

        Raises:
            SessionStateError: If the session isn't active.
            SessionTimeoutError: If the other work doesn't end before `timeout` elapses.
        """
        lock = self._resources_lock
        try:
            await lock.acquire(None if timeout is None else max(timeout, 0))
        except TimeoutError:
            msg = f"Session {self.handle_id!r} was busy for {timeout} seconds; work was not started"
            raise SessionTimeoutError(msg) from None
        try:
            self._require_active()
            yield
        finally:
            lock.release()

    @property
    def _resources_lock(self) -> ResourceLock:
        """The lock every object built for this session shares.

        Adding or removing a resource rewrites the whole recorded list, so two changes at
        once would lose one another's entries, even through different objects. The
        managers take the same re-entrant lock; a session holds it as well so that the
        state check before a change, and a change spanning several manager calls, stay
        atomic.

        Returns:
            The session's re-entrant resource lock.
        """
        return self.registry.resource_lock(self.handle_id)

    async def _terminate_owned_resources(
        self,
        release_runtime: Callable[[], Awaitable[None]],
        updates: dict[str, Any] | None = None,
    ) -> None:
        """Route backend termination through shared crash-safe cleanup.

        Args:
            release_runtime: An idempotent backend cleanup callback.
            updates: The session data to save when the termination begins.

        Raises:
            SessionCleanupError: If any resource couldn't be released.
        """
        lifecycle = SessionLifecycle(
            self.registry,
            self._mount_manager,
            self._forward_manager,
            self._reverse_forward_manager,
            self._owned_root(),
        )
        await lifecycle.terminate(self.handle_id, release_runtime, updates)
