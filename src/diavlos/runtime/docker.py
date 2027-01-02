# SPDX-License-Identifier: Apache-2.0
"""The Docker runtime: one container per Diavlos session."""

import logging
import re
from collections.abc import Callable, Sequence
from contextlib import nullcontext, suppress
from functools import partial
from http import HTTPStatus
from importlib.util import find_spec
from typing import Any, cast

import docker
from docker.errors import APIError, DockerException, NotFound
from docker.models.containers import Container
from docker.types import DeviceRequest

from diavlos.concurrency import SETTLE_SECONDS, call_in_thread, settled, within
from diavlos.container_options import ContainerOptions
from diavlos.exceptions import MountSetupError, SessionNameError, SessionSetupError
from diavlos.forward.models import ResolvedForward, ResolvedReverseForward
from diavlos.mount.models import ResolvedMount
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import OwnedResource, ResourceState
from diavlos.registry.schema import validate_stop_timeout
from diavlos.session_type import SessionType
from diavlos.tools import Feature, ToolStatus
from diavlos.transport import Transport

from .docker_errors import daemon_errors
from .docker_late_mounts import LateMountRoot
from .docker_network import (
    ContainerNetwork,
    bind_declared,
    published_ports,
    require_gateway_listener,
    runs_in_virtual_machine,
)
from .runtime import MarkedRuntime, Runtime, RuntimeStatus, recorded_stop_timeout

logger = logging.getLogger(__name__)

OWNER_LABEL = "diavlos.handle"
"""Container label naming the session handle that created the container."""

STOP_TIMEOUT_SECONDS = 1
"""Default seconds a container has to exit on `SIGTERM` before Docker kills it.

A shell that runs as PID 1 ignores `SIGTERM`, so stopping such a container waits the full timeout.
With Docker's own default, each of those releases would wait 10 seconds.
"""

_SSH_URL = "http+docker://ssh"
"""The address that the SDK gives every daemon that it reaches over SSH."""

CHECK_SECONDS = 10.0
"""The most seconds that the check of the Docker daemon takes."""


def docker_client(host: str | None) -> docker.DockerClient:
    """Return a Docker client for a host, or the local daemon.

    Args:
        host: The host string, such as `user@address`, or `None` for the local daemon.

    Returns:
        The Docker SDK client.

    Raises:
        SessionSetupError: If the daemon can't be reached. For a remote host without paramiko, the
            message names the `diavlos[docker-ssh]` extra.
    """
    try:
        if not host:
            return docker.from_env()
        client = docker.DockerClient(base_url=f"ssh://{host}")
        _share_connections(client)
    except Exception as exc:
        # The SDK doesn't wrap an SSH connection failure, which paramiko or the OS raises.
        msg = f"Could not reach the Docker daemon for host {host!r}"
        if host and find_spec("paramiko") is None:
            msg += "; a remote daemon needs paramiko: install diavlos[docker-ssh]"
        raise SessionSetupError(msg) from exc
    return client


def _share_connections(client: docker.DockerClient) -> None:
    """Make the requests of a client over SSH reuse its connections.

    The SDK keeps a pool of connections for each URL, and most requests have a URL of their own.
    Each would open an SSH session, and up to nine would stay open. sshd refuses more than ten in
    one connection by default, and a command would then lose its result.

    Args:
        client: The client of a remote daemon.
    """
    adapter = cast("Any", client.api.get_adapter(_SSH_URL))
    find_pool = adapter.get_connection

    def get_connection(_url: str, proxies: object = None) -> object:
        return find_pool(_SSH_URL, proxies)

    adapter.get_connection = get_connection


async def open_client(host: str | None) -> docker.DockerClient:
    """Open a Docker client without blocking the event loop.

    Opening can't be stopped, so a client that arrives after the call was cancelled is closed.

    Args:
        host: The host string, such as `user@address`, or `None` for the local daemon.

    Returns:
        The Docker SDK client.

    Raises:
        SessionSetupError: If the daemon can't be reached.
    """
    return await call_in_thread(partial(docker_client, host), discard=close_client)


def close_client(client: docker.DockerClient) -> None:
    """Close a Docker client, which can block while a remote host's SSH connection ends.

    Args:
        client: The client. A failure to close it is ignored.
    """
    with suppress(Exception):
        client.close()


