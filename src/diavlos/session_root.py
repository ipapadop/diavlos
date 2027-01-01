# SPDX-License-Identifier: Apache-2.0
"""The private directory on the destination that holds every working file of a session.

A session keeps its `exec_cmd()` spool, its jobs, its Docker copy staging, its dtach socket and
FIFO, and its staged mount points in subdirectories of one root, `diavlos-session-<handle>`. The
root is in `/tmp`, or in the directory that the caller of the creation chose.
The root is created with mode 0700 when the session is created, before anything on the
destination names the handle, so no other user can create it first or create anything
inside it later. A record names the root in `session_root`, and everything after the creation
takes the path from there.
"""

import re
import shlex
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from diavlos.exceptions import DiavlosError, SessionSetupError, TransportError
from diavlos.private_directory import (
    owned_root_command,
    private_root_command,
    safe_parent_command,
)
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import OwnedResource, ResourceState, parse_owned_resource
from diavlos.registry.schema import validate_handle_id
from diavlos.transport import Transport

SESSION_ROOT_PARENT = "/tmp"  # noqa: S108 - each root below it is private
"""Directory that holds the session roots, unless the caller chooses another one."""

SESSION_ROOT_PREFIX = "diavlos-session-"
"""Start of the name of a session root, which the handle follows."""

SESSION_ROOT_FIELD = "session_root"
"""Record field holding the root's ownership state."""

SPOOL_DIRECTORY = "exec"
"""Subdirectory holding the `exec_cmd()` spool of a tmux, screen, or dtach session."""

STAGING_DIRECTORY = "docker"
"""Subdirectory holding the copy staging of a Docker session."""

JOBS_DIRECTORY = "jobs"
"""Subdirectory holding the jobs of a tmux, screen, or dtach session."""

DTACH_DIRECTORY = "dtach"
"""Subdirectory holding the socket, FIFO, and log of a dtach session."""

SCREEN_DIRECTORY = "screen"
"""Subdirectory holding the private SCREENDIR of a screen session."""

MOUNTS_DIRECTORY = "mounts"
"""Subdirectory holding the staged and late mount points of a Docker session."""


_UNUSABLE_IN_PARENT = re.compile(r"[:\x00-\x1f\x7f]")
"""A colon ends the path of a bind mount in Docker, and control characters are never intended."""


def session_root_path(handle_id: str, parent: str | None = None) -> PurePosixPath:
    """Return the root that a new session with this handle keeps its working files in.

    For a session that exists, `recorded_session_root` returns the root that it was created with.

    Args:
        handle_id: The unique handle identifier for the session.
        parent: The directory that holds the root, or `None` for `SESSION_ROOT_PARENT`.

    Returns:
        `<parent>/diavlos-session-<handle>` on the destination host.

    Raises:
        RegistryDataError: If the handle isn't a safe path component.
    """
    directory = SESSION_ROOT_PARENT if parent is None else parent
    return PurePosixPath(directory, f"{SESSION_ROOT_PREFIX}{validate_handle_id(handle_id)}")


def validate_session_root_parent(parent: str) -> str:
    """Return the normalized form of a directory that is to hold a session root.

    Args:
        parent: The directory that the caller chose.

    Returns:
        The path, without repeated or final slashes.

    Raises:
        ValueError: If the path isn't absolute, or has a `..`, a control character, or a colon,
            which ends the path of a bind mount in Docker.
    """
    if (
        not parent.startswith("/")
        or ".." in PurePosixPath(parent).parts
        or _UNUSABLE_IN_PARENT.search(parent)
    ):
        msg = (
            "session_root_parent must be an absolute path without '..', ':', or control "
            f"characters: {parent!r}"
        )
        raise ValueError(msg)
    # pathlib keeps two leading slashes, which POSIX lets a system treat in its own way.
    return str(PurePosixPath("/" + parent.lstrip("/")))


