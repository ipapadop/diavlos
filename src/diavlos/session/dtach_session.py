# SPDX-License-Identifier: Apache-2.0
"""A session in a dtach process."""

import logging
import shlex
from collections.abc import Sequence
from typing import Any, NotRequired, Self, cast

from diavlos.automatic_request import AutomaticRequest
from diavlos.exceptions import SessionExecutionError, TransportError
from diavlos.forward import ForwardManager, ForwardSpec, ReverseForwardManager, ReverseForwardSpec
from diavlos.mount import MountManager, MountSpec, SSHFSConfig
from diavlos.registry import SessionRegistry
from diavlos.registry.records import SessionResourceData
from diavlos.runtime.dtach import (
    STOP_TIMEOUT_SECONDS,
    DtachPaths,
    DtachRuntime,
    interruptible,
)
from diavlos.session.lifecycle import create_session
from diavlos.session_type import SessionType
from diavlos.tools import Feature
from diavlos.transport import Transport

from .session import Session
from .session_factory import register_session_type
from .spooled_session import SpooledSession

logger = logging.getLogger(__name__)

READER_POLLS = 50
"""Tenths of a second that a new session has to start reading its FIFO."""

_NO_READER = "__DIAVLOS_NO_READER__"
"""What the host prints if nothing reads the FIFO."""


class DtachSessionData(SessionResourceData, total=True):
    """Registry data for a dtach session.

    A session derives its socket, FIFO, and log paths from its session root. Its record holds
    `keep_log`, not the log path.
    """

    handle_id: str
    host: str | None
    workspace: str
    keep_log: NotRequired[bool]
    stop_timeout: int


