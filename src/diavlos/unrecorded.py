# SPDX-License-Identifier: Apache-2.0
"""Finding and ending sessions that no record names, as after the registry is lost.

A tmux session and a container carry the handle of their session, and every session root is named
after it. These marks lead to a session, but they don't prove who owns it: another registry can
hold its record. So nothing here ends a session unless the caller names its handle.
"""

import logging
import shlex
from collections.abc import Container
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any, NamedTuple

from .concurrency import map_bounded
from .exceptions import (
    CleanupFailure,
    DiavlosError,
    RegistryDataError,
    SessionCleanupError,
    SessionSetupError,
    SessionStateError,
)
from .host_fallbacks import proc_or
from .private_directory import owned_root_command
from .registry import SessionRegistry
from .registry.resources import OwnedResource, ResourceState
from .registry.schema import validate_handle_id
from .runtime import RuntimeStatus
from .runtime.dtach import STOP_TIMEOUT_SECONDS, DtachRuntime
from .runtime.runtime import MarkedRuntime
from .runtime.tmux import TmuxRuntime
from .session import SessionFactory
from .session.spooled_session import find_job_sessions
from .session_root import (
    DTACH_DIRECTORY,
    MOUNTS_DIRECTORY,
    SCREEN_DIRECTORY,
    SESSION_ROOT_FIELD,
    SESSION_ROOT_PARENT,
    SESSION_ROOT_PREFIX,
    SessionRoot,
    check_session_root_parent,
    session_root_path,
    validate_session_root_parent,
)
from .session_type import SessionType
from .transport import Transport
from .transport.releasing import releasing

logger = logging.getLogger(__name__)

_MARKED_TYPES = (SessionType.TMUX, SessionType.DOCKER)
"""The types whose runtime carries the handle."""

_PROBES = 4
"""Runtimes that are probed at once."""

_ENDED_SCREEN = "ended"
"""Name for a screen session that left no socket. Nothing in its directory answers to any name."""


@dataclass(frozen=True, slots=True)
class UnrecordedSession:
    """What a host shows of a session that no record names.

    Attributes:
        handle_id: The handle of the session.
        session_type: The type, or `None` if only a session root is left that doesn't tell it. It
            can also belong to a custom backend, or to a runtime that wasn't found.
        name: The name of the tmux session, screen session, or container, if there is one.
        status: Whether the runtime is present, or `None` if that isn't known. A container that has
            exited is present.
        session_root: The path of the session root, or `None` if none was found.
        problem: The reason why `terminate_unrecorded_session()` refuses the session, or `None`.
    """

    handle_id: str
    session_type: str | None
    name: str | None
    status: RuntimeStatus | None
    session_root: str | None
    problem: str | None = None


class UnrecordedReport(NamedTuple):
    """What a search for sessions without a record found.

    Attributes:
        sessions: The sessions. Another registry can hold their records.
        not_searched: The reason for each session type that couldn't be searched, such as Docker
            without a daemon.
    """

    sessions: list[UnrecordedSession]
    not_searched: dict[str, str]


class _Root(NamedTuple):
    """A session root on the host, and what its content says about the session."""

    handle_id: str
    path: PurePosixPath
    kinds: set[str]
    screen_names: list[str]


class _Found(NamedTuple):
    """A session, and the session data that releases its runtime, if its type is known."""

    session: UnrecordedSession
    data: dict[str, Any] | None


_Candidate = tuple[str, MarkedRuntime]
"""A session type, and a runtime of that type."""


class _Search(NamedTuple):
    """The sessions that a search found, and the types that it couldn't search."""

    found: list[_Found]
    not_searched: dict[str, str]


async def find_unrecorded(
    transport: Transport,
    factory: SessionFactory,
    host: str | None,
    recorded: Container[str],
    session_root_parent: str | None,
) -> UnrecordedReport:
    """Find the sessions on a host that no record names.

    Args:
        transport: The transport reaching the host.
        factory: The session factory.
        host: The host string, such as `user@address`, or `None` for the local machine.
        recorded: The handles to leave out.
        session_root_parent: A directory to search for session roots besides `/tmp`, or `None`.

    Returns:
        The sessions, in the order of their handles.

    Raises:
        SessionSetupError: If `session_root_parent` doesn't exist or isn't safe.
        TransportError: If the command that lists the session roots fails.
        ValueError: If `session_root_parent` isn't a usable absolute path.
    """
    found, not_searched = await _search(transport, factory, host, recorded, session_root_parent)
    return UnrecordedReport([item.session for item in found], not_searched)