async def check_session_root_parent(transport: Transport, parent: str) -> None:
    """Refuse a directory in which another user could replace a session root.

    Args:
        transport: The transport reaching the destination host.
        parent: The directory, as `validate_session_root_parent` returns it.

    Raises:
        SessionSetupError: If the directory doesn't exist or isn't safe, or can't be checked.
    """
    try:
        await transport.run(safe_parent_command(PurePosixPath(parent)))
    except TransportError as exc:
        msg = f"Can't keep the session root in {parent!r}: {exc}"
        raise SessionSetupError(msg) from exc


def recorded_session_root(
    data: Mapping[str, Any],
    handle_id: str,
    error_type: type[DiavlosError] = SessionSetupError,
) -> PurePosixPath:
    """Return the session root that session data names.

    Cleanup removes this path, so it must have the name that belongs to the handle, and the form
    that a creation records. A damaged record then can't point the removal at anything else than a
    session root of this handle.

    Args:
        data: The session data from the registry record.
        handle_id: The unique handle identifier for the session.
        error_type: The exception to raise for an unusable record.

    Returns:
        The path of the root.

    Raises:
        DiavlosError: If the root is missing, malformed, or not one of this handle; an instance of
            `error_type`.
        RegistryDataError: If the handle isn't a safe path component.
    """
    return PurePosixPath(_recorded_resource(data, handle_id, error_type).locator)


def _recorded_resource(
    data: Mapping[str, Any], handle_id: str, error_type: type[DiavlosError] = SessionSetupError
) -> OwnedResource:
    """Return the root and its state, checked as `recorded_session_root` describes."""
    resource = parse_owned_resource(
        data.get(SESSION_ROOT_FIELD), "path", "session root", error_type
    )
    parent = str(PurePosixPath(resource.locator).parent)
    try:
        expected = session_root_path(handle_id, validate_session_root_parent(parent))
    except ValueError:
        expected = None
    if expected is None or resource.locator != str(expected):
        msg = f"Recorded session root {resource.locator!r} is not one of session {handle_id!r}"
        raise error_type(msg)
    return resource


class SessionRoot:
    """The session root of one session, with each step of its creation and removal recorded."""

    def __init__(
        self,
        transport: Transport,
        registry: SessionRegistry,
        handle_id: str,
        path: PurePosixPath | None = None,
    ) -> None:
        """Initialize the session root of one session.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            handle_id: The unique handle identifier for the session.
            path: The path of the root, or `None` for the default one of the handle. If the session
                has a record, `release` takes the path from there.

        Raises:
            RegistryDataError: If the handle isn't a safe path component.
        """
        self.transport = transport
        self.registry = registry
        self.handle_id = handle_id
        self.path = session_root_path(handle_id) if path is None else path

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

    async def check_parent(self) -> None:
        """Refuse to release anything in the root while the directory that holds it is absent.

        A directory that the caller chose can be in a file system that isn't mounted yet. The files
        then seem to be gone, but come back with it. `/tmp` isn't checked, and neither is the parent
        of a root that doesn't need a release.

        Raises:
            SessionSetupError: If the record's root field is missing, malformed, or names
                a path that isn't a session root of this handle.
            TransportError: If the directory is absent or can't be checked.
        """
        record = self.registry.get_session(self.handle_id)
        if record is not None:
            resource = _recorded_resource(record["data"], self.handle_id)
            self.path = PurePosixPath(resource.locator)
            if not resource.needs_release:
                return
        parent = str(self.path.parent)
        if parent == SESSION_ROOT_PARENT:
            return
        message = shlex.quote(f"diavlos: {parent}, which holds the session root, doesn't exist")
        await self.transport.run(
            f"[ -d {shlex.quote(parent)} ] || {{ printf '%s\\n' {message} >&2; false; }}"
        )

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
                a path that isn't a session root of this handle.
            TransportError: If the root can't be removed, for example because a mount under it
                couldn't be released and the root isn't empty. The recorded state doesn't change.
                Without a record, also if `check_parent` fails.
        """
        record = self.registry.get_session(self.handle_id)
        if record is None:
            await self.check_parent()
            await self.transport.run(self._remove_command())
            return
        resource = _recorded_resource(record["data"], self.handle_id)
        self.path = PurePosixPath(resource.locator)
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
