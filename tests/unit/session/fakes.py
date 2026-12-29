# SPDX-License-Identifier: Apache-2.0
"""Fakes shared by the session tests."""

import base64
import re
import socket
import struct
from collections.abc import Sequence
from typing import Any
from unittest.mock import MagicMock

from diavlos import MountSpec
from diavlos.command import Command
from diavlos.mount import ResolvedMount
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.transport import Transport


class EventRegistry(SessionRegistry):
    """Real registry that exposes durable lifecycle ordering to tests."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        super().__init__()

    def set_session(self, *args: Any, **kwargs: Any) -> None:
        """Record successful provisional persistence."""
        super().set_session(*args, **kwargs)
        state = kwargs.get("state", SessionRecordState.ACTIVE)
        self.events.append(f"state:{state.value}")

    def transition_state(
        self, handle_id: str, state: SessionRecordState, updates: dict[str, Any] | None = None
    ) -> None:
        """Record successful state persistence."""
        super().transition_state(handle_id, state, updates)
        self.events.append(f"state:{state.value}")

    def delete_session(self, handle_id: str) -> None:
        """Record successful ownership deletion."""
        super().delete_session(handle_id)
        self.events.append("registry:delete")


class RecordingMountManager:
    """Session-level fake that records the real manager boundary."""

    release_error: Exception | None = None

    def __init__(self, _transport, registry: Any, handle_id: str, **_) -> None:
        self.registry = registry
        self.handle_id = handle_id
        self.events = registry.events

    @staticmethod
    def validate_specs(_specs: Sequence[MountSpec]) -> None:
        """Accept valid typed declarations in session orchestration tests."""

    @property
    def items(self) -> list[ResolvedMount]:
        """Read the recorded mounts, like the real manager."""
        record = self.registry.get_session(self.handle_id)
        raw_mounts = (record["data"].get("mounts") if record is not None else None) or []
        return [ResolvedMount.from_dict(raw_mount) for raw_mount in raw_mounts]

    async def prepare(
        self,
        specs: Sequence[MountSpec],
        *,
        staged: bool,
        late: bool = False,
    ) -> list[ResolvedMount]:
        """Resolve public host mounts and expose their acquisition event."""
        assert not staged
        self.events.append("mount")
        mounts = [ResolvedMount(spec, spec.target_path, state="owned") for spec in specs]
        self.registry.update_session_data(
            self.handle_id,
            {"mounts": [mount.to_dict() for mount in mounts]},
        )
        return mounts

    async def reconcile(self) -> list[ResolvedMount]:
        """Expose reconstruction reconciliation while preserving mounts."""
        mounts = self.items
        if mounts:
            self.events.append("reconcile")
        return mounts

    async def release_all(self) -> None:
        """Expose mount release and an optional cleanup failure."""
        mounts = self.items
        if not mounts:
            return
        assert [mount.host_path for mount in mounts] == ["/session"]
        self.events.append("unmount")
        if self.release_error is not None:
            raise self.release_error


def spooling_transport(exit_code: str = "0", stdout: str = "", stderr: str = "") -> MagicMock:
    """A transport that answers a spool poll the way a finished command would."""
    transport = MagicMock(spec=Transport)

    async def run(command: Any) -> str:
        rendered = command.render() if isinstance(command, Command) else command
        if not rendered.startswith("if [ -f "):
            return ""
        sentinel = re.search(r"__DIAVLOS_EXEC_[0-9a-f]{32}__", rendered)
        assert sentinel is not None
        marker = sentinel.group()
        out, err = (base64.b64encode(text.encode()).decode() for text in (stdout, stderr))
        return f"{marker}{exit_code}{marker}{out}{marker}{err}"

    transport.run.side_effect = run
    return transport


def exec_client(
    exit_code: int | None, *output: tuple[bytes | None, bytes | None], ends: bool = True
) -> MagicMock:
    """Return a Docker client whose commands write this output, and end with this exit code."""

    def start(*_arguments: object, **_options: object) -> socket.socket:
        # The SDK polls the file descriptor, so it must be a real one.
        connection, daemon = socket.socketpair()
        for pair in output:
            for stream, data in zip((1, 2), pair, strict=True):
                if data:
                    daemon.sendall(struct.pack(">BxxxL", stream, len(data)) + data)
        if ends:
            daemon.close()
        client.daemon = daemon
        return connection

    client = MagicMock()
    client.api.exec_start.side_effect = start
    client.api.exec_inspect.return_value = {"ExitCode": exit_code}
    return client