async def terminate_unrecorded(
    handle_id: str,
    transport: Transport,
    factory: SessionFactory,
    host: str | None,
    session_root_parent: str | None,
    *,
    kill_children: bool,
) -> UnrecordedSession:
    """End one session that no record names, and remove its session root.

    The runtime is released as that of a recorded session is, from a record made for this call
    alone. The root stays if anything is mounted in it, because only a record could tell what.

    Args:
        handle_id: The whole handle of the session. The caller checks that no record has it.
        transport: The transport reaching the host.
        factory: The session factory.
        host: The host string, such as `user@address`, or `None` for the local machine.
        session_root_parent: A directory to search for session roots besides `/tmp`, or `None`.
        kill_children: If `True`, also kills the processes that outlive the terminal.

    Returns:
        What was found before the session was ended.

    Raises:
        RegistryDataError: If the handle isn't a safe path component.
        SessionCleanupError: If the runtime or the root can't be released.
        SessionSetupError: If `session_root_parent` doesn't exist or isn't safe.
        SessionStateError: If the host has no such session, or it can't be ended safely.
        TransportError: If the command that lists the session roots fails.
        ValueError: If `session_root_parent` is invalid, or `kill_children` is `False` for a
            container.
    """
    validate_handle_id(handle_id)
    found, not_searched = await _search(
        transport, factory, host, (), session_root_parent, only=handle_id
    )
    if not found:
        msg = f"Found no session with the handle {handle_id!r} on {host or 'the local machine'!r}"
        for session_type, reason in not_searched.items():
            msg += f"; {session_type} was not searched: {reason}"
        raise SessionStateError(msg)
    session, data = found[0]
    if session.problem is not None:
        msg = f"Session {handle_id!r} can't be ended without its record: {session.problem}"
        raise SessionStateError(msg)
    if session.session_type is None and SessionType.TMUX in not_searched:
        # A host without tmux counts as searched, so this tmux failed, and can have the session.
        msg = (
            f"Session {handle_id!r} can't be ended: only its directory was found, and tmux was not "
            f"searched: {not_searched[SessionType.TMUX]}"
        )
        raise SessionStateError(msg)
    if session.session_type is None and not_searched:
        logger.warning(
            "Only the session root of %r was found, but %s could not be searched",
            handle_id,
            ", ".join(not_searched),
        )
    if session.session_type is None or data is None:
        if kill_children and session.session_root is not None:
            await _kill_jobs(transport, handle_id, PurePosixPath(session.session_root))
    else:
        scratch = SessionRegistry()
        scratch.set_session(handle_id, data, session.session_type)
        record = scratch.data["sessions"][handle_id]
        await factory.cleanup(handle_id, record, transport, scratch, kill_children=kill_children)
    if session.session_root is not None:
        try:
            await releasing(_remove_root(transport, handle_id, PurePosixPath(session.session_root)))
        except Exception as exc:
            failure = CleanupFailure("session_root", "directory", session.session_root, exc)
            raise SessionCleanupError(handle_id, [failure]) from exc
    logger.info("Released session %r, which had no record", handle_id)
    return session


async def _search(
    transport: Transport,
    factory: SessionFactory,
    host: str | None,
    recorded: Container[str],
    session_root_parent: str | None,
    *,
    only: str | None = None,
) -> _Search:
    """Look for marks and session roots, and join what has the same handle.

    Args:
        transport: The transport reaching the host.
        factory: The session factory.
        host: The host string, or `None` for the local machine.
        recorded: The handles to leave out.
        session_root_parent: A directory to search besides `/tmp`, or `None`.
        only: The one handle to look for, or `None` for all.

    Returns:
        The sessions, in the order of their handles.
    """
    parents = [SESSION_ROOT_PARENT]
    if session_root_parent is not None:
        parent = validate_session_root_parent(session_root_parent)
        await check_session_root_parent(transport, parent)
        if parent not in parents:
            parents.append(parent)

    def wanted(handle_id: str) -> bool:
        try:
            validate_handle_id(handle_id)
        except RegistryDataError:
            return False
        return handle_id not in recorded and only in (None, handle_id)

    async def find_marked(session_type: SessionType) -> list[MarkedRuntime] | str:
        runtime_class = await factory.runtime_class(session_type)
        try:
            return await runtime_class.find_marked(transport, host)
        except DiavlosError as exc:
            return str(exc)

    roots: dict[str, list[_Root]] = {}
    for root in _read_roots(await transport.run(_roots_command(parents))):
        if wanted(root.handle_id):
            roots.setdefault(root.handle_id, []).append(root)

    runtimes: dict[str, list[_Candidate]] = {}
    not_searched: dict[str, str] = {}
    searched = await map_bounded(len(_MARKED_TYPES), find_marked, _MARKED_TYPES)
    for session_type, marked in zip(_MARKED_TYPES, searched, strict=True):
        if isinstance(marked, str):
            not_searched[session_type] = marked
            continue
        for runtime in marked:
            if wanted(runtime.handle_id):
                runtimes.setdefault(runtime.handle_id, []).append((session_type, runtime))

    async def join(handle_id: str) -> _Found:
        return await _join(
            handle_id,
            roots.get(handle_id, []),
            runtimes.get(handle_id, []),
            transport=transport,
            factory=factory,
            host=host,
        )

    handle_ids = sorted(roots.keys() | runtimes.keys())
    return _Search(await map_bounded(_PROBES, join, handle_ids), not_searched)