async def _daemon_version(host: str | None) -> str | None:
    """Return the version of the Docker daemon of a host, or `None` if it names none.

    The thread that asks the daemon also closes the client, so a client is closed even if nothing
    waits for the answer any more.

    Raises:
        SessionSetupError: If the daemon can't be reached.
    """
    client = await open_client(host)

    def ask() -> object:
        try:
            return client.version().get("Version")
        finally:
            close_client(client)

    version = await call_in_thread(ask)
    return version if isinstance(version, str) else None


class DockerRuntime(Runtime):
    """Runtime that starts, inspects, and removes one Diavlos session's container.

    The container's name is recorded before the container is created. If a crash happens
    after the container starts but before its ID is recorded, cleanup can still find it by
    name. The container is also labelled with its session handle, because the name alone
    can't prove ownership: another container may already hold the name. A creation that
    fails on such a collision must leave that container alone when it rolls back.
    """

    session_type = SessionType.DOCKER
    stages_mounts = True
    publishes_ports = True
    # Nothing can stop the start, which may pull the image first. Rolled back sooner, a
    # cancelled creation would delete the record of a container that then starts, on bind
    # sources that the daemon makes again.
    acquire_grace = None
    locator_key = "name"
    label = "Docker runtime"
    features = frozenset({Feature.ATTACH, Feature.CAPTURE, Feature.JOBS, Feature.ISOLATION})
    executable = "docker"
    ss_executable = "ss"
    _valid_name = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+")

    def __init__(
        self,
        transport: Transport,
        registry: SessionRegistry,
        *,
        image: str,
        host: str | None = None,
        name: str | None = None,
        client: docker.DockerClient,
        late_mount_root: str | None = None,
        stop_timeout: int = STOP_TIMEOUT_SECONDS,
        options: ContainerOptions | None = None,
        session_root_parent: str | None = None,
    ) -> None:
        """Initialize the Docker runtime for one session.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            image: The image the container runs.
            host: The host string, such as `user@address`, or `None` for the local daemon.
            name: The container name; defaults to one derived from the session handle.
            client: The Docker client to use.
            late_mount_root: The directory in the container that mounts added once it runs appear
                under, or `None` if the session takes none.
            stop_timeout: The number of seconds the container has to exit on `SIGTERM` before Docker
                kills it, recorded so that every later release uses them.
            options: The options that configure the container, or `None` to let the image decide.
            session_root_parent: The directory on the Docker host that holds the session root,
                or `None` for `/tmp`.

        Raises:
            ValueError: If `stop_timeout` isn't a whole number of seconds, zero or more, or
                `session_root_parent` isn't a usable absolute path.
        """
        self.stop_timeout = validate_stop_timeout(stop_timeout)
        super().__init__(transport, registry, session_root_parent=session_root_parent)
        self.image = image
        self.host = host
        self.name = name or ""
        self.client = client
        self.container_id = ""
        self.forwards: list[ResolvedForward] = []
        self.late_mount_root = late_mount_root
        self.late_mount_source: str | None = None
        self.options = options if options is not None else ContainerOptions()

    @classmethod
    def validate_name(cls, name: str) -> None:
        """Reject a container name that the daemon would refuse.

        Args:
            name: The container name.

        Raises:
            SessionNameError: If the name isn't valid.
        """
        if not cls._valid_name.fullmatch(name):
            msg = f"Invalid container name {name!r}"
            raise SessionNameError(msg)

    @classmethod
    async def check_service(cls, host: str | None) -> ToolStatus:
        """Check that the Docker daemon of a host answers, and read its version.

        Args:
            host: The host string, such as `user@address`, or `None` for the local daemon.

        Returns:
            The status of Docker. A daemon that can't be reached, or doesn't answer within
            `CHECK_SECONDS`, isn't usable.
        """
        version = reason = None
        try:
            version = await within(_daemon_version(host), CHECK_SECONDS)
        except SessionSetupError as exc:
            # This package writes the message, so it holds no text of the SDK.
            reason = str(exc)
        except Exception as exc:
            logger.debug("The Docker daemon check failed: %s", type(exc).__name__)
            reason = "the Docker daemon did not answer"
        return ToolStatus(cls.session_type, version, cls.features, reason)

    async def check_staged_mounts(self) -> None:
        """Reject mounts if Docker runs containers in a virtual machine of its host.

        The container would see an empty directory, because the virtual machine doesn't see what is
        mounted on the host.

        Raises:
            MountSetupError: If Docker runs containers in a virtual machine, or the daemon or its
                host can't be asked.
        """
        if await runs_in_virtual_machine(self.client, self.transport, MountSetupError):
            msg = (
                "Docker runs containers in a virtual machine here, so they can't take SSHFS mounts"
            )
            raise MountSetupError(msg)

    def bind_forwards(self, forwards: Sequence[ResolvedForward]) -> list[ResolvedForward]:
        """Take the forwards whose ports the container must publish.

        Args:
            forwards: The forwards already resolved to their local ports.

        Returns:
            The forwards. A local container publishes each at its local port; a remote
            one's published ports are known only once it starts.
        """
        self.forwards = list(forwards)
        return bind_declared(self.forwards, local=self.host is None)

    async def connect_forwards(self, forwards: Sequence[ResolvedForward]) -> list[ResolvedForward]:
        """Point each tunnel at the port the started container publishes on its host.

        Args:
            forwards: The forwards bound before the container started.

        Returns:
            The forwards, unchanged for a local container, which needs no tunnel.

        Raises:
            ForwardSetupError: If the container can't be inspected or publishes no port for a
                forward.
        """
        return await self._network.connect_declared(forwards)

    async def connect_reverse_forwards(
        self, forwards: Sequence[ResolvedReverseForward]
    ) -> list[ResolvedReverseForward]:
        """Point reverse forwards at the gateway where the started container reaches its host.

        Args:
            forwards: The reverse forwards resolved for this session.

        Returns:
            The reverse forwards, each listening on the container's gateway.

        Raises:
            ForwardSetupError: If the container can't be inspected, or has no gateway that a reverse
                forward can listen on.
        """
        return await self._network.connect_reverse(forwards)

    @classmethod
    async def check_reverse_forward(
        cls, transport: Transport, forward: ResolvedReverseForward
    ) -> None:
        """Confirm an opened reverse forward listens where the container can reach it.

        Args:
            transport: The transport reaching the Docker host.
            forward: A reverse forward, open on the Docker host.

        Raises:
            ForwardSetupError: If the listeners can't be listed, or the port doesn't listen on the
                container's gateway alone.
        """
        await require_gateway_listener(transport, forward, ss_executable=cls.ss_executable)

    @property
    def takes_late_mounts(self) -> bool:
        """Whether the container binds a directory for mounts added once it runs.

        Returns:
            `True` if the session was created with a late-mount root; `False` otherwise.
        """
        return self.late_mount_root is not None

    def bind_late_mounts(self, host_directory: str) -> None:
        """Take the host directory to bind at `late_mount_root`.

        Args:
            host_directory: The directory on the Docker host, already created.
        """
        self.late_mount_source = host_directory

    @property
    def locator(self) -> str:
        """The container name this creation intends to own.

        Returns:
            The container name, empty until `plan` derives one from the handle.
        """
        return self.name

    def plan(self, handle_id: str) -> dict[str, Any]:
        """Return the provisional record for a new container.

        Args:
            handle_id: The preallocated session handle.

        Returns:
            The session data naming the container this creation owns.
        """
        self.name = self.name or f"diavlos-{handle_id}"
        data: dict[str, Any] = {
            "handle_id": handle_id,
            "host": self.host,
            "container_id": "",
            "image": self.image,
            "stop_timeout": self.stop_timeout,
            "runtime": OwnedResource(self.name, ResourceState.PLANNED).to_dict(self.locator_key),
        }
        if self.late_mount_root is not None:
            data["late_mount_root"] = self.late_mount_root
        return data

    async def acquire(self, handle_id: str, mounts: Sequence[ResolvedMount]) -> str:
        """Start the container, binding every staged mount at its declared target.

        A local container publishes each forward's port at the forward's local port. For a
        remote container, Docker chooses a free port on its host, because the local port was
        checked only on the caller's machine. A tunnel then reaches the chosen port.

        The late-mount directory, if any, is bound with `rslave` propagation. A mount made
        under it on the host after the container starts then appears in the container too.

        Args:
            handle_id: The owning session handle, already recorded as creating.
            mounts: The mounts already staged on the destination host.

        Returns:
            The container name.

        Raises:
            SessionNameError: If another container has the name.
            SessionSetupError: If the daemon refuses the container, with the daemon's reason, such
                as an image it can't find or pull.
            Exception: If the SDK fails otherwise. Unless it refused the arguments itself, the
                daemon can have the request, so `may_still_start` is then `True`.
        """
        logger.debug("Starting container %r from image %r", self.name, self.image)

        arguments = container_arguments(self.options)
        late_mounts = LateMountRoot(self.late_mount_root).binds(self.late_mount_source)
        if late_mounts:
            arguments["mounts"] = [*(arguments.get("mounts") or ()), *late_mounts]

        def start() -> Container:
            return self.client.containers.run(
                self.image,
                **arguments,
                detach=True,
                name=self.name,
                labels={OWNER_LABEL: handle_id},
                volumes=volumes(mounts),
                # docker-py takes a `None` host port, letting Docker choose one, although its
                # stubs leave that out.
                ports=cast(
                    "dict[str, Any]",
                    published_ports(self.forwards, local=self.host is None),
                ),
            )

        try:
            container = await call_in_thread(start)
        except APIError as exc:
            msg = f"Could not start a container from image {self.image!r}: {exc.explanation or exc}"
            if exc.status_code == HTTPStatus.CONFLICT and "container name" in str(exc.explanation):
                raise SessionNameError(msg) from exc
            raise SessionSetupError(msg) from exc
        except (DockerException, TypeError, ValueError):
            raise
        except Exception:
            # The SDK doesn't wrap a lost connection or a timeout of its own.
            self.may_still_start = True
            raise
        self.container_id = str(container.id)
        return self.name

    @property
    def _network(self) -> ContainerNetwork:
        """The network of the container, once it has started."""
        return ContainerNetwork(self.client, self.container_id, self.host, self.transport)

    def activation_data(self) -> dict[str, Any]:
        """Return the container ID learned while starting the container.

        Returns:
            The session data naming the running container.
        """
        return {"container_id": self.container_id}

    async def release_own(self, handle_id: str, data: dict[str, Any]) -> None:
        """Release the container this instance was creating, reusing its own client.

        The ID of a container this instance started is used even before it is recorded.

        Args:
            handle_id: The owning session handle.
            data: The session data from the registry record.
        """
        if self.container_id:
            data = data | {"container_id": self.container_id}
        await type(self).release(self.transport, self.registry, handle_id, data, client=self.client)

    @classmethod
    async def connect(
        cls,
        data: dict[str, Any],
        transport: Transport,
    ) -> docker.DockerClient:
        """Open a Docker client for the host recorded with the session.

        Args:
            data: The session data from the registry record.
            transport: Not used; Docker is reached through its SDK.

        Returns:
            The Docker SDK client.

        Raises:
            SessionSetupError: If the daemon can't be reached.
        """
        return await open_client(data.get("host"))

    @classmethod
    async def close(cls, connection: docker.DockerClient) -> None:
        """Close a client opened by `connect`.

        Args:
            connection: The Docker client to close.
        """
        await call_in_thread(partial(close_client, connection))

    @classmethod
    async def probe(cls, connection: docker.DockerClient, locator: str) -> RuntimeStatus:
        """Inspect one container without changing it.

        Args:
            connection: The Docker SDK client.
            locator: The container name or ID.

        Returns:
            `RuntimeStatus.PRESENT` if the container exists; `RuntimeStatus.ABSENT` otherwise.

        Raises:
            SessionSetupError: If the daemon can't answer; an unreachable daemon is never reported
                as an absent container.
        """

        def inspect() -> RuntimeStatus:
            with daemon_errors(SessionSetupError, f"Could not inspect container {locator!r}"):
                try:
                    connection.containers.get(locator)
                except NotFound:
                    return RuntimeStatus.ABSENT
            return RuntimeStatus.PRESENT

        return await call_in_thread(inspect)

    @classmethod
    async def find_marked(cls, transport: Transport, host: str | None) -> list[MarkedRuntime]:
        """Find the containers that have `OWNER_LABEL`, also those that have exited.

        Args:
            transport: Not used; Docker is reached through its SDK.
            host: The host string, such as `user@address`, or `None` for the local daemon.

        Returns:
            The containers.

        Raises:
            SessionSetupError: If the daemon can't be reached, or doesn't answer in time.
        """
        status = await cls.check_service(host)
        if status.reason is not None:
            raise SessionSetupError(status.reason)
        client = await open_client(host)

        def find() -> list[MarkedRuntime]:
            try:
                with daemon_errors(SessionSetupError, "Could not list the containers"):
                    # Sparse, because otherwise each container costs a request of its own.
                    containers = client.containers.list(
                        all=True, filters={"label": OWNER_LABEL}, sparse=True
                    )
                return [_marked(container) for container in containers]
            finally:
                close_client(client)

        return await call_in_thread(find)

    @classmethod
    async def kill(
        cls, connection: docker.DockerClient, locator: str, *, stop_timeout: int | None = None
    ) -> None:
        """Stop and remove one container.

        Args:
            connection: The Docker SDK client.
            locator: The container name or ID.
            stop_timeout: The number of seconds the container has to exit on `SIGTERM`; `None` for
                `STOP_TIMEOUT_SECONDS`.
        """

        def find() -> Container | None:
            try:
                return connection.containers.get(locator)
            except NotFound:
                logger.debug("Container %r is already gone", locator)
                return None

        await cls._remove(find, stop_timeout)

    @staticmethod
    async def _remove(find: Callable[[], Container | None], stop_timeout: int | None) -> None:
        """Stop and remove a container, letting the removal end if the caller is cancelled.

        A removal left running can make a retry of the release fail while it lasts. Still, a
        cancelled caller waits only for the stop timeout and `SETTLE_SECONDS`, because the SDK
        may wait very long for a host that stopped answering.

        Args:
            find: A blocking call that returns the container, or `None` if there is none to remove.
            stop_timeout: The number of seconds the container has to exit on `SIGTERM`; `None` for
                `STOP_TIMEOUT_SECONDS`.
        """
        seconds = STOP_TIMEOUT_SECONDS if stop_timeout is None else stop_timeout

        def remove() -> None:
            container = find()
            if container is not None:
                remove_container(container, seconds)

        await settled(call_in_thread(remove), grace=SETTLE_SECONDS + seconds)

    @classmethod
    def recorded_locator(cls, data: dict[str, Any]) -> str:
        """Return the container ID recorded in session data.

        Args:
            data: The session data from the registry record.

        Returns:
            The container ID, empty until the session is activated. The name isn't used, because it
            only states what creation intended.
        """
        return str(data["container_id"])

    @classmethod
    async def release(
        cls,
        transport: Transport,
        registry: SessionRegistry,
        handle_id: str,
        data: dict[str, Any],
        client: docker.DockerClient | None = None,
    ) -> None:
        """Release the container recorded for a session, by ID or by claimed name.

        A container is removed only if it has exactly the recorded ID, or the claimed name if no ID
        is recorded, and carries this handle's label; any other is left alone.

        Args:
            transport: Not used; Docker is reached through its SDK.
            registry: The registry holding the session record.
            handle_id: The owning session handle.
            data: The session data from the registry record.
            client: The Docker client to use; one is opened for the record's host when omitted.

        Raises:
            SessionSetupError: If the recorded ownership metadata or stop timeout is malformed, or
                the daemon can't be reached.
        """
        runtime = cls._recorded_runtime(data)
        container_id = cls.recorded_locator(data)
        if runtime.state is ResourceState.RELEASED:
            return
        if runtime.needs_release:
            stop_timeout = recorded_stop_timeout(data)
            # The caller still uses a client it passed in, so only one opened here is closed.
            opened = nullcontext(client) if client is not None else cls.connection(data, transport)
            async with opened as connection:
                logger.debug(
                    "Removing container %r of session %r",
                    container_id or runtime.locator,
                    handle_id,
                )
                reference = container_id or runtime.locator
                find = partial(owned_container, connection, reference, handle_id)
                await cls._remove(find, stop_timeout)
        cls.persist(registry, handle_id, runtime.released())


