# SPDX-License-Identifier: Apache-2.0
"""A session in a Docker container."""

import asyncio
import logging
import os
import shlex
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, closing
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn, Self, cast

import docker
from docker.utils import socket as docker_socket

from diavlos.automatic_request import AutomaticRequest
from diavlos.command import (
    CommandResult,
    OutputEnd,
    limited_result,
    partial_limit,
    partial_text,
    validate_command_scope,
    validate_output_limit,
)
from diavlos.concurrency import call_in_thread, settled, within
from diavlos.container_options import ContainerOptions
from diavlos.exceptions import (
    ForwardSetupError,
    MountRecoveryError,
    SessionExecutionError,
    SessionTimeoutError,
)
from diavlos.forward import (
    ForwardManager,
    ForwardSpec,
    ResolvedForward,
    ResolvedReverseForward,
    ReverseForwardManager,
    ReverseForwardSpec,
)
from diavlos.forward.models import DOCKER_HOST_NAME
from diavlos.mount import MountHealth, MountManager, MountSpec, ResolvedMount, SSHFSConfig
from diavlos.private_directory import private_directory_command
from diavlos.registry import SessionRegistry
from diavlos.registry.schema import validate_stop_timeout
from diavlos.runtime.docker import (
    STOP_TIMEOUT_SECONDS,
    DockerRuntime,
    close_client,
    container_arguments,
    open_client,
)
from diavlos.runtime.docker_errors import daemon_errors
from diavlos.runtime.docker_late_mounts import LateMountRoot
from diavlos.runtime.docker_network import (
    ContainerNetwork,
    require_removable_forward,
    require_reverse_forward_host,
    validate_forward_network,
    validate_forward_targets,
)
from diavlos.runtime.runtime import RuntimeStatus
from diavlos.session.job import JobHost
from diavlos.session.job_files import JobPaths
from diavlos.session.lifecycle import create_session, validate_mount_config
from diavlos.session_root import STAGING_DIRECTORY
from diavlos.session_type import SessionType
from diavlos.symlinks import links_out_command, links_out_error
from diavlos.transport import Transport
from diavlos.transport.releasing import releasing

from .docker_data import DockerSessionData
from .session import Session
from .session_factory import register_session

logger = logging.getLogger(__name__)

SHELL_LAUNCHER = "if command -v bash >/dev/null 2>&1; then exec bash; fi; exec sh"
"""Script `interactive_shell()` runs with `/bin/sh -c`: bash if the image has it, else sh."""

_FIRST_EXIT_POLL_SECONDS = 0.05
_LONGEST_EXIT_POLL_SECONDS = 1.0
"""Waits for the exit of a command whose output has ended. Each one is twice as long as the last."""

JOBS_ROOT_PREFIX = "/tmp/diavlos-jobs-"  # noqa: S108 - in the container
"""Prefix the handle is appended to, for the directory in the container that holds its jobs."""


class _ContainerJobHost(JobHost):
    """The jobs of a container: in the container, each as a program of its own."""

    def __init__(self, session: "DockerSession") -> None:
        """Give access to the jobs of one session.

        Args:
            session: The session.
        """
        self.root = self.parent = PurePosixPath(f"{JOBS_ROOT_PREFIX}{session.handle_id}")
        self._session = session

    async def run(self, command: str) -> str:
        """Run a command in the container; see `JobHost.run()`."""
        return (await self._session.exec_cmd(command)).check().stdout

    async def launch(self, paths: JobPaths) -> None:
        """Start a job as a detached exec, which leads its process group."""
        session = self._session
        failure = f"Could not start a job in container {session.container_id!r}"

        def start() -> None:
            with daemon_errors(SessionExecutionError, failure):
                container = session.docker_client.containers.get(session.container_id)
                container.exec_run(["/bin/sh", paths.run], detach=True)

        await call_in_thread(start)

    async def can_start(self, paths: JobPaths) -> bool:
        """Return whether a job is new and its container exists; see `JobHost.can_start()`.

        Nothing delays a detached exec, so a job that is still pending after two minutes was
        written by a caller that ended before it started the job.
        """
        if await self._session.runtime_status() is not RuntimeStatus.PRESENT:
            return False
        return not (await self.run(f"find {shlex.quote(paths.script)} -mmin +1")).strip()