async def _join(
    handle_id: str,
    roots: list[_Root],
    runtimes: list[_Candidate],
    *,
    transport: Transport,
    factory: SessionFactory,
    host: str | None,
) -> _Found:
    """Join what was found for one handle, and probe its runtime.

    Args:
        handle_id: The handle.
        roots: The session roots of the handle.
        runtimes: The runtimes that carry the handle.
        transport: The transport reaching the host.
        factory: The session factory.
        host: The host string, or `None` for the local machine.

    Returns:
        The session.
    """
    root = roots[0] if roots else None
    path = str(root.path) if root is not None else None
    candidates = [*runtimes, *(_runtimes_in(root) if root is not None else [])]
    if len(candidates) > 1 or len(roots) > 1:
        what = [f"{kind} {item.name or '-'}" for kind, item in candidates]
        what += [str(other.path) for other in roots]
        problem = f"several things have its handle: {', '.join(what)}"
        status = RuntimeStatus.PRESENT if runtimes else None
        session = UnrecordedSession(handle_id, None, None, status, path, problem)
        return _Found(session, None)
    if not candidates:
        return _Found(UnrecordedSession(handle_id, None, None, None, path), None)

    session_type, runtime = candidates[0]
    named = root.path if root is not None else session_root_path(handle_id)
    data = runtime.data | {"handle_id": handle_id, "host": host} | _released_root(named)
    # What was found by its mark is there, also if it can't be probed.
    status = RuntimeStatus.PRESENT if runtimes else None
    session = UnrecordedSession(
        handle_id, session_type, runtime.name, status, path, runtime.problem
    )
    if runtime.problem is not None or runtime.status is not None:
        return _Found(session, data)
    record = {"type": session_type, "data": data}
    try:
        status = await factory.runtime_status(record, transport)
        if status is RuntimeStatus.ABSENT and session_type == SessionType.DTACH:
            used = await DtachRuntime.root_in_use(transport, named)
            if used is not None and used != named:
                data |= _released_root(used)
                session = replace(session, session_root=str(used))
                status = await factory.runtime_status(record | {"data": data}, transport)
    except DiavlosError as exc:
        return _Found(replace(session, problem=f"its runtime can't be inspected: {exc}"), data)
    return _Found(replace(session, status=status), data)


def _released_root(path: PurePosixPath) -> dict[str, Any]:
    """Return session data that leaves the session root to `_remove_root`.

    Args:
        path: The path of the root, from which the runtime derives its own paths.
    """
    return {SESSION_ROOT_FIELD: OwnedResource(str(path), ResourceState.RELEASED).to_dict("path")}


def _runtimes_in(root: _Root) -> list[_Candidate]:
    """Return the dtach or screen session that a session root holds.

    Args:
        root: The session root.

    Returns:
        The sessions, not yet probed; empty if the root has the directory of neither.
    """
    found: list[_Candidate] = []
    if DTACH_DIRECTORY in root.kinds:
        data: dict[str, Any] = {"workspace": "", "stop_timeout": STOP_TIMEOUT_SECONDS}
        found.append((SessionType.DTACH, MarkedRuntime(root.handle_id, None, data)))
    if SCREEN_DIRECTORY in root.kinds:
        names = root.screen_names
        name = names[0] if len(names) == 1 else None
        problem = None
        if len(names) > 1:
            # To end one of them would remove the sockets of the others.
            problem = f"several screen sessions use its directory: {', '.join(names)}"
        data = {"workspace": "", "session_name": name or _ENDED_SCREEN}
        found.append((SessionType.SCREEN, MarkedRuntime(root.handle_id, name, data, problem)))
    return found