def _marked(container: Container) -> MarkedRuntime:
    """Return what a labelled container of a sparse list says about its session."""
    attrs: dict[str, Any] = container.attrs
    labels: dict[str, str] = attrs.get("Labels") or {}
    names: list[str] = attrs.get("Names") or []
    # A link to the container adds a name such as `/other/alias`.
    name = next((name[1:] for name in names if "/" not in name[1:]), str(container.id))
    data = {
        "container_id": str(container.id),
        "image": str(attrs.get("Image") or ""),
        "stop_timeout": STOP_TIMEOUT_SECONDS,
        "runtime": OwnedResource(name, ResourceState.OWNED).to_dict(DockerRuntime.locator_key),
    }
    # One that has exited counts as present too.
    return MarkedRuntime(labels.get(OWNER_LABEL, ""), name, data, status=RuntimeStatus.PRESENT)


def owned_container(
    client: docker.DockerClient, reference: str, handle_id: str
) -> Container | None:
    """Return the container a session created under an ID or a name, if there is one.

    Docker resolves a reference by name or by ID prefix, so the container found must have
    exactly that ID or name, and carry the session's label to prove the session created it.

    Args:
        client: The Docker SDK client.
        reference: The recorded container ID, or the container name the session claimed.
        handle_id: The owning session handle.

    Returns:
        The container, or `None` if no container the session owns has the ID or name.
    """
    try:
        container = client.containers.get(reference)
    except NotFound:
        logger.debug("Container %r of session %r does not exist", reference, handle_id)
        return None
    config: dict[str, Any] = container.attrs.get("Config") or {}
    labels: dict[str, str] = config.get("Labels") or {}
    is_exact = reference in {container.id, container.name}
    if not is_exact or labels.get(OWNER_LABEL) != handle_id:
        logger.warning(
            "Leaving container %r in place: its ID, name, or label does not match session %r",
            reference,
            handle_id,
        )
        return None
    return container


