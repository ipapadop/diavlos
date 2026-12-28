# SPDX-License-Identifier: Apache-2.0
"""How the ports of a Docker container are reached, at creation and while it runs."""

import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

import docker

from diavlos.concurrency import call_in_thread
from diavlos.exceptions import ForwardConfigurationError, ForwardSetupError, TransportError
from diavlos.forward.models import (
    DEFAULT_TARGET_HOST,
    ForwardSpec,
    ResolvedForward,
    ResolvedReverseForward,
    validate_listen_address,
)
from diavlos.transport import Transport

from .docker_errors import daemon_errors

PUBLISHED_HOST = "127.0.0.1"
"""Docker host address where a container publishes forwarded ports and tunnels reach them.

A tunnel to any other address goes directly to the container's own address instead.
"""


@dataclass(frozen=True)
class ContainerNetwork:
    """The network of one started container, inspected afresh by each call that needs it.

    A forward declared at creation reaches a port the container publishes. One added while the
    container runs reaches the container's own address, because a running container can't
    publish another port.

    Attributes:
        client: The Docker SDK client.
        container_id: The container to inspect.
        host: The host string, such as `user@address`, or `None` for the local daemon.
    """

    client: docker.DockerClient
    container_id: str
    host: str | None

    async def gateway(self) -> str:
        """Return the gateway address of the container's first network that has one.

        The container reaches its host at this address. A container that Diavlos creates is on
        Docker's default network, or on the one its options name. If it was attached to more
        networks later, the network that the daemon lists first supplies the gateway.

        Returns:
            The gateway's IP address.

        Raises:
            ForwardSetupError: If the container can't be inspected, or has no gateway that a reverse
                forward can listen on.
        """
        gateway = _first_network_field(
            await self._inspect(), "Gateway", "The container has no gateway to reach its host at"
        )
        try:
            validate_listen_address(gateway)
        except ForwardConfigurationError as exc:
            raise ForwardSetupError(str(exc)) from exc
        return gateway

    async def connect_declared(self, forwards: Sequence[ResolvedForward]) -> list[ResolvedForward]:
        """Point forwards declared at creation at the ports the container publishes.

        Args:
            forwards: The forwards bound before the container started.

        Returns:
            The forwards, unchanged for a local container, which needs no tunnel.

        Raises:
            ForwardSetupError: If the container can't be inspected or publishes no port for a
                forward.
        """
        if self.host is None or not forwards:
            return list(forwards)
        attrs = await self._inspect()
        return [_at_published_port(forward, attrs) for forward in forwards]

    async def connect_late(self, forwards: Sequence[ResolvedForward]) -> list[ResolvedForward]:
        """Point forwards added to the running container at its network address.

        Args:
            forwards: The forwards resolved to their local ports.

        Returns:
            The forwards, each connecting to the container port at its address.

        Raises:
            ForwardConfigurationError: If a forward names a `target_host`.
            ForwardSetupError: If the container is local, since no tunnel runs to it, or it can't be
                inspected or has no address on a network.
        """
        validate_forward_targets([forward.spec for forward in forwards])
        if self.host is None:
            msg = "A local Docker session's forwards must be declared when it is created"
            raise ForwardSetupError(msg)
        attrs = await self._inspect()
        return [_at_container_address(forward, attrs) for forward in forwards]

    async def connect_reverse(
        self, forwards: Sequence[ResolvedReverseForward]
    ) -> list[ResolvedReverseForward]:
        """Point reverse forwards at the gateway where the container reaches its host.

        Args:
            forwards: The reverse forwards of the container's session.

        Returns:
            The reverse forwards, each listening on the container's gateway.

        Raises:
            ForwardSetupError: If the container can't be inspected, or has no gateway that a reverse
                forward can listen on.
        """
        if not forwards:
            return []
        at_gateway = await self.reverse_retarget()
        return [at_gateway(forward) for forward in forwards]

    async def retarget(self) -> Callable[[ResolvedForward], ResolvedForward]:
        """Inspect the container once and return how to point its forwards at it now.

        Returns:
            `current_target` for the container's current state.

        Raises:
            ForwardSetupError: If the container can't be inspected.
        """
        return partial(current_target, attrs=await self._inspect())

    async def reverse_retarget(self) -> Callable[[ResolvedReverseForward], ResolvedReverseForward]:
        """Inspect the container once and return how to point its reverse forwards at it now.

        Returns:
            A function that makes a reverse forward listen on the container's gateway.

        Raises:
            ForwardSetupError: If the container can't be inspected, or has no gateway that a reverse
                forward can listen on.
        """
        gateway = await self.gateway()
        return lambda forward: replace(forward, remote_host=gateway)

    async def _inspect(self) -> dict[str, Any]:
        """Inspect the container, whose published ports and addresses change on restart.

        Returns:
            The container's inspection data.

        Raises:
            ForwardSetupError: If the container can't be inspected.
        """

        def inspect() -> dict[str, Any]:
            failure = f"Could not inspect container {self.container_id!r}"
            with daemon_errors(ForwardSetupError, failure):
                return self.client.containers.get(self.container_id).attrs

        return await call_in_thread(inspect)


