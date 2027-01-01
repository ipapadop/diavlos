# SPDX-License-Identifier: Apache-2.0
"""A session in a tmux session."""

import logging
import secrets
from collections.abc import Sequence
from typing import Any, Self, cast

from diavlos.automatic_request import AutomaticRequest
from diavlos.forward import ForwardManager, ForwardSpec, ReverseForwardManager, ReverseForwardSpec
from diavlos.mount import MountManager, MountSpec, SSHFSConfig
from diavlos.registry import SessionRegistry
from diavlos.registry.records import SessionResourceData
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.session.lifecycle import create_session
from diavlos.session_type import SessionType
from diavlos.transport import Transport

from .session import Session
from .session_factory import register_session
from .spooled_session import SpooledSession

logger = logging.getLogger(__name__)

_CLEAR_LINE = "\v\x15"
"""Ctrl+K and Ctrl+U, which delete what is after and before the cursor.

While a command runs, the terminal itself reads the line. It takes Ctrl+K as text, which Ctrl+U then
deletes with the rest, and keeps the complete lines that wait. In the vi mode of a shell, the text
after the cursor can stay.
"""


class TmuxSessionData(SessionResourceData, total=True):
    """Registry data for a tmux session."""

    handle_id: str
    host: str | None
    session_name: str
    workspace: str