def remove_container(container: Container, stop_timeout: int) -> None:
    """Stop and remove a container, unless it is already gone.

    Its anonymous volumes go with it, because nothing else names them. Named volumes stay.

    Args:
        container: The container to remove.
        stop_timeout: The number of seconds it has to exit on `SIGTERM` before Docker kills it.
    """
    try:
        container.stop(timeout=stop_timeout)
        container.remove(v=True)
    except NotFound:
        logger.debug("Container %r is already gone", container.id)


def container_arguments(options: ContainerOptions) -> dict[str, Any]:
    """Convert container options into arguments of the Docker SDK.

    A terminal is allocated unless `extra` says otherwise, because a shell that is the main
    process of the container exits at once without one.

    Args:
        options: The options of the container.

    Returns:
        The keyword arguments for `containers.run`, without those that Diavlos sets itself.
    """
    fields: dict[str, Any] = {
        "environment": None if options.environment is None else dict(options.environment),
        "working_dir": options.working_dir,
        "user": options.user,
        "command": _words(options.command),
        "entrypoint": _words(options.entrypoint),
        "mem_limit": options.mem_limit,
        "nano_cpus": None if options.cpus is None else round(options.cpus * 1_000_000_000),
        "device_requests": None
        if options.gpus is None
        else [
            DeviceRequest(
                count=-1 if options.gpus == "all" else options.gpus, capabilities=[["gpu"]]
            )
        ],
        "devices": list(options.devices) or None,
        "network": options.network,
    }
    # Docker refuses these pairs, so an argument in `extra` replaces its counterpart.
    for argument, replaced in (
        ("network_mode", "network"),
        ("cpu_period", "nano_cpus"),
        ("cpu_quota", "nano_cpus"),
    ):
        if options.extra.get(argument) is not None:
            fields[replaced] = None
    given = {name: value for name, value in fields.items() if value is not None}
    return {"tty": True, **given, **options.extra}


def _words(command: str | Sequence[str] | None) -> str | list[str] | None:
    """Return a command in a form the Docker SDK takes.

    Args:
        command: A command line, or the words of a command.

    Returns:
        The command line, which the SDK splits into words, or a list of the words.
    """
    return command if command is None or isinstance(command, str) else list(command)


def volumes(mounts: Sequence[ResolvedMount]) -> dict[str, dict[str, str]]:
    """Convert resolved host mounts into Docker bind specifications.

    Args:
        mounts: The resolved mounts owned by the session.

    Returns:
        The Docker SDK `volumes` mapping, binding each staged host path.
    """
    return {
        mount.host_path: {"bind": mount.spec.target_path, "mode": mount.spec.access.value}
        for mount in mounts
    }