def _roots_command(parents: list[str]) -> str:
    """Render the command that lists the session roots of this user.

    Args:
        parents: The directories to search.

    Returns:
        A command that prints `root <path>` for each root, followed by `dtach`, `screen`, and
        `socket <name>` for what is in it.
    """
    patterns = " ".join(f"{shlex.quote(parent)}/{SESSION_ROOT_PREFIX}*" for parent in parents)
    first = shlex.quote(parents[0])
    script = (
        f"for root in {patterns}; do "
        # A symlink can lead to the first directory again, as `/private/tmp` does on macOS.
        f'parent="${{root%/*}}"; [ "$parent" = {first} ] || '
        f'[ ! "$parent" -ef {first} ] || continue; '
        # Another user can make such a name in `/tmp`.
        '[ -d "$root" ] && [ ! -L "$root" ] && [ -O "$root" ] || continue; '
        f'case "${{root##*/{SESSION_ROOT_PREFIX}}}" in *[!A-Za-z0-9_.-]*) continue;; esac; '
        "printf 'root %s\\n' \"$root\"; "
        f'[ ! -d "$root/{DTACH_DIRECTORY}" ] || echo {DTACH_DIRECTORY}; '
        f'[ -d "$root/{SCREEN_DIRECTORY}" ] || continue; echo {SCREEN_DIRECTORY}; '
        f'for socket in "$root/{SCREEN_DIRECTORY}"/*; do '
        '[ ! -S "$socket" ] && [ ! -p "$socket" ] || '
        "printf 'socket %s\\n' \"${socket##*/}\"; done; done"
    )
    # In `sh`, because a pattern without a match is an error in zsh.
    return f"sh -c {shlex.quote(script)}"


def _read_roots(output: str) -> list[_Root]:
    """Read the output of `_roots_command`.

    Args:
        output: The output of the command.

    Returns:
        The roots.
    """
    found: list[_Root] = []
    for line in output.splitlines():
        kind, _, value = line.partition(" ")
        if kind == "root":
            path = PurePosixPath(value)
            handle_id = path.name.removeprefix(SESSION_ROOT_PREFIX)
            found.append(_Root(handle_id, path, set(), []))
        elif found and kind == "socket":
            found[-1].screen_names.append(value.partition(".")[2])
        elif found:
            found[-1].kinds.add(kind)
    return found


async def _kill_jobs(transport: Transport, handle_id: str, root: PurePosixPath) -> None:
    """Kill the jobs of a session of which only the root is left.

    A job outlives its session, and only the files in the root lead to it.

    Args:
        transport: The transport reaching the host.
        handle_id: The handle of the session.
        root: The path of the session root.

    Raises:
        SessionCleanupError: If the jobs can't be inspected or killed.
    """

    async def kill() -> None:
        sessions = await find_job_sessions(transport, handle_id, root)
        await TmuxRuntime.kill_process_sessions(transport, sessions)

    try:
        await releasing(kill())
    except Exception as exc:
        failure = CleanupFailure("jobs", "processes", str(root), exc)
        raise SessionCleanupError(handle_id, [failure]) from exc


async def _remove_root(transport: Transport, handle_id: str, path: PurePosixPath) -> None:
    """Remove the session root, unless anything is mounted in it.

    Args:
        transport: The transport reaching the host.
        handle_id: The handle of the session.
        path: The path of the root.

    Raises:
        SessionSetupError: If something is mounted in the root.
        TransportError: If the mounts can't be listed, or the root can't be removed.
    """
    # The name of the root is enough, because it is unique. macOS shows `/tmp` as `/private/tmp`.
    name = shlex.quote(f"{SESSION_ROOT_PREFIX}{handle_id}")
    table = proc_or("cat /proc/self/mounts", "mount")
    points = shlex.quote(str(path / MOUNTS_DIRECTORY))
    # The mount points of a container. `rmdir` refuses one that holds a file or a mount.
    remove_points = owned_root_command(
        path, f"[ ! -d {points} ] || find {points} -depth -type d -exec rmdir -- {{}} \\;"
    )
    mounts = await transport.run(
        f"mount_table=$({table}) || exit 1; "
        f"if printf '%s\\n' \"$mount_table\" | grep -F -e {name}; then :; "
        f'else [ "$?" -eq 1 ] && {{ {remove_points}; }}; fi'
    )
    if mounts.strip():
        msg = f"something is still mounted in {path}; unmount it, then remove the directory"
        raise SessionSetupError(msg)
    await SessionRoot(transport, SessionRegistry(), handle_id, path).release()
