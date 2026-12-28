# SPDX-License-Identifier: Apache-2.0
"""Inspection, creation, and removal of the destination directories mounts are made in."""

import shlex
from enum import StrEnum
from pathlib import PurePosixPath
from typing import ClassVar

from diavlos.exceptions import MountCleanupError, MountSetupError, TransportError
from diavlos.host_fallbacks import timeout_fallback
from diavlos.private_directory import private_root_command
from diavlos.session_root import session_root_path
from diavlos.transport import Transport


class DirectoryState(StrEnum):
    """Destination-side states relevant to safe directory ownership."""

    ABSENT = "absent"
    EMPTY = "empty"
    NONEMPTY = "nonempty"
    NOT_DIRECTORY = "not_directory"
    SYMLINK = "symlink"


class MountDirectories:
    """Operations on the destination directories that one session's mounts are made in."""

    _SENTINEL_PREFIX: ClassVar[str] = "__DIAVLOS_DIRECTORY_"
    _PROBE_TIMEOUT_SECONDS: ClassVar[int] = 5

    def __init__(self, transport: Transport, handle_id: str) -> None:
        """Initialize directory operations for one session.

        Args:
            transport: The destination-host command transport.
            handle_id: The handle of the session, which names its session root.

        Raises:
            RegistryDataError: If the handle isn't a safe path component.
        """
        self.transport = transport
        self._session_root = session_root_path(handle_id)

    async def state(self, path: str) -> DirectoryState:
        """Inspect a destination path and report each unsafe state separately.

        The inspection has a time limit of `_PROBE_TIMEOUT_SECONDS`, so a path that doesn't
        respond can't block forever.

        Args:
            path: The destination path to inspect.

        Returns:
            The observed directory state.

        Raises:
            MountSetupError: If the inspection result can't be interpreted.
            TransportError: If the inspection fails or exceeds its time limit.
        """
        command = (
            f"{timeout_fallback('timeout')}"
            f"timeout {self._PROBE_TIMEOUT_SECONDS} sh -c {shlex.quote(self._state_command(path))}"
        )
        output = (await self.transport.run(command)).strip()
        for state in DirectoryState:
            if output == self._sentinel(state):
                return state
        msg = f"Unexpected directory inspection result for {path!r}"
        raise MountSetupError(msg)

    async def create(self, path: str) -> None:
        """Create exactly one destination directory with private permissions.

        An absent parent is an error and isn't created, so cleanup never has to guess which
        directories Diavlos made. A directory in the session root is created only after the
        root is verified private.

        Args:
            path: The destination directory to create.

        Raises:
            MountSetupError: If the directory can't be created, for example because its parent
                doesn't exist or isn't writable, or if the session root it belongs in isn't private.
        """
        command = f"mkdir -m 0700 -- {shlex.quote(path)}"
        if PurePosixPath(path).is_relative_to(self._session_root):
            command = f"{private_root_command(self._session_root, create=False)} && {command}"
        try:
            await self.transport.run(command)
        except TransportError as exc:
            parent = str(PurePosixPath(path).parent)
            msg = f"Could not create {path!r}; check that {parent!r} exists and is writable"
            raise MountSetupError(msg) from exc

    async def remove_owned(self, path: str) -> None:
        """Remove a Diavlos-owned directory if it is empty, or do nothing if it is absent.

        Args:
            path: The destination directory to remove.

        Raises:
            MountCleanupError: If the path holds anything but an empty directory.
            MountSetupError: If the inspection result can't be interpreted.
            TransportError: If the inspection or the removal fails.
        """
        state = await self.state(path)
        if state is DirectoryState.ABSENT:
            return
        if state is not DirectoryState.EMPTY:
            msg = f"Diavlos-owned directory {path!r} is not empty and removable"
            raise MountCleanupError(msg, [])
        await self.transport.run(f"rmdir -- {shlex.quote(path)}")

    @classmethod
    def _sentinel(cls, state: DirectoryState) -> str:
        """Return the line the inspection prints for one state.

        Args:
            state: The directory state.

        Returns:
            The sentinel, without its newline.
        """
        return f"{cls._SENTINEL_PREFIX}{state.value.upper()}__"

    @classmethod
    def _state_command(cls, path: str) -> str:
        """Render a sentinel-producing destination directory inspection.

        Args:
            path: The destination path to inspect.

        Returns:
            A shell command printing one directory-state sentinel.
        """
        quoted_path = shlex.quote(path)
        sentinels = {state: shlex.quote(f"{cls._sentinel(state)}\\n") for state in DirectoryState}
        return (
            f"if [ -L {quoted_path} ]; then printf {sentinels[DirectoryState.SYMLINK]}; "
            f"elif [ ! -e {quoted_path} ]; then printf {sentinels[DirectoryState.ABSENT]}; "
            f"elif [ ! -d {quoted_path} ]; then printf "
            f"{sentinels[DirectoryState.NOT_DIRECTORY]}; "
            f"else first_entry=$(find {quoted_path} -mindepth 1 -maxdepth 1 -print -quit); "
            "find_status=$?; "
            'if [ "$find_status" -ne 0 ]; then exit "$find_status"; '
            f'elif [ -n "$first_entry" ]; then printf '
            f"{sentinels[DirectoryState.NONEMPTY]}; "
            f"else printf {sentinels[DirectoryState.EMPTY]}; fi; fi"
        )