@register_session_type(SessionType.DTACH)
class DtachSession(SpooledSession):
    """A Diavlos session backed by a dtach process.

    Attributes:
        transport: The transport object for shell and file operations.
        handle_id: The unique handle identifier for the session.
        host: The host string, such as `user@address`, or `None` for local.
        workspace: The path to the workspace directory on the remote host.
        registry: The session registry instance for persistence.
        paths: The files the session runs on.
    """

    workspace: str
    paths: DtachPaths
    registry_schema = DtachSessionData
    runtime_class = DtachRuntime
    automatic = True

    def __init__(
        self,
        transport: Transport,
        *,
        handle_id: str,
        host: str | None,
        workspace: str,
        registry: SessionRegistry,
        keep_log: bool = False,
        mount_manager: MountManager | None = None,
        forward_manager: ForwardManager | None = None,
        reverse_forward_manager: ReverseForwardManager | None = None,
    ) -> None:
        """Initialize a dtach session.

        Args:
            transport: The transport object for shell and file operations.
            handle_id: The unique handle identifier, which every path of the session derives from.
            host: The host string, such as `user@address`, or `None` for local.
            workspace: The remote workspace directory.
            registry: The session registry instance.
            keep_log: `True` if the session appends its output to a log; `False` otherwise.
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
        self.workspace = workspace
        self.paths = DtachRuntime.session_paths(self.session_root, keep_log=keep_log)

    @property
    def socket_path(self) -> str:
        """The dtach socket on the session host.

        Returns:
            The socket path.
        """
        return self.paths.socket

    @property
    def fifo_path(self) -> str:
        """The FIFO the session's shell reads commands from.

        Returns:
            The FIFO path.
        """
        return self.paths.fifo

    @property
    def log_path(self) -> str | None:
        """The log the session appends its output to.

        Returns:
            The log path, or `None` if the session keeps no log.
        """
        return self.paths.log

    @classmethod
    async def from_registry_data(
        cls, data: dict[str, Any], transport: Transport, registry: SessionRegistry
    ) -> Self:
        """Reconstruct a `DtachSession` from registry data.

        Args:
            data: The dictionary of data associated with the session.
            transport: The transport object for shell and file operations.
            registry: The session registry instance for persistence.

        Returns:
            A new instance of `DtachSession`.
        """
        session = cls(
            transport,
            handle_id=data["handle_id"],
            host=data.get("host"),
            workspace=data["workspace"],
            registry=registry,
            keep_log=data.get("keep_log") is True,
        )
        await session._reconcile_resources()
        return session

    @classmethod
    async def create(
        cls,
        transport: Transport,
        registry: SessionRegistry,
        *,
        workspace: str,
        shell: str = "/bin/bash",
        host: str | None = None,
        keep_log: bool = False,
        mounts: Sequence[MountSpec] = (),
        mount_config: SSHFSConfig | None = None,
        forwards: Sequence[ForwardSpec] = (),
        reverse_forwards: Sequence[ReverseForwardSpec] = (),
        stop_timeout: int = STOP_TIMEOUT_SECONDS,
        session_root_parent: str | None = None,
        enter_workspace: bool = False,
    ) -> Self:
        """Create a new dtach session and initialize the remote environment.

        The socket, the FIFO, and any log live in `<session root>/dtach`, inside the
        session root `diavlos-session-<handle>` that creation makes with mode 0700; a
        root that isn't a directory of the session user with that mode is refused.

        Args:
            transport: The transport instance to use for session initialization.
            registry: The session registry instance for storing metadata.
            workspace: The working directory recorded for the session. The shell starts in it
                only if `enter_workspace` is `True`.
            shell: The shell the dtach process runs.
            host: The host string, such as `user@address`, or `None` for local.
            keep_log: If `True`, appends every line of the session's output to a log, enabling
                `capture_output()`. dtach keeps no scrollback of its own, so a session without a log
                has nothing to capture. The log grows without bound, and the `tee` that writes it
                makes the shell's stdout a pipe rather than a tty.
            mounts: The caller directories the session mounts on the destination host.
            mount_config: The SSHFS configuration, required when `mounts` is non-empty.
            forwards: The ports of the session to make reachable on the caller's machine.
            reverse_forwards: The ports of the caller's machine to make reachable from the session.
            stop_timeout: The number of whole seconds, zero or more, the dtach process has to exit
                on `SIGTERM` before it is sent `SIGKILL` when the session is released. It is
                recorded, so `release_incomplete_session()` and `reconcile()` in a later process use
                it too.
            session_root_parent: The absolute directory on the session host that holds the
                session root, or `None` for `/tmp`. It must exist, and other users must not be able
                to replace what is in it. At most 37 bytes, because it is
                part of the path of a socket.
            enter_workspace: If `True`, the shell starts in `workspace`, and creation fails if the
                directory can't be entered.

        Returns:
            A newly created and initialized `DtachSession` instance.

        Raises:
            ForwardConfigurationError: If two forwards or two reverse forwards ask for the same
                port, or a local session is asked for one that needs a tunnel.
            ForwardSetupError: If no local port or control socket is available for a forward.
            MountConfigurationError: If mounted creation has untyped configuration, or two
                targets are duplicate or nested.
            SessionSetupError: If the session root isn't private, its parent directory isn't safe,
                or setup fails.
            ValueError: If `stop_timeout` isn't a whole number of seconds, zero or more, or
                `session_root_parent` isn't a usable absolute path or is too long.
        """
        runtime = DtachRuntime(
            transport,
            registry,
            workspace=workspace,
            shell=shell,
            host=host,
            keep_log=keep_log,
            stop_timeout=stop_timeout,
            session_root_parent=session_root_parent,
            enter_workspace=enter_workspace,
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
            workspace=runtime.workspace,
            registry=registry,
            keep_log=keep_log,
        )

    @classmethod
    def automatic_options(cls, request: AutomaticRequest) -> dict[str, Any]:
        """Map the arguments of an automatic creation to those of `create()`.

        The session keeps a log only if `required_features` has `Feature.CAPTURE`, because the log
        makes the shell's stdout a pipe.

        Args:
            request: The arguments of the automatic creation.

        Returns:
            The arguments.

        Raises:
            ValueError: If the parent directory of the session root is too long.
        """
        DtachRuntime.validate_parent_length(request.session_root_parent)
        return {
            "workspace": request.workspace,
            "enter_workspace": True,
            "keep_log": Feature.CAPTURE in request.required_features,
            "session_root_parent": request.session_root_parent,
            **request.resource_options(),
        }

    def runtime_data(self) -> dict[str, Any]:
        """Return what locates this session's runtime when its record is gone.

        Returns:
            The handle and `keep_log`.
        """
        return {
            "handle_id": self.handle_id,
            "keep_log": self.log_path is not None,
        }

    async def send_command(self, command: str) -> str:
        """Write a command to the session's FIFO without waiting for it to finish.

        Args:
            command: The command string to send to the dtach session.

        Returns:
            A confirmation message.

        Raises:
            SessionExecutionError: If the session ends before it takes the command.
            TransportError: If the command can't be sent.
        """
        logger.debug("Sending a command to session %r", self.handle_id)
        await self._deliver(command)
        return f"Command sent to dtach session via FIFO: {self.fifo_path}"

    async def capture_output(self, *, lines: int = Session.DEFAULT_CAPTURE_LINES) -> str:
        """Return the tail of the log this session appends its output to.

        Args:
            lines: The maximum number of trailing lines to return.

        Returns:
            The captured output.

        Raises:
            ValueError: If `lines` isn't positive.
            SessionExecutionError: If the session keeps no log, or if its log can't be read.
        """
        count = self._capture_lines(lines)
        if self.log_path is None:
            msg = "This dtach session keeps no log; create it with keep_log=True to capture output"
            raise SessionExecutionError(msg)
        try:
            return await self.transport.run(f"tail -n {count} -- {shlex.quote(self.log_path)}")
        except TransportError as exc:
            msg = f"Could not read the log of dtach session {self.socket_path!r}"
            raise SessionExecutionError(msg) from exc

    async def attach(self) -> None:
        """Attach the terminal to the dtach session."""
        logger.debug("Attaching to session %r", self.handle_id)
        runtime = cast("type[DtachRuntime]", self.runtime_class)
        await self.transport.interactive(runtime.attach_command(self.socket_path))

    async def _send_interrupt(self) -> None:
        """Send `SIGINT` to the shell and to the command that it runs.

        Ctrl+C on the terminal would also end the `tail` that feeds the shell, and the session.
        """
        await DtachRuntime.interrupt(self._locating_data(), self.transport)

    async def _send_command_line(self, line: str) -> None:
        """Hand the shell a command that an interrupt can end.

        Args:
            line: The shell line to send.
        """
        await self._send_line(interruptible(line))

    async def _send_line(self, line: str) -> None:
        """Write one line of shell into the FIFO the session's shell reads from.

        Args:
            line: The shell line to send.

        Raises:
            SessionExecutionError: If nothing reads the FIFO, because the session has ended.
            TransportError: If the FIFO can't be opened.
        """
        output = await self.transport.run(self._write_command(line))
        if output.strip() == _NO_READER:
            msg = "Session ended before it took a line: nothing reads its FIFO"
            raise SessionExecutionError(msg)

    def _write_command(self, line: str) -> str:
        """Render writing one line into the FIFO without ever waiting for a reader.

        Over SSH, a cancellation ends only the local `ssh`, so a command that waits would stay on
        the host. Opening a FIFO to write blocks while nothing reads it, but on Linux opening it to
        read and write doesn't. That descriptor is a reader while the second one is opened, and is
        closed before the write, which then fails if the session doesn't read. A write into a full
        FIFO waits for the shell, and fails once that is gone.

        A session whose shell has ended gets no line. On macOS, `tail` can still read it, and would
        end the dtach process, which a release needs to find a job that still runs.

        Args:
            line: The shell line to send.

        Returns:
            A shell command that prints `_NO_READER` if nothing reads the FIFO.
        """
        fifo = shlex.quote(self.fifo_path)
        return (
            f"if [ -e {shlex.quote(self.paths.ended)} ]; then printf {_NO_READER}; exit 0; fi; "
            f"exec 3<>{fifo} && exec 4>>{fifo} 3>&- && {{ write_polls=0; "
            # In a subshell, because SIGPIPE ends the shell that writes.
            f"until (printf '%s\\n' {shlex.quote(line)} >&4) 2>/dev/null; do "
            f'if [ "$write_polls" -ge {READER_POLLS} ]; then printf {_NO_READER}; break; fi; '
            "sleep 0.1; write_polls=$((write_polls + 1)); done; }"
        )