@register_session(SessionType.DOCKER)
class DockerSession(Session):
    """A Diavlos session backed by a Docker container.

    Attributes:
        transport: The transport object for shell and file operations.
        handle_id: The unique handle identifier for the session.
        host: The host string, such as `user@address`, or `None` for local.
        container_id: The ID of the Docker container on the remote host.
        image: The Docker image used for the session.
        docker_client: The Docker SDK client for the remote host.
        registry: The session registry instance for persistence.
        late_mount_root: The directory in the container that mounts added while it runs appear
            under, or `None` if the session takes none.
    """

    container_id: str
    image: str
    docker_client: docker.DockerClient
    registry_schema = DockerSessionData
    runtime_class = DockerRuntime
    automatic = True

    def __init__(
        self,
        transport: Transport,
        *,
        handle_id: str,
        host: str | None,
        container_id: str,
        image: str,
        docker_client: docker.DockerClient,
        registry: SessionRegistry,
        mount_manager: MountManager | None = None,
        forward_manager: ForwardManager | None = None,
        reverse_forward_manager: ReverseForwardManager | None = None,
        late_mount_root: str | None = None,
    ) -> None:
        """Initialize a new Docker session.

        Args:
            transport: The transport object for shell and file operations.
            handle_id: The unique handle identifier for the session.
            host: The host string, such as `user@address`, or `None` for local.
            container_id: The ID of the Docker container on the remote host.
            image: The Docker image used for the session.
            docker_client: The Docker SDK client for the remote host.
            registry: The session registry instance for persistence.
            mount_manager: The manager of the session's mounts, or `None` to build one.
            forward_manager: The manager of the session's port forwards, or `None` to build one.
            reverse_forward_manager: The manager of the session's reverse port forwards, or `None`
                to build one.
            late_mount_root: The directory in the container that mounts added while it runs appear
                under, or `None` if the session takes none.

        Raises:
            RegistryDataError: If the handle isn't a safe path component.
        """
        super().__init__(
            transport,
            handle_id=handle_id,
            host=host,
            registry=registry,
            mount_manager=mount_manager,
            forward_manager=forward_manager,
            reverse_forward_manager=reverse_forward_manager,
        )
        self.container_id = container_id
        self.image = image
        self.docker_client = docker_client
        self.late_mount_root = late_mount_root

    @classmethod
    async def from_registry_data(
        cls, data: dict[str, Any], transport: Transport, registry: SessionRegistry
    ) -> Self:
        """Reconstruct a `DockerSession` from registry data.

        Args:
            data: The dictionary of data associated with the session.
            transport: The transport object for shell and file operations.
            registry: The session registry instance for persistence.

        Returns:
            A new instance of `DockerSession`.
        """
        host = data.get("host")
        client = await open_client(host)

        try:
            session = cls(
                transport,
                handle_id=data["handle_id"],
                host=host,
                container_id=data["container_id"],
                image=data["image"],
                docker_client=client,
                registry=registry,
                late_mount_root=data.get("late_mount_root"),
            )
            await session._reconcile_resources()
        except BaseException:
            await call_in_thread(partial(close_client, client))
            raise
        return session

    @classmethod
    async def create(
        cls,
        transport: Transport,
        registry: SessionRegistry,
        *,
        image: str,
        name: str | None = None,
        host: str | None = None,
        mounts: Sequence[MountSpec] = (),
        mount_config: SSHFSConfig | None = None,
        forwards: Sequence[ForwardSpec] = (),
        reverse_forwards: Sequence[ReverseForwardSpec] = (),
        late_mount_root: str | None = None,
        stop_timeout: int = STOP_TIMEOUT_SECONDS,
        options: ContainerOptions | None = None,
        session_root_parent: str | None = None,
    ) -> Self:
        """Create a new Docker session and initialize the remote environment.

        Args:
            transport: The transport instance to use for session initialization.
            registry: The session registry instance for storing metadata.
            image: The Docker image the container runs.
            name: The container name; defaults to one derived from the session handle.
            host: The host string, such as `user@address`, or `None` for local.
            mounts: The caller directories the session mounts into the container.
            mount_config: The SSHFS configuration, required when `mounts` is non-empty or
                `late_mount_root` is set.
            forwards: The ports of the container to publish and make reachable on the caller's
                machine.
            reverse_forwards: The ports of the caller's machine to make reachable from the
                container, which reaches its host at its gateway address. Each tunnel must listen
                there, which needs `GatewayPorts clientspecified` in the Docker host's
                `sshd_config`. Supported only for a remote host.
            late_mount_root: The absolute directory in the container that mounts added with
                `add_mounts()` appear under, each as a direct child. It is bound from the host with
                `rslave` propagation, which needs a shared host mount and `mount_config`. `None`,
                the default, takes no late mounts.
            stop_timeout: The number of whole seconds, zero or more, the container has to exit on
                `SIGTERM` before Docker kills it when the session is released. It is recorded, so
                `cleanup_session()` and `reconcile()` in a later process use it too. A shell that is
                the container's main process ignores `SIGTERM`, so releasing such a container waits
                this long.
            options: The options that configure the container, such as its environment, user, or
                limits. `None` lets the image decide.
            session_root_parent: The absolute directory on the Docker host that holds the
                session root, or `None` for `/tmp`. It must exist, and other users must not be able
                to replace what is in it.

        Returns:
            A newly created and initialized `DockerSession` instance.

        Raises:
            ForwardConfigurationError: If a forward names a `target_host`; a Docker forward
                reaches a port of the container itself. Also if a local session asks for
                reverse forwards, since no SSH connection would carry them, if two
                forwards or two reverse forwards ask for the same port, or if `options` give
                a container with forwards no network address of its own.
            ForwardSetupError: If no local port or control socket is available for a forward.
            MountConfigurationError: If mounted creation has untyped configuration, two targets are
                duplicate or nested, or the late-mount root is `/`, isn't a normalized absolute
                path, or overlaps a declared mount.
            SessionSetupError: If creation fails.
            ValueError: If `stop_timeout` isn't a whole number of seconds, zero or more, or
                `session_root_parent` isn't a usable absolute path.
        """
        validate_forward_targets(forwards)
        if reverse_forwards:
            require_reverse_forward_host(host)
        if options is not None and (forwards or reverse_forwards):
            validate_forward_network(container_arguments(options))
        validate_mount_config(
            SessionType.DOCKER, mounts, mount_config, late_mounts=late_mount_root is not None
        )
        LateMountRoot(late_mount_root).validate(mounts)
        # Checked here as well, so that a bad argument is refused before a client is opened.
        validate_stop_timeout(stop_timeout)
        client = await open_client(host)
        try:
            runtime = DockerRuntime(
                transport,
                registry,
                image=image,
                host=host,
                name=name,
                client=client,
                late_mount_root=late_mount_root,
                stop_timeout=stop_timeout,
                options=options,
                session_root_parent=session_root_parent,
            )
            handle_id = await create_session(
                runtime,
                specs=mounts,
                mount_config=mount_config,
                forwards=forwards,
                reverse_forwards=reverse_forwards,
            )
        except BaseException:
            await call_in_thread(partial(close_client, client))
            raise
        return cls(
            transport,
            handle_id=handle_id,
            host=runtime.host,
            container_id=runtime.container_id,
            image=runtime.image,
            docker_client=client,
            registry=registry,
            late_mount_root=late_mount_root,
        )

    @classmethod
    def automatic_options(cls, request: AutomaticRequest) -> dict[str, Any]:
        """Map the arguments of an automatic creation to those of `create()`.

        Args:
            request: The arguments of the automatic creation.

        Returns:
            The arguments, with the workspace as the working directory in the container.

        Raises:
            ForwardConfigurationError: If a forward names a `target_host`.
            SessionNameError: If the name isn't valid.
            ValueError: If there is no image.
        """
        if not request.image:
            msg = "needs an image"
            raise ValueError(msg)
        validate_forward_targets(request.forwards)
        if request.session_name is not None:
            DockerRuntime.validate_name(request.session_name)
        return {
            "image": request.image,
            "name": request.session_name,
            "options": ContainerOptions(working_dir=request.workspace),
            "session_root_parent": request.session_root_parent,
            **request.resource_options(),
        }

    def runtime_data(self) -> dict[str, Any]:
        """Return the container this session owns.

        Returns:
            The session data naming the container.
        """
        return {"host": self.host, "container_id": self.container_id}

    async def runtime_status(self) -> RuntimeStatus:
        """Inspect this session's container through the client it already holds.

        Returns:
            `RuntimeStatus.PRESENT` if the container exists; `RuntimeStatus.ABSENT` otherwise.

        Raises:
            SessionSetupError: If the Docker daemon can't inspect the container.
        """
        return await DockerRuntime.probe(self.docker_client, self.container_id)

    async def _release_runtime(self, data: dict[str, Any]) -> None:
        """Release this session's container, reusing the client it already holds.

        Args:
            data: The session data from the registry record.
        """
        await DockerRuntime.release(
            self.transport,
            self.registry,
            self.handle_id,
            data,
            client=self.docker_client,
        )

    async def run_cmd(self, command: str | list[str]) -> str:
        """Run a command in the container through the Docker SDK.

        Args:
            command: The command string or list of command arguments. A string is split into
                arguments and isn't run through a shell.

        Returns:
            The standard output and standard error of the command, combined.

        Raises:
            SessionExecutionError: If the command returns a non-zero exit code, or if the Docker
                daemon can't run it.
        """
        logger.debug("Running a command in session %r", self.handle_id)
        failure = f"Could not run a command in container {self.container_id!r}"

        def run() -> tuple[int | None, bytes]:
            with daemon_errors(SessionExecutionError, failure):
                container = self.docker_client.containers.get(self.container_id)
                # Without stream=True, exec_run always returns the output as bytes.
                exit_code, output = container.exec_run(command)
            return exit_code, cast("bytes", output)

        exit_code, output = await call_in_thread(run)
        output_str = output.decode(errors="replace")

        if exit_code != 0:
            msg = f"Command failed with exit code {exit_code}: {output_str}"
            raise SessionExecutionError(msg, exit_code=exit_code)
        return output_str

    async def exec_cmd(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        max_output_bytes: int | None = None,
    ) -> CommandResult:
        """Run a command through a shell in the container and report how it ended.

        The command is run as `/bin/sh -c`, so a pipeline or redirection means what it
        would in the other backends, whose sessions are shells by construction.

        Args:
            command: The command string to run.
            cwd: The absolute path of the directory in the container to run the command in.
            env: The environment variables to set for the command, over those of the container.
            timeout: The number of seconds to wait for the command to finish, or `None` to wait
                indefinitely.
            max_output_bytes: The most bytes of each output stream to return, or `None` for all. Of
                a longer one, the result has the end, and its full size.

        Returns:
            The command's exit code and captured output.

        Raises:
            ValueError: If `cwd` isn't absolute, `env` has an invalid variable name, or
                `max_output_bytes` is negative.
            SessionTimeoutError: If the command doesn't finish before `timeout` elapses. The exec
                keeps running in the container.
            SessionExecutionError: If the Docker daemon can't run the command.
        """
        validate_command_scope(cwd, env)
        validate_output_limit(max_output_bytes, "max_output_bytes")
        logger.debug("Running a command in session %r", self.handle_id)
        # Filled by the thread, so that a timeout can report what has arrived.
        stdout, stderr = OutputEnd(max_output_bytes), OutputEnd(max_output_bytes)
        try:
            exit_code = await within(
                self._exec_to_end(
                    command, partial(self._exec_run, command, cwd, env, stdout, stderr)
                ),
                timeout,
            )
        except TimeoutError:
            msg = f"Command did not finish within {timeout} seconds: {command}"
            limit = partial_limit(max_output_bytes)
            raise SessionTimeoutError(
                msg,
                stdout=partial_text(stdout.data, limit),
                stderr=partial_text(stderr.data, limit),
            ) from None
        return limited_result(
            command,
            exit_code,
            stdout.text(),
            stderr.text(),
            sizes=(stdout.size, stderr.size),
            limit=max_output_bytes,
        )

    async def capture_output(self, *, lines: int = Session.DEFAULT_CAPTURE_LINES) -> str:
        """Return the tail of the container's logs.

        These are the logs of the container's main process, which is what an attached
        terminal shows; a command run through `exec_cmd()` reports its own output.

        Args:
            lines: The maximum number of trailing lines to return.

        Returns:
            The captured output.

        Raises:
            ValueError: If `lines` isn't positive.
            SessionExecutionError: If the Docker daemon can't return the logs.
        """
        count = self._capture_lines(lines)
        failure = f"Could not read the logs of container {self.container_id!r}"

        def read() -> bytes:
            with daemon_errors(SessionExecutionError, failure):
                container = self.docker_client.containers.get(self.container_id)
                return container.logs(tail=count)

        return (await call_in_thread(read)).decode(errors="replace")

    async def reconcile_mounts(self) -> None:
        """Verify every mount bound into the container, and restore any late mount.

        Docker binds the staged host paths into the container's mount namespace when the
        container starts, so a mount re-created on the host afterwards never reaches the
        running container. An unhealthy mount of this kind is therefore reported, not
        restored. A late mount is made under the directory bound with `rslave` propagation, so it is
        restored like a mount of any other session.

        Raises:
            MountRecoveryError: If a mount bound at start is missing, stale, or replaced by one
                Diavlos didn't make; release the session with `terminate()` or
                `Diavlos.terminate_session()` and create a new one. Also if a late mount can't be
                restored.
            MountConfigurationError: If the recorded mounts or their configuration are
                malformed.
            SessionStateError: If the session isn't active.
        """
        async with self._while_active():
            mounts = self.mounts
            bound = [m for m in mounts if not self._late_mounts.contains(m.spec.target_path)]
            healths = await self._mount_manager.health_all(bound)
            for mount, health in zip(bound, healths, strict=True):
                if health is not MountHealth.HEALTHY:
                    msg = (
                        f"Mount at {mount.host_path!r} is {health.value} and cannot be "
                        f"restored for running container {self.container_id!r}; terminate the "
                        "session and create a new one"
                    )
                    raise MountRecoveryError(msg)
            if len(bound) < len(mounts):
                await super().reconcile_mounts()

    async def _forward_retarget(self) -> Callable[[ResolvedForward], ResolvedForward] | None:
        """Return how to point a forward at the container as it is now.

        A restarted container can take a new address, and Docker can publish its ports on
        new host ports, while a tunnel to the old target still looks healthy.

        Returns:
            The function, or `None` if no forward has a tunnel. It raises if the container can't
            be inspected, so that the tunnels are still checked.
        """
        if not any(forward.tunnelled for forward in self.forwards):
            return None
        try:
            retarget = await self._network.retarget()
        except ForwardSetupError as exc:
            return partial(_refuse_to_retarget, reason=str(exc))
        return partial(self._current_target, retarget=retarget)

    async def _reverse_forward_retarget(
        self,
    ) -> Callable[[ResolvedReverseForward], ResolvedReverseForward] | None:
        """Return how to make a reverse forward listen on the container's current gateway.

        Returns:
            The function, or `None` if no reverse forward has a tunnel. It raises if the container
            can't be inspected or has no gateway, so that the tunnels are still checked.
        """
        # The name for a host of a virtual machine is the same for every network.
        if not any(
            forward.tunnelled and forward.remote_host != DOCKER_HOST_NAME
            for forward in self.reverse_forwards
        ):
            return None
        try:
            return await self._network.reverse_retarget()
        except ForwardSetupError as exc:
            return partial(_refuse_to_retarget, reason=str(exc))

    async def _bind_late_reverse_forwards(
        self, forwards: list[ResolvedReverseForward]
    ) -> list[ResolvedReverseForward]:
        """Point reverse forwards added to a running container at its gateway.

        Args:
            forwards: The reverse forwards resolved for this session.

        Returns:
            The reverse forwards, each listening on the container's gateway.

        Raises:
            ForwardConfigurationError: If the session is local.
            ForwardSetupError: If the container can't be inspected or has no gateway.
        """
        require_reverse_forward_host(self.host)
        return await self._network.connect_reverse(forwards)

    async def _bind_late_forwards(self, forwards: list[ResolvedForward]) -> list[ResolvedForward]:
        """Point forwards added to a running container at its network address.

        A running container can't publish another port, but the Docker host reaches the
        container directly, so the tunnel connects to the container's address instead.

        Args:
            forwards: The forwards resolved to their local ports.

        Returns:
            The forwards, each connecting to the container port at its address.

        Raises:
            ForwardConfigurationError: If a forward names a `target_host`.
            ForwardSetupError: If the session is local, since no tunnel runs to a local container,
                or the container can't be inspected or has no address on a network.
        """
        return await self._network.connect_late(forwards)

    def _require_removable_forward(self, forward: ResolvedForward) -> None:
        """Reject removing a forward published straight onto the caller's machine.

        Args:
            forward: The forward to remove.

        Raises:
            ForwardConfigurationError: If the forward has no tunnel to close; the
                container publishes its port until it stops.
        """
        require_removable_forward(forward)

    def _resolve_late_mounts(self, specs: Sequence[MountSpec]) -> list[ResolvedMount]:
        """Resolve mounts added to a running container under its late-mount directory.

        Args:
            specs: The mounts to add, each targeting a direct child of `late_mount_root`.

        Returns:
            The mounts, each made under the host directory bound at `late_mount_root`.

        Raises:
            MountConfigurationError: If the session takes no late mounts, or a target isn't a direct
                child of `late_mount_root`.
        """
        return self._late_mounts.resolve(specs, self._mount_manager.late_host_path)

    def _require_removable_mount(self, target_path: str) -> None:
        """Reject removing a mount bound into the container when it started.

        Args:
            target_path: The declared target of the mount to remove.

        Raises:
            MountConfigurationError: If the mount isn't under `late_mount_root`; the container holds
                its bind until it stops.
        """
        self._late_mounts.require_removable(target_path)

    @property
    def _network(self) -> ContainerNetwork:
        """The network of this session's container."""
        return ContainerNetwork(self.docker_client, self.container_id, self.host, self.transport)

    @property
    def _late_mounts(self) -> LateMountRoot:
        """The directory of the container that takes late mounts, if it has one."""
        return LateMountRoot(self.late_mount_root)

    def _current_target(
        self, forward: ResolvedForward, retarget: Callable[[ResolvedForward], ResolvedForward]
    ) -> ResolvedForward:
        """Point a forward at where the container's port is reached now.

        Args:
            forward: A forward of the session.
            retarget: A function that points a forward at the container as it is now.

        Returns:
            The forward at its current target. It is unchanged if it owns no tunnel, or if
            the container, such as a stopped one, reports no target for it.
        """
        try:
            return retarget(forward)
        except ForwardSetupError as exc:
            # The message holds only fixed text and a port number.
            logger.warning(
                "Session %r: container %r reports no target for local port %d; "
                "keeping the recorded one: %s",
                self.handle_id,
                self.container_id,
                forward.local_port,
                exc,
            )
            return forward

    async def interactive_shell(self) -> None:
        """Open an interactive shell in the container: bash if it has one, else sh."""
        logger.debug("Attaching to session %r", self.handle_id)
        await self.transport.interactive(
            f"exec {shlex.quote(self.runtime_class.executable)} "
            f"exec -it {shlex.quote(self.container_id)} /bin/sh -c {shlex.quote(SHELL_LAUNCHER)}"
        )

    async def terminate(self, *, kill_children: bool = True) -> None:
        """Release everything this session owns, then close its Docker client.

        The staging directory is removed with the session root, so a transfer killed before
        it could remove its own directory still leaves nothing behind on the Docker host.

        Args:
            kill_children: Must be `True`, because removing the container stops every process in it.

        Raises:
            ValueError: If `kill_children` is `False`; nothing is released.
            SessionCleanupError: If any resource can't be released; the record is kept
                cleanup-pending so `terminate()` can be retried.
            SessionStateError: If the session is still being created.
        """
        _require_kill_children(kill_children=kill_children)
        try:
            await super().terminate(kill_children=kill_children)
        finally:
            # Closing a client of a remote host ends its SSH connection, which can take time.
            await call_in_thread(self.close)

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

        Args:
            handle_id: The handle of the record.
            record: The registry record.
            transport: The transport used to release resources.
            registry: The registry holding the record.
            kill_children: Must be `True`, as for `terminate()`.

        Raises:
            ValueError: If `kill_children` is `False`; nothing is released.
            SessionCleanupError: If any resource can't be released; the record is kept
                cleanup-pending so cleanup can be retried.
        """
        _require_kill_children(kill_children=kill_children)
        await super().cleanup_record(handle_id, record, transport, registry)

    def close(self) -> None:
        """Close the Docker client, which holds an SSH connection for a remote host."""
        close_client(self.docker_client)

    async def sync_local_to_remote(
        self, local_path: str | os.PathLike[str], remote_path: str
    ) -> None:
        """Copy a local file or directory into the container.

        The copy is staged in a private directory on the Docker host.

        Args:
            local_path: The path on the local machine.
            remote_path: The target path inside the Docker container.

        Raises:
            TransportError: If staging or either copy fails.
        """
        async with self._host_staging() as host_temp:
            # Absolute, because a path such as `..` doesn't end in the name of what it leads to.
            staged = host_temp / Path(os.path.abspath(local_path)).name  # noqa: ASYNC240, PTH100

            # The whole path, because `LocalTransport` copies the contents of a directory into one
            # that exists, while `scp` copies the directory itself.
            await self.transport.push(local_path, str(staged))

            await self._run_docker_cp(host_temp, str(staged), f"{self.container_id}:{remote_path}")

    async def sync_remote_to_local(
        self, remote_path: str, local_path: str | os.PathLike[str]
    ) -> None:
        """Copy a file or directory from the container to the local machine.

        The copy is staged in a private directory on the Docker host.

        Args:
            remote_path: The path inside the Docker container.
            local_path: The target path on the local machine.

        Raises:
            TransportError: If staging or either copy fails, or a symlink leads out of the copy.
        """
        async with self._host_staging() as host_temp:
            name = PurePosixPath(remote_path).name
            # A path such as `/` or `..` doesn't end in the name of what it leads to.
            staged = host_temp / (name if name not in {"", ".."} else "content")

            # The whole path, because `docker cp` copies only the contents of `<directory>/.`.
            await self._run_docker_cp(host_temp, f"{self.container_id}:{remote_path}", str(staged))

            # `docker cp` keeps the links of the container, which the transport would now follow
            # on the Docker host. The container can't change the staged copy after this check.
            found = await self.transport.run(links_out_command(host_temp))
            if links := found.splitlines():
                raise links_out_error(
                    remote_path, [link.removeprefix(f"{host_temp}/") for link in links]
                )

            await self.transport.pull(str(staged), local_path)

    async def _exec_to_end(self, command: str, run: Callable[[], str]) -> int:
        """Run one command in the container, and wait until it has ended.

        Args:
            command: The command string, for an error.
            run: A blocking function that runs the command until its output ends, and returns the ID
                of the exec.

        Returns:
            The exit code.

        Raises:
            SessionExecutionError: If the Docker daemon can't run the command, or reports no exit
                code.
        """
        exec_id = await call_in_thread(run)

        def inspect() -> dict[str, Any]:
            failure = f"Could not get the exit code from container {self.container_id!r}"
            with daemon_errors(SessionExecutionError, failure):
                return cast("Any", self.docker_client.api).exec_inspect(exec_id)

        # A command that closed or redirected its own output still runs after the end of it.
        delay = _FIRST_EXIT_POLL_SECONDS
        while (state := await call_in_thread(inspect)).get("Running"):
            await asyncio.sleep(delay)
            delay = min(delay * 2, _LONGEST_EXIT_POLL_SECONDS)
        if state["ExitCode"] is None:
            msg = f"The Docker daemon reported no exit code for the command: {command}"
            raise SessionExecutionError(msg)
        return int(state["ExitCode"])

    def _exec_run(
        self,
        command: str,
        cwd: str | None,
        env: Mapping[str, str] | None,
        stdout: OutputEnd,
        stderr: OutputEnd,
    ) -> str:
        """Run one command in the container until its output ends, and separate its two streams.

        Args:
            command: The command string to run.
            cwd: The directory in the container to run it in, or `None` for the container's own.
            env: The environment variables to set for it, or `None`.
            stdout: The object that takes the standard output as it arrives.
            stderr: The object that takes the standard error as it arrives.

        Returns:
            The ID of the exec, which has the exit code once the command has ended.

        Raises:
            SessionExecutionError: If the Docker daemon can't run the command.
        """
        failure = f"Could not run a command in container {self.container_id!r}"
        with daemon_errors(SessionExecutionError, failure):
            # The API client, because `exec_run` reports no exit code for output that it streams.
            api = cast("Any", self.docker_client.api)
            exec_id = api.exec_create(
                self.container_id,
                ["/bin/sh", "-c", command],
                workdir=cwd,
                environment=None if env is None else dict(env),
            )["Id"]
            # Not `stream=True`, which takes a lost connection for the end of the output.
            connection = api.exec_start(exec_id, socket=True)
            # The SDK keeps the response there, and only its end frees the connection.
            with closing(getattr(connection, "_response", connection)):
                for stream, data in cast("Any", docker_socket).frames_iter(connection, tty=False):
                    (stderr if stream == docker_socket.STDERR else stdout).extend(data)
        return exec_id

    async def _run_docker_cp(self, staging: PurePosixPath, source: str, destination: str) -> None:
        """Run `docker cp` on the Docker host in a way that `_host_staging` can stop.

        Over SSH the command runs on after a cancellation has ended its `ssh`. While it does,
        a file beside the staging directory names its process. The shell removes that file as
        soon as it has reaped the process, so the ID in it is never that of another one.

        Args:
            staging: The staging directory of the transfer.
            source: The source to copy, as `docker cp` takes it.
            destination: The destination of the copy, as `docker cp` takes it.

        Raises:
            TransportError: If the copy fails.
        """
        copy = shlex.join([self.runtime_class.executable, "cp", source, destination])
        if self.host is not None:
            running = shlex.quote(_running_file(staging))
            # In this order: a removal takes the directory away before it looks for the file.
            start = f'echo "$$" >{running} && [ -d {shlex.quote(str(staging))} ] && exec {copy}'
            copy = (
                f"sh -c {shlex.quote(start)} & "
                f'wait "$!"; copy_rc=$?; rm -f -- {running}; exit "$copy_rc"'
            )
        await self.transport.run(copy)

    @asynccontextmanager
    async def _host_staging(self) -> AsyncGenerator[PurePosixPath]:
        """Create a private staging directory on the Docker host and remove it afterwards.

        Each transfer stages into a directory of its own, so concurrent syncs of the same
        session neither overwrite a same-named file nor remove a directory still in use.
        The session root is used only if it is a private directory of the Docker host user,
        so no other local user can read or redirect a staged copy. A failure to remove the
        directory is logged, not raised, so it can't hide the outcome of the copy.

        Yields:
            The staging directory, gone once the block exits.

        Raises:
            SessionStateError: If the session isn't active.
            TransportError: If the session root isn't private or the directory can't be created.
        """
        root = self.session_root
        host_temp = root / STAGING_DIRECTORY / uuid.uuid4().hex
        try:
            async with self._while_active():
                # Ended before a cancellation frees the session, as in `spool.py`.
                await settled(self.transport.run(private_directory_command(host_temp, root=root)))
            yield host_temp
        finally:
            # Cut short, it would leave what is staged, and maybe a copy that still runs.
            await settled(releasing(self._remove_staging(host_temp)))

    async def _remove_staging(self, staging: PurePosixPath) -> None:
        """Remove the staging directory of a transfer, logging a failure to.

        Args:
            staging: The staging directory of the transfer.
        """
        # Only this transfer's own directory: the shared root may be in use by another.
        try:
            await self.transport.run(self._removal_command(staging))
        except Exception as exc:
            logger.warning(
                "Session %r: could not remove the staging directory %s on the Docker host: %s",
                self.handle_id,
                staging,
                type(exc).__name__,
            )
        # A copy that outlived the session can have re-created the root with its parents.
        if self.registry.get_session(self.handle_id) is None:
            try:
                await self._owned_root().release()
            except Exception as exc:
                logger.warning(
                    "Session %r: could not remove its root after termination: %s",
                    self.handle_id,
                    type(exc).__name__,
                )

    def _removal_command(self, staging: PurePosixPath) -> str:
        """Render removing a staging directory, after stopping a copy that still uses it.

        `docker cp` creates directories that are missing, with a mode that lets others read
        them, so it must have ended before the removal. The directory is first renamed: a copy
        that hasn't written its process ID by then finds no directory and doesn't start.

        Args:
            staging: The staging directory of the transfer.
        """
        remove = f"rm -rf -- {shlex.quote(str(staging))}"
        if self.host is None:
            return remove  # a cancelled local command is killed with what it started
        running = shlex.quote(_running_file(staging))
        renamed = shlex.quote(f"{staging}.old")
        return (
            f"mv -- {shlex.quote(str(staging))} {renamed} 2>/dev/null; "
            f"if copy_pid=$(cat {running} 2>/dev/null); then "
            'kill "$copy_pid" 2>/dev/null; copy_polls=0; '
            # The shell that removes the file can die before it does, so the copy counts too.
            f'while [ -e {running} ] && kill -0 "$copy_pid" 2>/dev/null && '
            '[ "$copy_polls" -lt 50 ]; do '
            "sleep 0.1; copy_polls=$((copy_polls + 1)); "
            'if [ "$copy_polls" -eq 20 ]; then kill -KILL "$copy_pid" 2>/dev/null; fi; '
            f"done; fi; {remove} {renamed} {running}"
        )

    def _job_host(self) -> JobHost:
        """Return the jobs in the container.

        Returns:
            The access to the jobs.
        """
        return _ContainerJobHost(self)

    def _context_vars(self) -> dict[str, str]:
        """Return the Docker-specific variables substituted into manifest paths.

        Returns:
            The mapping of variable names to values.
        """
        return super()._context_vars() | {"container_id": self.container_id}

    async def _resolve_home(self) -> str:
        """Read the home directory of the container's user, not of the Docker host's.

        Returns:
            The home directory in the container, empty if it is unset or the image has no
            shell to ask.

        Raises:
            SessionExecutionError: If the Docker daemon can't run the lookup.
        """
        result = await self.exec_cmd(self._HOME_COMMAND)
        return result.stdout.strip() if result.ok else ""


def _refuse_to_retarget(
    _tunnel: ResolvedForward | ResolvedReverseForward, *, reason: str
) -> NoReturn:
    """Stand in for a retarget function of a container that can't be asked.

    Args:
        reason: The reason it can't be asked, for the error.

    Raises:
        ForwardSetupError: Always.
    """
    raise ForwardSetupError(reason)


def _running_file(staging: PurePosixPath) -> str:
    """Return the file that names the process copying to or from a staging directory.

    Args:
        staging: The staging directory of the transfer.
    """
    return f"{staging}.pid"


def _require_kill_children(*, kill_children: bool) -> None:
    """Refuse to leave the processes of a container running, which end with it.

    Args:
        kill_children: `True` if the processes are to be killed; `False` otherwise.

    Raises:
        ValueError: If they aren't.
    """
    if not kill_children:
        msg = "A Docker session cannot use kill_children=False: its processes end with it"
        raise ValueError(msg)