def bind_declared(forwards: Sequence[ResolvedForward], *, local: bool) -> list[ResolvedForward]:
    """Point forwards at the ports a container will publish, as far as they are known.

    Args:
        forwards: The forwards resolved to their local ports.
        local: `True` if the container will run on the caller's machine; `False` otherwise.

    Returns:
        The forwards. A local container publishes each at its local port; a remote one's
        published ports are known only once it starts.
    """
    if not local:
        return list(forwards)
    return [
        replace(forward, connect_host=PUBLISHED_HOST, connect_port=forward.local_port)
        for forward in forwards
    ]


def current_target(forward: ResolvedForward, attrs: dict[str, Any]) -> ResolvedForward:
    """Point a forward at where the container's port is reached now.

    A tunnel to `PUBLISHED_HOST`, or with no recorded address, goes to the port Docker
    publishes. Any other goes to the container's own address, as for a forward added while it
    ran.

    Args:
        forward: A forward of the container's session.
        attrs: The container's current inspection data.

    Returns:
        The forward at its current target, unchanged if it owns no tunnel.

    Raises:
        ForwardSetupError: If the container, such as a stopped one, reports no target for the
            forward. The message holds only fixed text and a port number.
    """
    if not forward.tunnelled:
        return forward
    if forward.connect_host in {None, PUBLISHED_HOST}:
        return _at_published_port(forward, attrs)
    return _at_container_address(forward, attrs)


def require_removable_forward(forward: ResolvedForward) -> None:
    """Reject removing a forward published straight onto the caller's machine.

    Args:
        forward: The forward to remove.

    Raises:
        ForwardConfigurationError: If the forward has no tunnel to close; the container
            publishes its port until it stops.
    """
    if not forward.tunnelled:
        msg = (
            f"Local port {forward.local_port} is published by the container and is "
            "released only with the session"
        )
        raise ForwardConfigurationError(msg)


def require_reverse_forward_host(host: str | None) -> None:
    """Reject reverse forwards for a container on the local machine.

    Args:
        host: The host string of the container's session, or `None` for the local daemon.

    Raises:
        ForwardConfigurationError: If the container is local; no SSH connection would carry
            the reverse forwards, and a local container reaches the caller's ports only if
            they listen on its gateway.
    """
    if host is None:
        msg = (
            "A local Docker session takes no reverse forwards: no SSH connection would carry "
            "them. Have the service listen on the container's gateway instead."
        )
        raise ForwardConfigurationError(msg)


def validate_forward_targets(specs: Sequence[ForwardSpec]) -> None:
    """Reject a forward to anything but a port of the container.

    A Docker forward reaches the container through a port it publishes or through its
    network address, neither of which leads to another host.

    Args:
        specs: The declared forwards.

    Raises:
        ForwardConfigurationError: If a forward names a `target_host`.
    """
    for spec in specs:
        if spec.target_host != DEFAULT_TARGET_HOST:
            msg = (
                "A Docker session forwards ports of its container, so target_host must be "
                f"left at its default: {spec.target_host!r}"
            )
            raise ForwardConfigurationError(msg)


def validate_forward_network(arguments: Mapping[str, Any]) -> None:
    """Check that a container with forwards joins a network that gives it an address.

    Docker publishes no port, and names no gateway, for a container that shares the network of
    its host or of another container, or has none.

    Args:
        arguments: The Docker SDK arguments of a container that has forwards or reverse forwards.

    Raises:
        ForwardConfigurationError: If the container would have no address of its own.
    """
    network = arguments.get("network_mode") or arguments.get("network")
    if arguments.get("network_disabled"):
        network = "none"
    if network in {"host", "none"} or str(network).startswith("container:"):
        msg = f"A container on network {network!r} has no address of its own to forward ports for"
        raise ForwardConfigurationError(msg)


