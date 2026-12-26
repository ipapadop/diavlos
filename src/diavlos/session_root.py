# SPDX-License-Identifier: Apache-2.0
"""The private directory on the destination that holds every working file of a session.

A session keeps its `exec_cmd()` spool, its jobs, its Docker copy staging, its dtach socket and
FIFO, and its staged mount points in subdirectories of one root, `/tmp/diavlos-session-<handle>`.
The root is created with mode 0700 when the session is created, before anything on the
destination names the handle, so no other user can create it first or create anything
inside it later. A record names the root in `session_root`.
"""

import shlex
from pathlib import PurePosixPath
from typing import Any, ClassVar

from diavlos.exceptions import SessionSetupError
from diavlos.private_directory import owned_root_command, private_root_command
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import OwnedResource, ResourceState, parse_owned_resource
from diavlos.registry.schema import validate_handle_id
from diavlos.transport import Transport

SESSION_ROOT_PREFIX = "/tmp/diavlos-session-"
"""Prefix the handle is appended to."""

SESSION_ROOT_FIELD = "session_root"
"""Record field holding the root's ownership state."""

SPOOL_DIRECTORY = "exec"
"""Subdirectory holding the `exec_cmd()` spool of a tmux or dtach session."""

STAGING_DIRECTORY = "docker"
"""Subdirectory holding the copy staging of a Docker session."""

JOBS_DIRECTORY = "jobs"
"""Subdirectory holding the jobs of a tmux or dtach session."""

DTACH_DIRECTORY = "dtach"
"""Subdirectory holding the socket, FIFO, and log of a dtach session."""

MOUNTS_DIRECTORY = "mounts"
"""Subdirectory holding the staged and late mount points of a Docker session."""


def session_root_path(handle_id: str) -> PurePosixPath:
    """Return the root a session with this handle keeps its working files in.

    Args:
        handle_id: The unique handle identifier for the session.

    Returns:
        `/tmp/diavlos-session-<handle>` on the destination host.

    Raises:
        RegistryDataError: If the handle isn't a safe path component.
    """
    return PurePosixPath(f"{SESSION_ROOT_PREFIX}{validate_handle_id(handle_id)}")


class SessionRoot:
    """The session root of one session, with each step of its creation and removal recorded."""

    _what: ClassVar[str] = "session root"

    def __init__(self, transport: Transport, registry: SessionRegistry, handle_id: str) -> None:
        """Initialize the session root of one session.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            handle_id: The unique handle identifier for the session.

        Raises:
            RegistryDataError: If the handle isn't a safe path component.
        """
        self.transport = transport
        self.registry = registry
        self.handle_id = handle_id
        self.path = session_root_path(handle_id)

    def planned(self) -> dict[str, Any]:
        """Return the record field a new session is created with.

        Returns:
            The session data naming the root, not yet created.
        """
        return {SESSION_ROOT_FIELD: self._resource(ResourceState.PLANNED)}

    async def create(self) -> None:
        """Create the root, recording that creation began before running it.

        Raises:
            TransportError: If the root can't be created or isn't private.
        """
        self._persist(ResourceState.ACQUIRING)
        await self.transport.run(private_root_command(self.path))
        self._persist(ResourceState.OWNED)

    async def release(self) -> None:
        """Remove the root if it may exist, and record it released if a record exists.

        If the session has a record, the root is removed only if the record shows that its
        creation began, and is then recorded released. If the session has no record, the root
        is removed if present, and the registry doesn't change.

        The spool, job, and staging directories are removed recursively by their own paths; they
        hold only files Diavlos wrote. Everything else -- dtach files, mount points -- must
        already be released, and the root itself is removed with `rmdir`, so removal never
        descends into a mount. A root that is absent, a symlink, or not a directory of this
        user is left alone, as nothing of this session is in it.

        Raises:
            SessionSetupError: If the record's root field is missing, malformed, or names
                another path.
            TransportError: If the root can't be removed, for example because a mount under it
                couldn't be released and the root isn't empty. The recorded state doesn't change.
        """
        record = self.registry.get_session(self.handle_id)
        if record is None:
            await self.transport.run(self._remove_command())
            return
        resource = parse_owned_resource(record["data"].get(SESSION_ROOT_FIELD), "path", self._what)
        if resource.locator != str(self.path):
            msg = f"Recorded {self._what} {resource.locator!r} is not {str(self.path)!r}"
            raise SessionSetupError(msg)
        if resource.state is ResourceState.RELEASED:
            return
        if resource.needs_release:
            await self.transport.run(self._remove_command())
        self._persist(ResourceState.RELEASED)

    def _resource(self, state: ResourceState) -> dict[str, str]:
        """Return the record of the root in one state.

        Args:
            state: The ownership state to record.

        Returns:
            The JSON-compatible resource record.
        """
        return OwnedResource(str(self.path), state).to_dict("path")

    def _persist(self, state: ResourceState) -> None:
        """Record the root's ownership state.

        Args:
            state: The ownership state to record.
        """
        self.registry.update_session_data(
            self.handle_id, {SESSION_ROOT_FIELD: self._resource(state)}
        )

    def _remove_command(self) -> str:
        """Build the command removing the spool, the jobs, the staging directory, then the root.

        Returns:
            The shell command, which fails if the root is left behind.
        """
        swept = " ".join(
            shlex.quote(str(self.path / name))
            for name in (SPOOL_DIRECTORY, JOBS_DIRECTORY, STAGING_DIRECTORY)
        )
        return owned_root_command(
            self.path, f"rm -rf -- {swept} && rmdir -- {shlex.quote(str(self.path))}"
        )
