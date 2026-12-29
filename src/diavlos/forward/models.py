# SPDX-License-Identifier: Apache-2.0
"""Typed models for session-owned port forwards."""

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import cast

from diavlos.exceptions import ForwardConfigurationError
from diavlos.registry.resources import ResourceState, require_fields

DEFAULT_TARGET_HOST = "127.0.0.1"
"""Address a forward reaches its port at unless the caller names another."""

_HOST = re.compile(r"(?!-)[^\s/\[\]\x00-\x1f\x7f-\x9f]+")


class ForwardHealth(StrEnum):
    """Observed health states for a session-owned port forward."""

    HEALTHY = "healthy"
    ABSENT = "absent"


def _validate_port(name: str, value: object) -> int:
    """Check that a value names a usable TCP port.

    Args:
        name: The field name used in error messages.
        value: The candidate port.

    Returns:
        The port.

    Raises:
        ForwardConfigurationError: If the value isn't a port number.
    """
    max_port = 65535
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= max_port:
        msg = f"{name} must be between 1 and {max_port}: {value!r}"
        raise ForwardConfigurationError(msg)
    return value


def _validate_host(name: str, value: object) -> None:
    """Check that a value is one address that ssh reads as such.

    ssh separates an address from its port with a colon, so `db:5432` would name no host that
    exists. Only an IPv6 address has colons, which ssh takes in brackets that Diavlos adds.

    Args:
        name: The field name used in error messages.
        value: The candidate address.

    Raises:
        ForwardConfigurationError: If the value isn't a string, is empty or an option, contains
            whitespace, a control character, a slash, or a bracket, or has a colon but isn't an
            IPv6 address.
    """
    if not isinstance(value, str) or not _HOST.fullmatch(value) or not _is_one_address(value):
        msg = f"{name} must be a non-option address without a port: {value!r}"
        raise ForwardConfigurationError(msg)


def _is_one_address(value: str) -> bool:
    """Return whether a value has no colon, or is an IPv6 address."""
    try:
        return ":" not in value or bool(ipaddress.IPv6Address(value))
    except ValueError:
        return False


def validate_listen_address(value: str) -> None:
    """Check that a tunnel's listening address on the session's host is a single address.

    Diavlos listens on loopback for a tmux or dtach session and on the container's gateway
    for a Docker one, never on a name or a wildcard. A wildcard such as `0.0.0.0` would
    expose a port of the caller's machine to every network the session's host is on, where
    its sshd allows the client to choose the address.

    Args:
        value: The candidate address.

    Raises:
        ForwardConfigurationError: If the value isn't an IP address, or is unspecified or multicast.
    """
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        address = None
    if address is None or address.is_unspecified or address.is_multicast:
        msg = f"remote_host must be a single unicast IP address: {value!r}"
        raise ForwardConfigurationError(msg)


def _recorded_spec(data: Mapping[str, object], noun: str) -> Mapping[str, object]:
    """Return the serialized specification a recorded tunnel was resolved from.

    Args:
        data: The serialized resolved tunnel.
        noun: The noun for the tunnel in error messages.

    Returns:
        The serialized specification.

    Raises:
        ForwardConfigurationError: If the specification isn't a mapping.
    """
    spec_data = data["spec"]
    if not isinstance(spec_data, Mapping):
        msg = f"spec must be a serialized {noun} specification"
        raise ForwardConfigurationError(msg)
    return cast("Mapping[str, object]", spec_data)


def _recorded_tunnel(data: Mapping[str, object]) -> tuple[str, ResourceState]:
    """Return the control socket and acquisition state of a recorded tunnel.

    Args:
        data: The serialized resolved tunnel.

    Returns:
        The control path, empty when the tunnel owns none, and the resource state.

    Raises:
        ForwardConfigurationError: If either field is malformed.
    """
    control_path = data["control_path"]
    state = data["state"]
    if not isinstance(control_path, str):
        msg = "control_path must be a string"
        raise ForwardConfigurationError(msg)
    if not isinstance(state, str):
        msg = "state must be a string"
        raise ForwardConfigurationError(msg)
    try:
        return control_path, ResourceState(state)
    except ValueError as exc:
        msg = f"state must be a valid resource state: {state!r}"
        raise ForwardConfigurationError(msg) from exc