@register_session(SessionType.TMUX)
class TmuxSession(SpooledSession):
    """A Diavlos session backed by a tmux session.

    Attributes:
        transport: The transport object for shell and file operations.
        handle_id: The unique handle identifier for the session.
        host: The host string, such as `user@address`, or `None` for local.
        session_name: The name of the tmux session.
        workspace: The path to the workspace directory on the remote host.
        registry: The session registry instance for persistence.
    """

    session_name: str
    workspace: str
    registry_schema = TmuxSessionData
    runtime_class = TmuxRuntime
    automatic = True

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
        """Initialize a new tmux session.

        Args:
            transport: The transport object for shell and file operations.
            handle_id: The unique handle identifier for the session.
            host: The host string, such as `user@address`, or `None` for local.
            session_name: The name of the tmux session.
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
        """Reconstruct a `TmuxSession` from registry data.

        Args:
            data: The dictionary of data associated with the session.
            transport: The transport object for shell and file operations.
            registry: The session registry instance for persistence.

        Returns:
            A new instance of `TmuxSession`.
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

    @classmethod
    async def create(
        cls,
        transport: Transport,
        registry: SessionRegistry,
        *,
        session_name: str,
        workspace: str,
        host: str | None = None,
        mounts: Sequence[MountSpec] = (),
        mount_config: SSHFSConfig | None = None,
        forwards: Sequence[ForwardSpec] = (),
        reverse_forwards: Sequence[ReverseForwardSpec] = (),
        session_root_parent: str | None = None,
    ) -> Self:
        """Create a new tmux session and initialize the remote environment.

        Args:
            transport: The transport instance to use for session initialization.
            registry: The session registry instance for storing metadata.
            session_name: The name the tmux session will use.
            workspace: The working directory the tmux session starts in.
            host: The host string, such as `user@address`, or `None` for local.
            mounts: The caller directories the session mounts on the destination host.
            mount_config: The SSHFS configuration, required when `mounts` is non-empty.
            forwards: The ports of the session to make reachable on the caller's machine.
            reverse_forwards: The ports of the caller's machine to make reachable from the session.
            session_root_parent: The absolute directory on the session host that will hold the
                session root, or `None` for `/tmp`. It must exist, and other users must not be able
                to replace what is in it. At most 64 bytes, with the quotes that a shell needs.

        Returns:
            A newly created and initialized `TmuxSession` instance.

        Raises:
            ForwardConfigurationError: If two forwards or two reverse forwards ask for the same
                port, or a local session is asked for one that needs a tunnel.
            ForwardSetupError: If no local port or control socket is available for a forward.
            MountConfigurationError: If mounted creation has untyped configuration, or two
                targets are duplicate or nested.
            SessionSetupError: If the session name is invalid or occupied, the parent directory of
                the session root isn't safe, or setup fails.
            ValueError: If `session_root_parent` isn't a usable absolute path.
        """
        runtime = TmuxRuntime(
            transport,
            registry,
            session_name=session_name,
            workspace=workspace,
            host=host,
            session_root_parent=session_root_parent,
        )
        handle_id = await create_session(
            runtime,
            specs=mounts,
            mount_config=mount_config,
            forwards=forwards,
            reverse_forwards=reverse_forwards,
        )
        return cls(
            transport,
            handle_id=handle_id,
            host=runtime.host,
            session_name=runtime.session_name,
            workspace=runtime.workspace,
            registry=registry,
        )

    @classmethod
    def automatic_options(cls, request: AutomaticRequest) -> dict[str, Any]:
        """Map the arguments of an automatic creation to those of `create()`.

        Args:
            request: What the caller asks for.

        Returns:
            The arguments, with a random session name.

        Raises:
            ValueError: If the parent directory of the session root is too long.
        """
        TmuxRuntime.validate_parent_length(request.session_root_parent)
        return {
            "session_name": f"diavlos-{secrets.token_hex(4)}",
            "workspace": request.workspace,
            "session_root_parent": request.session_root_parent,
            **request.resource_options(),
        }

    def runtime_data(self) -> dict[str, Any]:
        """Return the tmux session name this session owns.

        Returns:
            The session data naming the tmux session; its owner tag is the handle.
        """
        return {"handle_id": self.handle_id, "session_name": self.session_name}

    async def run_cmd(self, command: str) -> str:
        """Send a command to the tmux session's shell without waiting for it to finish.

        Args:
            command: The command string to send to the tmux session.

        Returns:
            A confirmation message.

        Raises:
            SessionExecutionError: If the session ends before it takes the command.
            TransportError: If the command can't be sent.
        """
        logger.debug("Sending a command to session %r", self.handle_id)
        await self._deliver(command)
        return f"Command sent to tmux session: {self.session_name}"

    async def capture_output(self, *, lines: int = Session.DEFAULT_CAPTURE_LINES) -> str:
        """Return what the original tmux pane shows and the end of its scrollback.

        Args:
            lines: The maximum number of scrollback lines to return. The lines of the visible pane
                are returned in addition to these.

        Returns:
            The captured output.

        Raises:
            ValueError: If `lines` isn't positive.
            TransportError: If the tmux session or its original pane is gone, or tmux fails.
        """
        count = self._capture_lines(lines)
        return await self.transport.run(
            self._tmux_command("capture-pane", "-p", "-S", f"-{count}", pane=True)
        )

    async def interactive_shell(self) -> None:
        """Attach the terminal to the tmux session."""
        logger.debug("Attaching to session %r", self.handle_id)
        runtime = cast("type[TmuxRuntime]", self.runtime_class)
        await self.transport.interactive(
            runtime.targeted_command(
                self.session_name, "attach", owner=self.handle_id, replace_shell=True
            )
        )

    async def _send_interrupt(self) -> None:
        """Press Ctrl+C in the tmux session's shell."""
        await self.transport.run(self._keys_command("C-c"))

    def _line_command(self, line: str) -> str:
        """Render typing one line into the tmux session's shell and pressing Enter.

        `_CLEAR_LINE` comes first, so that text a user typed without Enter doesn't become part of
        the line.

        `-l` keeps tmux from reading a line such as `Enter` as a key name, and `--` keeps it
        from reading one that starts with `-` as an option. The carriage return is the Enter
        key. It is part of the line, not a second argument, because tmux reads a `;` at the
        end of an argument as its own command separator.

        Args:
            line: The shell line to send.

        Returns:
            The command. It never waits for the shell, and not for long if tmux hangs.
        """
        send = self._keys_command("-l", "--", f"{_CLEAR_LINE}{line}\r")
        return cast("type[TmuxRuntime]", self.runtime_class).bounded(send)

    async def _send_line(self, line: str) -> None:
        """Type one line into the tmux session's shell and press Enter.

        Args:
            line: The shell line to send.
        """
        await self.transport.run(self._line_command(line))

    def _keys_command(self, *args: str) -> str:
        """Render `send-keys` for the shell, also while a person scrolls in the pane.

        Args:
            *args: The arguments following the target.

        Returns:
            The shell snippet running the command.
        """
        runtime = cast("type[TmuxRuntime]", self.runtime_class)
        return runtime.targeted_command(
            self.session_name, "send-keys", *args, owner=self.handle_id, pane=True, leave_mode=True
        )

    def _tmux_command(self, subcommand: str, *args: str, pane: bool = False) -> str:
        """Render a tmux command that targets exactly this session, by name and tag.

        Args:
            subcommand: The tmux command, such as `send-keys`.
            *args: The arguments following the target.
            pane: If `True`, targets the session's original pane. If `False`, targets the session.

        Returns:
            The shell snippet running the command.
        """
        runtime = cast("type[TmuxRuntime]", self.runtime_class)
        return runtime.targeted_command(
            self.session_name, subcommand, *args, owner=self.handle_id, pane=pane
        )
