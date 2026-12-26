# SPDX-License-Identifier: Apache-2.0
"""Fakes shared by the port-forward tests."""

from collections.abc import Iterable
from typing import Any

from diavlos.exceptions import TransportError
from diavlos.registry import SessionRegistry
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport
from tests.unit.fakes import tmux_data


def tmux_registry(handle_id: str = "h") -> SessionRegistry:
    registry = SessionRegistry()
    registry.set_session(handle_id, tmux_data(handle_id, host="user@host"), SessionType.TMUX)
    return registry


class MasterRunner(LocalTransport):
    """Local transport that answers SSH commands the way a master would."""

    def __init__(self, *, allocated: str = "40621\n", live: Iterable[str] = ()) -> None:
        self.commands: list[str] = []
        self.allocated = allocated
        self.alive = set(live)
        self.forward_error: Exception | None = None

    async def run(self, command: Any) -> str:
        rendered = str(command)
        self.commands.append(rendered)
        control = rendered.split(" -S ", 1)[1].split(" ", 1)[0] if " -S " in rendered else ""
        if " -M " in rendered:
            self.alive.add(control)
            return ""
        if "-O check" in rendered:
            if control not in self.alive:
                msg = "no master"
                raise TransportError(msg)
            return ""
        if "-O exit" in rendered:
            self.alive.discard(control)
            return ""
        if "-O forward" in rendered:
            if self.forward_error is not None:
                raise self.forward_error
            return self.allocated if ":0:" in rendered else ""
        return ""

    def matching(self, fragment: str) -> list[str]:
        return [command for command in self.commands if fragment in command]