@dataclass(frozen=True, slots=True, kw_only=True)
class ForwardSpec:
    """What a caller asks for: a port of the session, reachable locally.

    The fields are keyword-only, because `ReverseForwardSpec` has its ports in the other order.

    Attributes:
        remote_port: The port to reach inside the session.
        local_port: The port to offer it on locally. If `None`, takes a free one, or `remote_port`
            for a tmux or dtach session on the local machine, which accepts no other.
        target_host: The address the port is reached at from the session's host.
    """

    remote_port: int
    local_port: int | None = None
    target_host: str = DEFAULT_TARGET_HOST

    def __post_init__(self) -> None:
        """Validate the ports and the address they are reached at.

        Raises:
            ForwardConfigurationError: If a port or the address is unusable.
        """
        _validate_port("remote_port", self.remote_port)
        if self.local_port is not None:
            _validate_port("local_port", self.local_port)
        _validate_host("target_host", self.target_host)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible forward specification.

        Returns:
            The specification as ports and address.
        """
        return {
            "remote_port": self.remote_port,
            "local_port": self.local_port,
            "target_host": self.target_host,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "ForwardSpec":
        """Restore a forward specification from its serialized representation.

        Args:
            data: The serialized forward specification.

        Returns:
            The restored specification.

        Raises:
            ForwardConfigurationError: If a field is missing or invalid.
        """
        fields = ("remote_port", "local_port", "target_host")
        require_fields(data, fields, "forward", ForwardConfigurationError)
        local_port = data["local_port"]
        target_host = data["target_host"]
        if not isinstance(target_host, str):
            msg = "target_host must be a string"
            raise ForwardConfigurationError(msg)
        return cls(
            remote_port=_validate_port("remote_port", data["remote_port"]),
            local_port=None if local_port is None else _validate_port("local_port", local_port),
            target_host=target_host,
        )


@dataclass(frozen=True, slots=True)
class ResolvedForward:
    """A forward specification resolved to the local port it is offered on.

    A session on the local machine reaches its own ports already, so it owns no tunnel and
    its `control_path` is empty. A session on a remote host owns one SSH master per
    forward, named by that path so a later process can check or close it.

    The tunnel connects to the spec's address unless the session reaches the port
    somewhere else, such as the port a Docker host publishes it on.

    Attributes:
        spec: The specification that the caller asked for.
        local_port: The port the forward is offered on locally.
        control_path: The control socket of the SSH master carrying it, empty when none.
        state: How far acquisition of the forward got.
        connect_host: The address the tunnel connects to instead of `spec.target_host`.
        connect_port: The port the tunnel connects to instead of `spec.remote_port`.
    """

    spec: ForwardSpec
    local_port: int
    control_path: str = ""
    state: ResourceState = ResourceState.PLANNED
    connect_host: str | None = None
    connect_port: int | None = None

    def __post_init__(self) -> None:
        """Validate the resolved ports and address, and normalize the lifecycle state.

        Raises:
            ForwardConfigurationError: If a port or the address is unusable.
        """
        _validate_port("local_port", self.local_port)
        if self.connect_host is not None:
            _validate_host("connect_host", self.connect_host)
        if self.connect_port is not None:
            _validate_port("connect_port", self.connect_port)
        object.__setattr__(self, "state", ResourceState(self.state))

    @property
    def target(self) -> tuple[str, int]:
        """The address and port the tunnel connects to, as seen from the session's host.

        Returns:
            The connect overrides, or the spec's address and port where none is set.
        """
        host = self.connect_host if self.connect_host is not None else self.spec.target_host
        port = self.connect_port if self.connect_port is not None else self.spec.remote_port
        return host, port

    @property
    def tunnelled(self) -> bool:
        """Whether this forward is carried by an SSH master of its own.

        Returns:
            `True` if the forward owns a tunnel; `False` otherwise.
        """
        return bool(self.control_path)

    def at_control_path(self, control_path: str) -> "ResolvedForward":
        """Return the same forward with its control socket at another path.

        Args:
            control_path: The path to record.

        Returns:
            A copy with that path.
        """
        return replace(self, control_path=control_path)

    def in_state(self, state: ResourceState) -> "ResolvedForward":
        """Return the same forward recorded in another acquisition state.

        Args:
            state: The state to record.

        Returns:
            A copy in that state.
        """
        return replace(self, state=state)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible resolved forward.

        Returns:
            The resolved forward, including its ownership state.
        """
        return {
            "spec": self.spec.to_dict(),
            "local_port": self.local_port,
            "control_path": self.control_path,
            "state": self.state.value,
            "connect_host": self.connect_host,
            "connect_port": self.connect_port,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "ResolvedForward":
        """Restore a resolved forward from its serialized representation.

        Args:
            data: The serialized resolved forward.

        Returns:
            The restored resolved forward.

        Raises:
            ForwardConfigurationError: If a field is missing or invalid.
        """
        fields = ("spec", "local_port", "control_path", "state", "connect_host", "connect_port")
        require_fields(data, fields, "resolved forward", ForwardConfigurationError)
        spec_data = _recorded_spec(data, "forward")
        control_path, resource_state = _recorded_tunnel(data)
        connect_host = data["connect_host"]
        if connect_host is not None and not isinstance(connect_host, str):
            msg = "connect_host must be a string or null"
            raise ForwardConfigurationError(msg)
        connect_port = data["connect_port"]
        return cls(
            spec=ForwardSpec.from_dict(spec_data),
            local_port=_validate_port("local_port", data["local_port"]),
            control_path=control_path,
            state=resource_state,
            connect_host=connect_host,
            connect_port=(
                None if connect_port is None else _validate_port("connect_port", connect_port)
            ),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ReverseForwardSpec:
    """What a caller asks for: a port of the caller's machine, reachable from the session.

    The fields are keyword-only, because `ForwardSpec` has its ports in the other order.

    Attributes:
        local_port: The port on the caller's machine the session should reach.
        remote_port: The port to offer it on to the session, or `None` to let the session's host
            choose a free one.
        local_host: The address the port is reached at from the caller's machine.
    """

    local_port: int
    remote_port: int | None = None
    local_host: str = DEFAULT_TARGET_HOST

    def __post_init__(self) -> None:
        """Validate the ports and the address the local port is reached at.

        Raises:
            ForwardConfigurationError: If a port or the address is unusable.
        """
        _validate_port("local_port", self.local_port)
        if self.remote_port is not None:
            _validate_port("remote_port", self.remote_port)
        _validate_host("local_host", self.local_host)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible reverse forward specification.

        Returns:
            The specification as ports and address.
        """
        return {
            "local_port": self.local_port,
            "remote_port": self.remote_port,
            "local_host": self.local_host,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "ReverseForwardSpec":
        """Restore a reverse forward specification from its serialized representation.

        Args:
            data: The serialized reverse forward specification.

        Returns:
            The restored specification.

        Raises:
            ForwardConfigurationError: If a field is missing or invalid.
        """
        fields = ("local_port", "remote_port", "local_host")
        require_fields(data, fields, "reverse forward", ForwardConfigurationError)
        remote_port = data["remote_port"]
        local_host = data["local_host"]
        if not isinstance(local_host, str):
            msg = "local_host must be a string"
            raise ForwardConfigurationError(msg)
        return cls(
            local_port=_validate_port("local_port", data["local_port"]),
            remote_port=None if remote_port is None else _validate_port("remote_port", remote_port),
            local_host=local_host,
        )


@dataclass(frozen=True, slots=True)
class ResolvedReverseForward:
    """A reverse forward specification resolved to where the session reaches it.

    A session on the local machine reaches the caller's ports already, so it owns no tunnel,
    its `control_path` is empty, and it reaches the port at the spec's own address. A
    session on a remote host owns one SSH master per reverse forward, named by that path,
    which opens `remote_host:remote_port` on the session's host.

    Attributes:
        spec: The specification that the caller asked for.
        remote_port: The port the session reaches the caller's port at, or `None` until the
            session's host has chosen one.
        control_path: The control socket of the SSH master carrying it, empty when none.
        state: How far acquisition of the reverse forward got.
        remote_host: The address the session reaches the caller's port at, which the tunnel listens
            on.
    """

    spec: ReverseForwardSpec
    remote_port: int | None = None
    control_path: str = ""
    state: ResourceState = ResourceState.PLANNED
    remote_host: str = DEFAULT_TARGET_HOST

    def __post_init__(self) -> None:
        """Validate the resolved port and address, and normalize the lifecycle state.

        Raises:
            ForwardConfigurationError: If the port or address is unusable, or a tunnel
                would listen on anything but a single unicast IP address.
        """
        if self.remote_port is not None:
            _validate_port("remote_port", self.remote_port)
        _validate_host("remote_host", self.remote_host)
        if self.tunnelled:
            # Only a tunnel listens; a local session's address is the caller's own.
            validate_listen_address(self.remote_host)
        object.__setattr__(self, "state", ResourceState(self.state))

    @property
    def local_port(self) -> int:
        """The caller's port this reverse forward reaches, which identifies it.

        Returns:
            The spec's local port.
        """
        return self.spec.local_port

    @property
    def tunnelled(self) -> bool:
        """Whether this reverse forward is carried by an SSH master of its own.

        Returns:
            `True` if the reverse forward owns a tunnel; `False` otherwise.
        """
        return bool(self.control_path)

    def at_control_path(self, control_path: str) -> "ResolvedReverseForward":
        """Return the same reverse forward with its control socket at another path.

        Args:
            control_path: The path to record.

        Returns:
            A copy with that path.
        """
        return replace(self, control_path=control_path)

    def in_state(self, state: ResourceState) -> "ResolvedReverseForward":
        """Return the same reverse forward recorded in another acquisition state.

        Args:
            state: The state to record.

        Returns:
            A copy in that state.
        """
        return replace(self, state=state)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible resolved reverse forward.

        Returns:
            The resolved reverse forward, including its ownership state.
        """
        return {
            "spec": self.spec.to_dict(),
            "remote_port": self.remote_port,
            "control_path": self.control_path,
            "state": self.state.value,
            "remote_host": self.remote_host,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "ResolvedReverseForward":
        """Restore a resolved reverse forward from its serialized representation.

        Args:
            data: The serialized resolved reverse forward.

        Returns:
            The restored resolved reverse forward.

        Raises:
            ForwardConfigurationError: If a field is missing or invalid.
        """
        fields = ("spec", "remote_port", "control_path", "state", "remote_host")
        require_fields(data, fields, "resolved reverse forward", ForwardConfigurationError)
        spec_data = _recorded_spec(data, "reverse forward")
        control_path, resource_state = _recorded_tunnel(data)
        remote_port = data["remote_port"]
        remote_host = data["remote_host"]
        if not isinstance(remote_host, str):
            msg = "remote_host must be a string"
            raise ForwardConfigurationError(msg)
        return cls(
            spec=ReverseForwardSpec.from_dict(spec_data),
            remote_port=None if remote_port is None else _validate_port("remote_port", remote_port),
            control_path=control_path,
            state=resource_state,
            remote_host=remote_host,
        )
