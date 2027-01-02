# SPDX-License-Identifier: Apache-2.0
"""Base class of the runtimes that a terminal multiplexer keeps under a session name."""

import shlex
from abc import abstractmethod
from typing import Any, ClassVar

from diavlos.registry import SessionRegistry
from diavlos.registry.resources import OwnedResource, ResourceState
from diavlos.transport import Transport

from .runtime import Runtime


class NamedRuntime(Runtime):
    """Runtime that the caller names, such as a tmux or screen session."""

    locator_key: ClassVar[str] = "session_name"

    def __init__(
        self,
        transport: Transport,
        registry: SessionRegistry,
        *,
        session_name: str,
        workspace: str,
        host: str | None = None,
        session_root_parent: str | None = None,
    ) -> None:
        """Initialize the runtime for one session.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            session_name: The name the runtime uses.
            workspace: The working directory the runtime starts in.
            host: The host string, such as `user@address`, or `None` for the local machine.
            session_root_parent: The directory that holds the session root, or `None` for
                `/tmp`.

        Raises:
            ValueError: If `session_root_parent` isn't a usable absolute path.
        """
        super().__init__(transport, registry, session_root_parent=session_root_parent)
        self.session_name = session_name
        self.workspace = workspace
        self.host = host

    @classmethod
    @abstractmethod
    def validate_session_name(cls, session_name: str) -> None:
        """Reject a name that the multiplexer wouldn't keep or resolve as it is.

        Args:
            session_name: The name.

        Raises:
            SessionNameError: If the name isn't valid.
        """

    @property
    def locator(self) -> str:
        """The session name this creation intends to own.

        Returns:
            The session name.
        """
        return self.session_name

    def plan(self, handle_id: str) -> dict[str, Any]:
        """Return the provisional record for a new session.

        Args:
            handle_id: The preallocated session handle.

        Returns:
            The session data naming the runtime this creation owns.
        """
        return {
            "handle_id": handle_id,
            "host": self.host,
            "session_name": self.session_name,
            "workspace": self.workspace,
            "runtime": OwnedResource(self.session_name, ResourceState.PLANNED).to_dict(
                self.locator_key
            ),
        }

    @classmethod
    async def _find_process_sessions(cls, data: dict[str, Any], transport: Transport) -> list[int]:
        """Return the ID of the POSIX session of each shell in the runtime.

        The multiplexer runs each shell on a new terminal, so the shell leads a session whose ID is
        its process ID.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Returns:
            A session ID for each shell; empty if the runtime is absent.

        Raises:
            TransportError: If the host lacks a program of `_kill_programs`, or the lookup fails.
        """
        connection = await cls.connect(data, transport)
        locator = cls.recorded_locator(data)
        # Not `probe`: other shells can outlive the original one.
        if not await cls.needs_kill(connection, locator):
            return []
        # Checked first, because the shells can't be found once the runtime is gone.
        programs = cls._kill_programs()
        available = " && ".join(f"command -v {shlex.quote(name)} >/dev/null" for name in programs)
        missing = shlex.quote(
            f"diavlos: {' and '.join(programs)} {'is' if len(programs) == 1 else 'are'} needed to "
            "kill child processes; use kill_children=False to leave them running"
        )
        shells = cls._shells_command(connection, locator)
        output = await transport.run(
            f"if {available}; then {shells}; else printf '%s\\n' {missing} >&2; exit 1; fi"
        )
        return [int(pid) for pid in output.split()]

    @classmethod
    def _kill_programs(cls) -> tuple[str, ...]:
        """Return the programs that the host needs to kill child processes."""
        return (cls.pgrep_executable,)

    @classmethod
    @abstractmethod
    def _shells_command(cls, connection: Any, locator: str) -> str:  # noqa: ANN401 - see `connect`
        """Render the command that prints the process ID of each live shell in the runtime.

        A shell that has ended must be left out, because another process can have its ID by now.

        Args:
            connection: The connection from `connect`.
            locator: The session name.
        """
