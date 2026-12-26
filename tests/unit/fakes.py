# SPDX-License-Identifier: Apache-2.0
"""Fake transports, records of tmux sessions, and real shells, shared by the unit tests."""

import asyncio
import shutil
from collections.abc import Coroutine
from typing import Any
from unittest.mock import MagicMock

import pytest

from diavlos.command import Command
from diavlos.exceptions import TransportError
from diavlos.registry import SessionRegistry
from diavlos.registry.resource_lock import ResourceLock

SHELLS = [
    pytest.param(
        shell, marks=pytest.mark.skipif(shutil.which(shell) is None, reason=f"{shell} missing")
    )
    for shell in ("bash", "dash", "zsh")
]


class ScriptedTransport:
    """Transport fake answering tmux presence probes and recording other commands."""

    def __init__(self, *, tmux_present: bool = True) -> None:
        self.tmux_present = tmux_present
        self.probe_error: Exception | None = None
        self.kill_error: Exception | None = None
        self.commands: list[str] = []

    async def run(self, command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "__DIAVLOS_TMUX_PRESENT__" in rendered:
            if self.probe_error is not None:
                raise self.probe_error
            return "__DIAVLOS_TMUX_PRESENT__" if self.tmux_present else "__DIAVLOS_TMUX_ABSENT__"
        if "kill-session" in rendered and self.kill_error is not None:
            raise self.kill_error
        self.commands.append(rendered)
        return ""


class PerSessionTransport(ScriptedTransport):
    """Transport fake that answers presence per tmux session name."""

    def __init__(self, present: set[str]) -> None:
        super().__init__()
        self.present = present
        self.probes = 0
        self.fail_probes_after: int | None = None

    async def run(self, command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if "__DIAVLOS_TMUX_PRESENT__" in rendered:
            self.probes += 1
            if self.probe_error is not None:
                raise self.probe_error
            if self.fail_probes_after is not None and self.probes > self.fail_probes_after:
                msg = "ssh down"
                raise TransportError(msg)
            name = rendered.split("-t =", 1)[1].split(":", 1)[0]
            present = name in self.present
            return "__DIAVLOS_TMUX_PRESENT__" if present else "__DIAVLOS_TMUX_ABSENT__"
        if "kill-session" in rendered and self.kill_error is not None:
            raise self.kill_error
        self.commands.append(rendered)
        return ""


def registry_mock(**configure: Any) -> MagicMock:
    """A registry mock whose per-session lock is real, since a mock cannot be awaited."""
    registry = MagicMock(spec=SessionRegistry, **configure)
    registry.resource_lock.return_value = ResourceLock()
    return registry


def tmux_data(handle_id: str = "h", **extra: Any) -> dict[str, Any]:
    return {
        "handle_id": handle_id,
        "host": None,
        "session_name": f"diavlos-{handle_id}",
        "workspace": "/w",
        **extra,
        "session_root": {"path": f"/tmp/diavlos-session-{handle_id}", "state": "planned"},
    }


async def cancelled_during(owner: Any, method: str, call: Coroutine[Any, Any, object]) -> None:
    """Run a call and cancel it as it reaches a method of a fake, which then still runs.

    Args:
        owner: The fake.
        method: Name of its coroutine method.
        call: The call, which must end with the cancellation.
    """
    original = getattr(owner, method)
    calling = asyncio.create_task(call)

    async def cancelling(*args: Any, **kwargs: Any) -> Any:
        setattr(owner, method, original)
        calling.cancel()
        await asyncio.sleep(0.01)
        return await original(*args, **kwargs)

    setattr(owner, method, cancelling)
    with pytest.raises(asyncio.CancelledError):
        await calling
