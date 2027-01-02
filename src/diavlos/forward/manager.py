# SPDX-License-Identifier: Apache-2.0
"""Preparing, checking, and releasing the port forwards one session owns.

A forward is an SSH master running on the caller's machine that offers a port of the session
locally. `diavlos.forward.tunnel` holds the master lifecycle that forwards share with reverse
forwards.

A session on the local machine already reaches its own ports, so it owns no tunnel: its
forwards resolve to the port itself and there is nothing to release.
"""

import socket
from collections.abc import Sequence
from dataclasses import replace
from typing import ClassVar

from diavlos.exceptions import ForwardConfigurationError, ForwardSetupError
from diavlos.forward.models import DEFAULT_TARGET_HOST, ForwardSpec, ResolvedForward
from diavlos.forward.records import parse_forwards
from diavlos.forward.tunnel import TunnelManager
from diavlos.transport.ssh_transport import binding_address


class ForwardManager(TunnelManager[ResolvedForward]):
    """The port forwards of one session on the caller's machine.

    The session record, not this object, holds the forwards: every method reads them from
    the record under the session's resource lock, so several objects built for one session
    see each other's changes.
    """

    _record_key: ClassVar[str] = "forwards"
    _noun: ClassVar[str] = "forward"
    _resource_type: ClassVar[str] = "forward"
    _socket_prefix: ClassVar[str] = "fwd"

    @staticmethod
    def validate_specs(specs: Sequence[ForwardSpec]) -> None:
        """Reject a set of forwards that can't all be offered at once.

        Args:
            specs: The declared forwards.

        Raises:
            ForwardConfigurationError: If two forwards ask for the same local port.
        """
        requested = [spec.caller_port for spec in specs if spec.caller_port is not None]
        if len(requested) != len(set(requested)):
            msg = "Two forwards cannot ask for the same local port"
            raise ForwardConfigurationError(msg)

    def resolve(
        self, specs: Sequence[ForwardSpec], *, published: bool = False
    ) -> list[ResolvedForward]:
        """Choose the local port for each forward, before anything is started.

        Resolution is separate from establishing the tunnel because a Docker session must
        know which ports to publish before its container exists. Nothing is recorded.

        A forward without a `caller_port` gets a free port. The exception is a session on the
        local machine whose runtime publishes no ports: nothing would listen on a free port,
        so the forward is offered on its `session_port` and can name no other local port or
        `target_host`.

        Args:
            specs: The declared forwards.
            published: `True` if the runtime publishes each forward's port itself; `False`
                otherwise.

        Returns:
            The forwards, planned and with their local ports chosen.

        Raises:
            ForwardConfigurationError: If two forwards ask for the same local port, one asks for a
                port the session already forwards, or one needs a tunnel that a local session
                doesn't have.
            ForwardSetupError: If a free local port can't be found, or a tunnel has nowhere private
                to keep its control socket.
        """
        wanted = list(specs)
        if self.host is None and not published:
            wanted = [self._on_own_port(spec) for spec in specs]
        self.validate_specs(wanted)
        taken = {forward.caller_port for forward in self.items}
        for spec in wanted:
            if spec.caller_port in taken:
                msg = f"Local port {spec.caller_port} is already forwarded by this session"
                raise ForwardConfigurationError(msg)
        directory = self._control_directory()

        resolved: list[ResolvedForward] = []
        chosen = taken | {spec.caller_port for spec in wanted if spec.caller_port is not None}
        for spec, want in zip(specs, wanted, strict=True):
            caller_port = want.caller_port if want.caller_port is not None else _free_port(chosen)
            chosen.add(caller_port)
            control_path = ""
            if directory is not None:
                control_path = self._control_path(directory, caller_port)
            resolved.append(ResolvedForward(spec, caller_port, control_path))
        return resolved

    @staticmethod
    def _on_own_port(spec: ForwardSpec) -> ForwardSpec:
        """Name the session's own port as the local port of a forward without a tunnel.

        Args:
            spec: The declared forward of a session on the local machine.

        Returns:
            The specification, with its `session_port` as the `caller_port`.

        Raises:
            ForwardConfigurationError: If the forward names another local port or target
                host, where nothing would listen.
        """
        if (
            spec.caller_port not in {None, spec.session_port}
            or spec.target_host != DEFAULT_TARGET_HOST
        ):
            msg = (
                f"A local session reaches {spec.target_host}:{spec.session_port} without a tunnel, "
                "so it cannot be offered on another local address"
            )
            raise ForwardConfigurationError(msg)
        return replace(spec, caller_port=spec.session_port)

    def _parse(self, raw: object) -> list[ResolvedForward]:
        """Decode the recorded forwards.

        Args:
            raw: The serialized collection, or `None` for an unrecorded collection.

        Returns:
            The recorded forwards.
        """
        return parse_forwards(raw)

    async def _add_forwarding(self, tunnel: ResolvedForward) -> ResolvedForward:
        """Ask a started master to offer the forward's local port.

        Args:
            tunnel: The forward whose master is running.

        Returns:
            The forward, unchanged.
        """
        target_host, target_port = tunnel.target
        binding = f"127.0.0.1:{tunnel.caller_port}:{binding_address(target_host)}:{target_port}"
        await self._run_ssh(self._control_command(tunnel, "forward", "-L", binding))
        return tunnel

    def _endpoint(self, tunnel: ResolvedForward) -> object:
        """Return the address and port a forward's tunnel connects to.

        Args:
            tunnel: A recorded forward.

        Returns:
            The forward's target.
        """
        return tunnel.target

    def _start_failure(self, tunnel: ResolvedForward) -> str:
        """Describe a forward that couldn't be established.

        Args:
            tunnel: The forward.

        Returns:
            The error message.
        """
        return (
            f"Could not forward local port {tunnel.caller_port} to "
            f"{tunnel.spec.target_host}:{tunnel.spec.session_port}"
        )


def _free_port(taken: set[int]) -> int:
    """Return a local port nothing is listening on.

    The probe socket is closed before the port is returned, so another process can take the
    port first. The forward then fails to bind, and starting it raises an error.

    Args:
        taken: The ports already chosen for this session.

    Returns:
        The chosen port.

    Raises:
        ForwardSetupError: If no free port could be found.
    """
    for _ in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port not in taken:
            return int(port)
    msg = "Could not find a free local port for a forward"
    raise ForwardSetupError(msg)
