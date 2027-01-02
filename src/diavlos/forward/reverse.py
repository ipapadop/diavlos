# SPDX-License-Identifier: Apache-2.0
"""Preparing, checking, and releasing the reverse port forwards one session owns.

A reverse forward makes a port of the caller's machine reachable from inside a session,
such as a message broker the session reports to. Like a forward, each is an SSH master of
its own running on the caller's machine. The master is started first and then asked through
its control socket to open the port on the session's host. The reply to that request names
the port when the host chooses it.

A session on the local machine already reaches the caller's ports, so it owns no tunnel: its
reverse forwards resolve to the port itself and there is nothing to release.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import ClassVar, TypeAlias

from diavlos.exceptions import ForwardConfigurationError, ForwardSetupError
from diavlos.forward.models import ResolvedReverseForward, ReverseForwardSpec
from diavlos.forward.records import parse_reverse_forwards
from diavlos.forward.tunnel import TunnelManager
from diavlos.registry import SessionRegistry
from diavlos.transport import LocalTransport
from diavlos.transport.ssh_transport import binding_address

ReverseForwardCheck: TypeAlias = Callable[[ResolvedReverseForward], Awaitable[None]]
"""Confirms a started reverse forward is reachable where the session expects it."""


class ReverseForwardManager(TunnelManager[ResolvedReverseForward]):
    """The reverse port forwards of one session on the caller's machine.

    The session record, not this object, holds the reverse forwards: every method reads
    them from the record under the session's resource lock, so several objects built for
    one session see each other's changes. Each is identified by the caller's port it reaches.
    """

    _record_key: ClassVar[str] = "reverse_forwards"
    _noun: ClassVar[str] = "reverse forward"
    _resource_type: ClassVar[str] = "reverse_forward"
    _socket_prefix: ClassVar[str] = "rfwd"

    def __init__(
        self,
        host: str | None,
        registry: SessionRegistry,
        handle_id: str,
        runner: LocalTransport | None = None,
        check: ReverseForwardCheck | None = None,
    ) -> None:
        """Initialize the manager for one session's reverse forwards.

        Args:
            host: The host string the session runs on, or `None` for the local machine.
            registry: The registry holding the session record.
            handle_id: The handle of the session whose reverse forwards this manages.
            runner: The transport running SSH on the caller's machine. Defaults to a local one.
            check: A coroutine function called with each reverse forward once it is open, raising if
                the session can't reach it. A failed check counts as a failure to open it. If
                `None`, nothing is checked.

        Raises:
            RegistryDataError: If the handle isn't a safe path component.
        """
        super().__init__(host, registry, handle_id, runner)
        self.check = check

    @staticmethod
    def validate_specs(specs: Sequence[ReverseForwardSpec]) -> None:
        """Reject a set of reverse forwards that can't all be offered at once.

        Args:
            specs: The declared reverse forwards.

        Raises:
            ForwardConfigurationError: If two reverse forwards reach the same local port,
                or ask for the same remote port.
        """
        caller_ports = [spec.caller_port for spec in specs]
        if len(caller_ports) != len(set(caller_ports)):
            msg = "Two reverse forwards cannot reach the same local port"
            raise ForwardConfigurationError(msg)
        session_ports = [spec.session_port for spec in specs if spec.session_port is not None]
        if len(session_ports) != len(set(session_ports)):
            msg = "Two reverse forwards cannot ask for the same remote port"
            raise ForwardConfigurationError(msg)

    def resolve(self, specs: Sequence[ReverseForwardSpec]) -> list[ResolvedReverseForward]:
        """Name each reverse forward's control socket, before anything is started.

        Nothing is recorded. A port the session's host chooses stays unresolved until the
        reverse forward is started.

        Args:
            specs: The declared reverse forwards.

        Returns:
            The reverse forwards, planned.

        Raises:
            ForwardConfigurationError: If two reverse forwards collide, one collides with
                a reverse forward the session already owns, or a local session asks for a
                remote port other than the local one.
            ForwardSetupError: If a tunnel has nowhere private to keep its control socket.
        """
        self.validate_specs(specs)
        owned = self.items
        taken_local = {forward.caller_port for forward in owned}
        taken_remote = {forward.session_port for forward in owned}
        for spec in specs:
            if spec.caller_port in taken_local:
                msg = f"Local port {spec.caller_port} is already forwarded back by this session"
                raise ForwardConfigurationError(msg)
            if spec.session_port is not None and spec.session_port in taken_remote:
                msg = f"Remote port {spec.session_port} is already taken by this session"
                raise ForwardConfigurationError(msg)
        directory = self._control_directory()

        if directory is None:
            for spec in specs:
                if spec.session_port not in {None, spec.caller_port}:
                    msg = (
                        "A session on the local machine reaches local port "
                        f"{spec.caller_port} as it is, so it cannot be offered on another"
                    )
                    raise ForwardConfigurationError(msg)
            return [
                ResolvedReverseForward(spec, spec.caller_port, session_host=spec.target_host)
                for spec in specs
            ]
        return [
            ResolvedReverseForward(
                spec,
                spec.session_port,
                self._control_path(directory, spec.caller_port),
            )
            for spec in specs
        ]

    def _parse(self, raw: object) -> list[ResolvedReverseForward]:
        """Decode the recorded reverse forwards.

        Args:
            raw: The serialized collection, or `None` for an unrecorded collection.

        Returns:
            The recorded reverse forwards.
        """
        return parse_reverse_forwards(raw)

    def _proven_open(self, tunnel: ResolvedReverseForward) -> bool:
        """Return whether a live master is known to carry this reverse forward's port.

        Besides being recorded owned, the reverse forward must have its port recorded.

        Args:
            tunnel: A recorded reverse forward.

        Returns:
            `True` if the record proves the port was opened; `False` otherwise.
        """
        return super()._proven_open(tunnel) and tunnel.session_port is not None

    async def _add_forwarding(self, tunnel: ResolvedReverseForward) -> ResolvedReverseForward:
        """Ask a started master to open the reverse forward's port, then check it.

        A port recorded earlier is asked for again, so a restarted reverse forward keeps
        the port the session was told about.

        Args:
            tunnel: The reverse forward whose master is running.

        Returns:
            The reverse forward, with the port the session's host opened.

        Raises:
            ForwardSetupError: If the session's host reports a port that isn't a number.
            TransportError: If the master doesn't open the port.
            Exception: Whatever `check` raised.
        """
        requested = tunnel.session_port if tunnel.session_port is not None else 0
        spec = tunnel.spec
        binding = (
            f"{binding_address(tunnel.listen_host)}:{requested}:"
            f"{binding_address(spec.target_host)}:{spec.caller_port}"
        )
        # Asked for port 0, the master prints the port the session's host chose.
        reported = await self._run_ssh(self._control_command(tunnel, "forward", "-R", binding))
        session_port = tunnel.session_port
        if session_port is None:
            try:
                session_port = int(reported.strip())
            except ValueError as exc:
                msg = f"The session's host reported an unreadable port {reported!r}"
                raise ForwardSetupError(msg) from exc
        opened = replace(tunnel, session_port=session_port)
        if self.check is not None:
            await self.check(opened)
        return opened

    def _endpoint(self, tunnel: ResolvedReverseForward) -> object:
        """Return the address a reverse forward listens on, on the session's host.

        Args:
            tunnel: A recorded reverse forward.

        Returns:
            The listening address.
        """
        return tunnel.listen_host

    def _start_failure(self, tunnel: ResolvedReverseForward) -> str:
        """Describe a reverse forward that couldn't be established.

        Args:
            tunnel: The reverse forward.

        Returns:
            The error message.
        """
        return (
            f"Could not forward local port {tunnel.spec.target_host}:{tunnel.caller_port} "
            "back to the session's host"
        )

    def _unknown_port_message(self, caller_port: int) -> str:
        """Describe a local port no reverse forward of this session reaches.

        Args:
            caller_port: The port asked for.

        Returns:
            The error message.
        """
        return f"No reverse forward of this session reaches local port {caller_port}"
