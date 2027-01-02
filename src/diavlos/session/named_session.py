# SPDX-License-Identifier: Apache-2.0
"""The base class of sessions that a terminal multiplexer keeps under a session name."""

import logging
import secrets
from typing import Any, Self, cast

from diavlos.automatic_request import AutomaticRequest
from diavlos.forward import ForwardManager, ReverseForwardManager
from diavlos.mount import MountManager
from diavlos.registry import SessionRegistry
from diavlos.registry.records import SessionResourceData
from diavlos.runtime.named_runtime import NamedRuntime
from diavlos.transport import Transport

from .spooled_session import SpooledSession

logger = logging.getLogger(__name__)


class NamedSessionData(SessionResourceData, total=True):
    """Registry data for a session with a name."""

    handle_id: str
    host: str | None
    session_name: str
    workspace: str


class NamedSession(SpooledSession):
    """A session that the caller names, such as a tmux or screen session.

    Attributes:
        transport: The transport object for shell and file operations.
        handle_id: The unique handle identifier for the session.
        host: The host string, such as `user@address`, or `None` for local.
        session_name: The name of the tmux or screen session.
        workspace: The path to the workspace directory on the remote host.
        registry: The session registry instance for persistence.
    """

    session_name: str
    workspace: str

    def __init__(
        self,
        transport: Transport,
        *,
        handle_id: str,
        host: str | None,
        session_name: str,
        workspace: str,
        registry: SessionRegistry,
        mount_manager: MountManager | None = None,
        forward_manager: ForwardManager | None = None,
        reverse_forward_manager: ReverseForwardManager | None = None,
    ) -> None:
        """Initialize the session.

        Args:
            transport: The transport object for shell and file operations.
            handle_id: The unique handle identifier for the session.
            host: The host string, such as `user@address`, or `None` for local.
            session_name: The name of the tmux or screen session.
            workspace: The path to the workspace directory on the remote host.
            registry: The session registry instance for persistence.
            mount_manager: The manager of the session's mounts, or `None` to build one.
            forward_manager: The manager of the session's port forwards, or `None` to build one.
            reverse_forward_manager: The manager of the session's reverse port forwards, or `None`
                to build one.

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
        self.session_name = session_name
        self.workspace = workspace

    @classmethod
    async def from_registry_data(
        cls, data: dict[str, Any], transport: Transport, registry: SessionRegistry
    ) -> Self:
        """Reconstruct a session from registry data.

        Args:
            data: The dictionary of data associated with the session.
            transport: The transport object for shell and file operations.
            registry: The session registry instance for persistence.

        Returns:
            A new instance of the session class.
        """
        session = cls(
            transport,
            handle_id=data["handle_id"],
            host=data.get("host"),
            session_name=data["session_name"],
            workspace=data["workspace"],
            registry=registry,
        )
        await session._reconcile_resources()
        return session

    def runtime_data(self) -> dict[str, Any]:
        """Return the session name this session owns.

        Returns:
            The session data naming the runtime, and the handle, which proves its owner.
        """
        return {"handle_id": self.handle_id, "session_name": self.session_name}

    async def run_cmd(self, command: str) -> str:
        """Send a command to the session's shell without waiting for it to finish.

        Args:
            command: The command string to send.

        Returns:
            A confirmation message.

        Raises:
            SessionExecutionError: If the session ends before it takes the command.
            TransportError: If the command can't be sent.
        """
        logger.debug("Sending a command to session %r", self.handle_id)
        await self._deliver(command)
        return f"Command sent to {self.session_type} session: {self.session_name}"

    @classmethod
    def _automatic_name(cls, request: AutomaticRequest) -> str:
        """Return the name that the caller chose, or else a random one.

        Args:
            request: The arguments of the automatic creation.

        Raises:
            SessionNameError: If the name isn't valid.
        """
        name = request.session_name or f"diavlos-{secrets.token_hex(4)}"
        cast("type[NamedRuntime]", cls.runtime_class).validate_session_name(name)
        return name