def published_ports(
    forwards: Sequence[ResolvedForward], *, local: bool
) -> dict[str, list[tuple[str, int | None]]]:
    """Return the port bindings a container needs for the forwards it serves.

    Args:
        forwards: The forwards resolved to their local ports.
        local: `True` if the container runs on the caller's machine; `False` otherwise. No tunnel
            reaches a local container, so each port must be published at the forward's local port.

    Returns:
        The Docker port bindings, keyed by the container port. Several forwards can reach one
        container port. A host port of `None` lets Docker choose a free one, which all tunnels to
        that container port share.
    """
    bindings: dict[str, list[tuple[str, int | None]]] = {}
    for forward in forwards:
        published = bindings.setdefault(f"{forward.spec.remote_port}/tcp", [])
        binding = (PUBLISHED_HOST, forward.local_port if local else None)
        if binding not in published:
            published.append(binding)
    return bindings


async def require_gateway_listener(
    transport: Transport, forward: ResolvedReverseForward, *, ss_executable: str
) -> None:
    """Confirm a reverse forward listens on the container's gateway, and only there.

    sshd can ignore the requested address and still report success. Under
    `GatewayPorts no`, it binds a remote forward to loopback, which the container can't
    reach. Under `GatewayPorts yes`, it binds the forward to every interface, which exposes
    a port of the caller's machine to the Docker host's whole network. This function
    therefore checks the Docker host's listeners.

    Args:
        transport: The transport reaching the Docker host.
        forward: A reverse forward, open on the Docker host.
        ss_executable: The program that lists the listeners.

    Raises:
        ForwardSetupError: If the listeners can't be listed, or the port doesn't listen on the
            gateway alone.
    """
    port = forward.remote_port
    command = shlex.join([ss_executable, "-ltnH", f"sport = :{port}"])
    try:
        output = await transport.run(command)
    except TransportError as exc:
        msg = f"Could not list the Docker host's listeners on port {port}"
        raise ForwardSetupError(msg) from exc
    local_address = 3  # column after the state and the two queue lengths
    # ss brackets an IPv6 address, as in `[fd00::1]:40621`.
    addresses = {
        fields[local_address].rsplit(":", 1)[0].removeprefix("[").removesuffix("]")
        for fields in (line.split() for line in output.splitlines())
        if len(fields) > local_address
    }
    if addresses == {forward.remote_host}:
        return
    listening = ", ".join(sorted(addresses)) or "no address"
    msg = (
        f"Remote port {port} listens on {listening}, not only on {forward.remote_host} where "
        "the container reaches its host; set `GatewayPorts clientspecified` in the Docker "
        "host's sshd_config"
    )
    raise ForwardSetupError(msg)


def _at_published_port(forward: ResolvedForward, attrs: dict[str, Any]) -> ResolvedForward:
    """Point a forward at the port the container publishes on its host.

    Args:
        forward: A forward of the container's session.
        attrs: The container's inspection data.

    Returns:
        The forward, connecting to the published port.

    Raises:
        ForwardSetupError: If the container doesn't publish the forward's port.
    """
    port = forward.spec.remote_port
    settings: dict[str, Any] = attrs.get("NetworkSettings") or {}
    ports: dict[str, list[dict[str, str]] | None] = settings.get("Ports") or {}
    for binding in ports.get(f"{port}/tcp") or []:
        host_port = binding.get("HostPort")
        if binding.get("HostIp") == PUBLISHED_HOST and host_port:
            return replace(forward, connect_host=PUBLISHED_HOST, connect_port=int(host_port))
    msg = f"The container publishes no host port for its port {port}"
    raise ForwardSetupError(msg)


def _at_container_address(forward: ResolvedForward, attrs: dict[str, Any]) -> ResolvedForward:
    """Point a forward at its port on the container's own address.

    Args:
        forward: A forward of the container's session.
        attrs: The container's inspection data.

    Returns:
        The forward, connecting to the container port at its address.

    Raises:
        ForwardSetupError: If the container has no address.
    """
    address = _first_network_field(
        attrs, "IPAddress", "The container has no network address to forward to"
    )
    return replace(forward, connect_host=address, connect_port=forward.spec.remote_port)


def _first_network_field(attrs: dict[str, Any], key: str, missing: str) -> str:
    """Return one address field of a container's first network that sets it.

    Args:
        attrs: The container's inspection data.
        key: The field of a network's settings, such as `IPAddress` or `Gateway`.
        missing: The error message if no network sets the field.

    Returns:
        The field's value.

    Raises:
        ForwardSetupError: If no network sets the field.
    """
    settings: dict[str, Any] = attrs.get("NetworkSettings") or {}
    networks: dict[str, dict[str, Any]] = settings.get("Networks") or {}
    for network in networks.values():
        value = network.get(key)
        if isinstance(value, str) and value:
            return value
    raise ForwardSetupError(missing)
