# SPDX-License-Identifier: Apache-2.0
"""A Diavlos session backed by a GNU Screen session."""

import asyncio
import logging
import secrets
import shlex
from collections.abc import Sequence
from functools import cached_property
from typing import Any, Self, cast

from diavlos.automatic_request import AutomaticRequest
from diavlos.exceptions import SessionExecutionError
from diavlos.forward import ForwardSpec, ReverseForwardSpec
from diavlos.mount import MountSpec, SSHFSConfig
from diavlos.registry import SessionRegistry
from diavlos.runtime.screen import (
    ScreenRuntime,
    stuff_chunks,
)
from diavlos.session.lifecycle import create_session
from diavlos.session_type import SessionType
from diavlos.transport import Transport

from .named_session import NamedSession, NamedSessionData
from .session import Session
from .session_factory import register_session

logger = logging.getLogger(__name__)

_CHUNKS_IN_A_CALL = 5
"""Chunks of a line that one call types, so that the call fits in the 128 KiB that Linux allows for
an argument."""

_CAPTURE_POLLS = 30
"""Tenths of a second that screen has to write what a window shows."""

_WITHOUT_EMPTY_END = r"sed -e :a -e '/^\n*$/{$d;N;ba' -e '}'"
"""Prints a file without the empty lines at its end. screen writes the whole height of the window,
so these would otherwise take the place of the output."""

_NO_SHELL = "__DIAVLOS_NO_SHELL__"
"""What the host prints if the shell of the session has ended."""


class ScreenSessionData(NamedSessionData, total=True):
    """Registry data for a screen session."""


