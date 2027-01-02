# SPDX-License-Identifier: Apache-2.0
"""Fake transports, records of tmux sessions, and real shells, shared by the unit tests."""

import asyncio
import os
import shlex
import shutil
from collections.abc import Coroutine
from typing import Any
from unittest.mock import MagicMock, create_autospec

import pytest

from diavlos.command import Command
from diavlos.exceptions import TransportError
from diavlos.forward import ForwardManager, ReverseForwardManager
from diavlos.mount import MountManager
from diavlos.registry import SessionRegistry
from diavlos.registry.resource_lock import ResourceLock
from diavlos.runtime.dtach import INTERRUPT_TRAP
from diavlos.session import SessionLifecycle
from diavlos.session_root import SessionRoot, session_root_path
from diavlos.transport import LocalTransport, Transport

SHELLS = [
    pytest.param(
        shell, marks=pytest.mark.skipif(shutil.which(shell) is None, reason=f"{shell} missing")
    )
    for shell in ("bash", "dash", "zsh")
]


class ShellTransport(LocalTransport):
    """Local transport that runs each command in one given shell."""

    def __init__(self, shell: str) -> None:
        super().__init__()
        self.shell = shell

    async def run(self, command: str | Command) -> str:
        return await super().run(shlex.join([self.shell, "-c", self._resolve(command)]))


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
            present = self._present(rendered)
            return "__DIAVLOS_TMUX_PRESENT__" if present else "__DIAVLOS_TMUX_ABSENT__"
        if "kill-session" in rendered and self.kill_error is not None:
            raise self.kill_error
        self.commands.append(rendered)
        return ""

    def _present(self, probe: str) -> bool:
        """Answer a presence probe that doesn't fail."""
        return self.tmux_present


class PerSessionTransport(ScriptedTransport):
    """Transport fake that answers presence per handle of a tmux session."""

    def __init__(self, present: set[str]) -> None:
        super().__init__()
        self.present = present
        self.probes = 0
        self.fail_probes_after: int | None = None

    def _present(self, probe: str) -> bool:
        self.probes += 1
        if self.fail_probes_after is not None and self.probes > self.fail_probes_after:
            msg = "ssh down"
            raise TransportError(msg)
        return any(f"have the handle {handle_id}'" in probe for handle_id in self.present)


class RecordingTransport(Transport):
    """Transport that records every command, and answers what a creation asks."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    async def run(self, command: str | Command) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        self.commands.append(rendered)
        if "tmux -V" in rendered:
            return "1"  # No session has the name.
        return "__DIAVLOS_DTACH_ABSENT__" if "__DIAVLOS_DTACH_PRESENT__" in rendered else ""

    async def interactive(self, command: str) -> None:
        raise NotImplementedError

    async def push(self, local_path: str, remote_path: str | os.PathLike[str]) -> None:
        raise NotImplementedError

    async def pull(self, remote_path: str, local_path: str | os.PathLike[str]) -> None:
        raise NotImplementedError


def registry_mock(**configure: Any) -> MagicMock:
    """A registry mock without records. Its lock is real, since a mock cannot be awaited."""
    registry = MagicMock(spec=SessionRegistry, **({"get_session.return_value": None} | configure))
    registry.resource_lock.return_value = ResourceLock()
    return registry


def active_record(handle_id: str) -> dict[str, Any]:
    """The part of the record of an active session that every session reads."""
    root = {"path": str(session_root_path(handle_id)), "state": "owned"}
    return {"state": "active", "data": {"session_root": root}}


def make_lifecycle(
    registry: SessionRegistry,
    *,
    mounts: Any = None,
    forwards: Any = None,
    root: Any = None,
) -> SessionLifecycle:
    """A lifecycle whose other managers have nothing to release."""
    return SessionLifecycle(
        registry,
        mounts or create_autospec(MountManager, instance=True),
        forwards or create_autospec(ForwardManager, instance=True),
        create_autospec(ReverseForwardManager, instance=True),
        root or create_autospec(SessionRoot, instance=True),
    )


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


def dtach_feed(fifo: str) -> str:
    """Return what feeds the shell of a dtach session, given its FIFO as a quoted word."""
    return f"{{ echo {shlex.quote(INTERRUPT_TRAP)}; exec tail -f {fifo}; }}"