@register_session(SessionType.SCREEN)
class ScreenSession(NamedSession):
    """A Diavlos session backed by a GNU Screen session.

    Attributes:
        transport: The transport object for shell and file operations.
        handle_id: The unique handle identifier for the session.
        host: The host string, such as `user@address`, or `None` for local.
        session_name: The name of the screen session.
        workspace: The path to the workspace directory on the remote host.
        registry: The session registry instance for persistence.
    """

    registry_schema = ScreenSessionData
    runtime_class = ScreenRuntime
    automatic = True

    @cached_property
    def _typing(self) -> asyncio.Lock:
        """The lock that one line holds while its chunks are typed."""
        return asyncio.Lock()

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
    ) -> Self:
        """Create a new screen session and initialize the remote environment.

        Args:
            transport: The transport instance to use for session initialization.
            registry: The session registry instance for storing metadata.
            session_name: The name the screen session uses.
            workspace: The working directory the screen session starts in.
            host: The host string, such as `user@address`, or `None` for local.
            mounts: The caller directories the session mounts on the destination host.
            mount_config: The SSHFS configuration, required when `mounts` is non-empty.
            forwards: The ports of the session to make reachable on the caller's machine.
            reverse_forwards: The ports of the caller's machine to make reachable from the session.

        Returns:
            A newly created and initialized `ScreenSession` instance.

        Raises:
            ForwardConfigurationError: If two forwards or two reverse forwards ask for the same
                port, or a local session is asked for one that needs a tunnel.
            ForwardSetupError: If no local port or control socket is available for a forward.
            MountConfigurationError: If mounted creation has untyped configuration, or two
                targets are duplicate or nested.
            SessionSetupError: If the session name is invalid or setup fails.
        """
        runtime = ScreenRuntime(
            transport,
            registry,
            session_name=session_name,
            workspace=workspace,
            host=host,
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
            request: The arguments of the automatic creation.

        Returns:
            The arguments, with a random session name if the caller chose none.

        Raises:
            SessionNameError: If the name isn't valid.
            ValueError: If the caller chose a parent directory for the session root.
        """
        if request.session_root_parent is not None:
            msg = "screen does not support session_root_parent"
            raise ValueError(msg)
        name = request.session_name or f"diavlos-{secrets.token_hex(4)}"
        ScreenRuntime.validate_session_name(name)
        return {
            "session_name": name,
            "workspace": request.workspace,
            **request.resource_options(),
        }

    async def capture_output(self, *, lines: int = Session.DEFAULT_CAPTURE_LINES) -> str:
        """Capture the recent output of the screen session, without the empty rows after it.

        Args:
            lines: The maximum number of trailing lines to return.

        Returns:
            The captured output.

        Raises:
            ValueError: If `lines` isn't positive.
            SessionExecutionError: If the session is gone, or the output can't be read.
        """
        count = self._capture_lines(lines)
        runtime = cast("type[ScreenRuntime]", self.runtime_class)
        screen_dir = str(runtime.session_directory(self.handle_id))
        # A name of its own, so that no other capture reads or removes the file.
        capture_file = f"{screen_dir}/hardcopy-{secrets.token_hex(4)}"
        hardcopy = runtime.window_command(
            screen_dir, self.session_name, ("hardcopy", "-h", capture_file)
        )
        quoted = shlex.quote(capture_file)
        # screen writes the file after the command has returned, or never if the window is gone.
        command = (
            f"{hardcopy} && {{ screen_polls=0; "
            f'until [ -s {quoted} ] || [ "$screen_polls" -ge {_CAPTURE_POLLS} ]; do '
            "sleep 0.1; screen_polls=$((screen_polls + 1)); done; "
            f"sleep 0.1; [ -s {quoted} ] && {_WITHOUT_EMPTY_END} {quoted} | tail -n {count}; }}; "
            f'screen_status=$?; rm -f -- {quoted}; exit "$screen_status"'
        )
        try:
            return await self.transport.run(command)
        except Exception as exc:
            msg = f"Could not capture output from screen session {self.session_name!r}"
            raise SessionExecutionError(msg) from exc

    async def interactive_shell(self) -> None:
        """Attach the terminal to the screen session."""
        logger.debug("Attaching to session %r", self.handle_id)
        runtime = cast("type[ScreenRuntime]", self.runtime_class)
        screen_dir = str(runtime.session_directory(self.handle_id))
        # Not `exec SCREENDIR=...`, which takes the assignment for the name of the program.
        await self.transport.interactive(
            f"export SCREENDIR={shlex.quote(screen_dir)}; "
            f"exec {shlex.quote(runtime.executable)} -S {shlex.quote(self.session_name)} -r"
        )

    async def _send_line(self, line: str) -> None:
        r"""Type one line into the screen session's shell and press Enter.

        Screen `stuff` expands `$`, `^`, and `\\`, so those characters are escaped. Long lines are
        split into chunks because screen drops oversized `stuff` payloads silently. Lines that this
        object sends at the same time wait for each other, because the chunks of two lines would
        otherwise mix. screen also reports success for a window that is gone or has no shell, so
        the shell is checked first.

        Args:
            line: The shell line to send.

        Raises:
            SessionExecutionError: If the shell of the session has ended.
            TransportError: If screen fails.
        """
        runtime = cast("type[ScreenRuntime]", self.runtime_class)
        screen_dir = str(runtime.session_directory(self.handle_id))
        # One screen call for each chunk: `-X` takes everything after it as one command, so two
        # `stuff` payloads in one call type nothing while screen still exits 0. The Enter key is a
        # part of the text, so that a line which fits in one chunk arrives at once.
        chunks = stuff_chunks(f"{line}\r")
        condition = runtime.shell_condition(screen_dir)
        async with self._typing:
            for start in range(0, len(chunks), _CHUNKS_IN_A_CALL):
                batch = chunks[start : start + _CHUNKS_IN_A_CALL]
                typed = runtime.window_command(
                    screen_dir, self.session_name, *(("stuff", chunk) for chunk in batch)
                )
                output = await self.transport.run(
                    f"if {condition}; then {typed}; else printf {_NO_SHELL}; fi"
                )
                if output.strip() == _NO_SHELL:
                    msg = "Session ended before it took a line: its shell is gone"
                    raise SessionExecutionError(msg)
