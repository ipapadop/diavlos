# SPDX-License-Identifier: Apache-2.0
"""The `diavlos-cli` command: sessions kept in a JSON file between runs.

It is also an example of an application built on Diavlos. It uses only what the `diavlos` package
exports, and does the three things the library leaves to its caller:

- `RegistryFile` keeps the registry in a file, and keeps two commands from changing one session.
- `connect` chooses the transport that reaches the host of a session.
- `configure_logging` decides what is logged.
"""

import argparse
import array
import asyncio
import contextlib
import fcntl
import hashlib
import io
import json
import logging
import os
import select
import shlex
import stat
import subprocess
import sys
import tempfile
import termios
import time
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Generator,
    Iterable,
    Sequence,
)
from contextlib import AbstractContextManager, asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, TypeVar, cast

from diavlos import (
    BatchSyncError,
    ContainerOptions,
    Diavlos,
    DiavlosError,
    EndedSession,
    Feature,
    FileSessionRegistry,
    ForwardCleanupError,
    ForwardSetupError,
    ForwardSpec,
    Job,
    LocalTransport,
    MountAccess,
    MountCleanupError,
    MountSpec,
    NoUsableToolError,
    ResourceState,
    ReverseForwardSpec,
    RuntimeStatus,
    Session,
    SessionCleanupError,
    SessionExecutionError,
    SessionFactory,
    SessionRegistry,
    SessionSetupError,
    SessionStateError,
    SessionStatus,
    SessionTimeoutError,
    SessionType,
    SSHFSConfig,
    SSHTransport,
    TransportError,
)

AGENT_GUIDE = "https://github.com/ipapadop/diavlos/blob/main/skills/diavlos/SKILL.md"
REGISTRY_VARIABLE = "DIAVLOS_REGISTRY"
CONNECT_TIMEOUT_SECONDS = 10
REMOTE_TIMEOUT_SECONDS = 60
PROBE_WORKERS = 8
LOCK_POLL_SECONDS = 0.05
MIN_PREFIX_LENGTH = 4
MAX_PORT = 65535
JOB_ID_LENGTH = 32
HANDLE_HELP = "handle of the session, its first characters, or its name"
ANSWER_SECONDS = 5
FAILURE = 1
INTERRUPTED = 130
BROKEN_PIPE = 141

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
_Item = TypeVar("_Item")


class SessionBusyError(SessionStateError):
    """Raised when another command uses the session that a command needs."""


class SessionEndedError(SessionStateError):
    """Raised when a command needs a session that no longer runs."""


class RegistryFile:
    """The registry file of the command line, and the locks between its commands.

    `FileSessionRegistry` saves each change, and refuses one to a session that another process
    changed. That can happen halfway through a command, so a command here first locks its session,
    and fails at once if another command has it. Commands on other sessions go on, however long the
    host of this one takes. Reading needs no lock.

    A lock ends with its process, so a crash doesn't leave it behind.

    Attributes:
        path: The JSON file, with symbolic links resolved so that every name of it shares a lock.
    """

    def __init__(self, path: Path) -> None:
        """Name the file, which is created by the first change.

        Args:
            path: The JSON file.

        Raises:
            ValueError: If the path starts with a home directory that isn't known.
        """
        try:
            self.path = path.expanduser().resolve()
        except RuntimeError as exc:
            msg = f"Can't find the home directory for {path}; name the file with --registry"
            raise ValueError(msg) from exc

    def read(self) -> SessionRegistry:
        """Load the registry for a command that changes nothing.

        Returns:
            The registry; empty if the file doesn't exist.

        Raises:
            RegistryDataError: If the file doesn't hold a valid registry.
        """
        return FileSessionRegistry(self.path)

    def _output_path(self, handle_id: str, stream: str) -> Path:
        """Return the file for the last long output of a session.

        Args:
            handle_id: The handle of a session in the registry.
            stream: The name of the stream: `stdout` or `stderr`.

        Returns:
            A path in a directory beside the registry.
        """
        return self.path.with_name(f"{self.path.name}.output") / f"{handle_id}.{stream}"

    def save_output(self, handle_id: str, stream: str, text: str) -> Path:
        """Keep the whole output of a command that is printed in part.

        It replaces the file of an earlier command in one step, so that a reader never finds a
        mix of both.

        Args:
            handle_id: The handle of a session in the registry.
            stream: The name of the stream: `stdout` or `stderr`.
            text: The output.

        Returns:
            The file, which only its owner can read.

        Raises:
            OSError: If the file can't be written.
        """
        path = self._output_path(handle_id, stream)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
                output.write(text)
            Path(name).replace(path)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
        return path

    def remove_output(self, handle_id: str) -> None:
        """Delete the output that was kept for a session that has ended.

        Args:
            handle_id: The handle of the session.
        """
        for stream in ("stdout", "stderr"):
            path = self._output_path(handle_id, stream)
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not delete %s: %s", path, type(exc).__name__)

    @asynccontextmanager
    async def session(
        self, handle_id: str, *, alone: bool = True
    ) -> AsyncGenerator[SessionRegistry]:
        """Load the registry while no other command can change one session.

        Args:
            handle_id: The handle of the session.
            alone: `True` to keep every other command from the session; `False` to share it with
                commands that pass `False` too.

        Yields:
            The registry.

        Raises:
            RegistryDataError: If the file doesn't hold a valid registry.
            SessionBusyError: If another command has the session.
        """
        async with self._shared():
            with self._session_locks(alone=alone) as lock:
                lock(handle_id)
                yield self.read()

    @asynccontextmanager
    async def new_session(self) -> AsyncGenerator[SessionRegistry]:
        """Load a registry that locks a session before it records it for the first time.

        Only the creation itself knows the handle. Without the lock, `reconcile --incomplete`
        would release the session, because its record looks like one that a crash left.

        Yields:
            The registry.

        Raises:
            RegistryDataError: If the file doesn't hold a valid registry.
        """
        async with self._shared():
            with self._session_locks() as lock:
                yield _NewSessionRegistry(self.path, lock)

    @asynccontextmanager
    async def _shared(self) -> AsyncGenerator[None]:
        """Keep out a program that locks the whole file, as version 0.1.0 of this one does.

        The commands here share this lock. If another program has it, it is tried again at
        intervals, because a blocking wait would keep the event loop from delivering an interrupt.
        """
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self.path.with_name(f"{self.path.name}.lock")
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if not _try_share(descriptor):
                print(f"Waiting for another process to release {lock_path}", file=sys.stderr)
                # Another process holds the lock, so nothing in this one can signal its release.
                while not _try_share(descriptor):  # noqa: ASYNC110
                    await asyncio.sleep(LOCK_POLL_SECONDS)
            yield
        finally:
            os.close(descriptor)

    @contextlib.contextmanager
    def _session_locks(self, *, alone: bool = True) -> Generator[Callable[[str], None]]:
        """Open the file whose bytes are the locks of the sessions.

        One byte stands for each session, at an offset that its handle gives, so no lock file is
        left for each session. The system drops these locks as soon as the process closes the
        file anywhere, so a command must not open it twice.

        Args:
            alone: `True` to keep every other command from a session; `False` to share it.

        Yields:
            A function that locks the session with a handle until this context ends. It raises
            `SessionBusyError` if another command has the session.
        """
        lock_path = self.path.with_name(f"{self.path.name}.sessions.lock")
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)

        def lock(handle_id: str) -> None:
            # 7 bytes: an offset is a signed number of 8.
            offset = int.from_bytes(hashlib.sha256(os.fsencode(handle_id)).digest()[:7])
            operation = fcntl.LOCK_EX if alone else fcntl.LOCK_SH
            try:
                fcntl.lockf(descriptor, operation | fcntl.LOCK_NB, 1, offset)
            except (BlockingIOError, PermissionError) as exc:  # Systems differ in the error.
                msg = f"Session {handle_id!r} is in use by another command; try again"
                raise SessionBusyError(msg) from exc

        try:
            yield lock
        finally:
            os.close(descriptor)


class _NewSessionRegistry(FileSessionRegistry):
    """A registry that locks a session before its record becomes visible to other commands."""

    def __init__(self, path: Path, lock: Callable[[str], None]) -> None:
        """Load the registry.

        Args:
            path: The JSON file.
            lock: The function that locks a session.
        """
        super().__init__(path)
        self._lock_session = lock

    def set_record(self, handle_id: str, *args: Any, **kwargs: Any) -> None:
        """Lock a session, and store it as `SessionRegistry.set_record()` does.

        Args:
            handle_id: The handle of the session.
            *args: The other arguments.
            **kwargs: The other keyword arguments.
        """
        self._lock_session(handle_id)
        super().set_record(handle_id, *args, **kwargs)


def _try_share(descriptor: int) -> bool:
    """Take the shared lock of an open file if no other process holds it alone.

    Args:
        descriptor: The open lock file.

    Returns:
        `True` if the lock was taken; `False` otherwise.
    """
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


class TimeLimit:
    """What `--timeout` leaves of the time of a command, counted from its start.

    Attributes:
        seconds: The time of the whole command, or `None` if it has no limit.
    """

    def __init__(self, seconds: float | None) -> None:
        """Start the clock.

        Args:
            seconds: The time of the whole command, or `None` for no limit.
        """
        self.seconds = seconds
        self._started = time.monotonic()

    def remaining(self) -> float | None:
        """Return the number of seconds left, rounded for an error that names it.

        Returns:
            The seconds, never less than 0.1, or `None` if there is no limit.
        """
        if self.seconds is None:
            return None
        return max(0.1, round(self.seconds - (time.monotonic() - self._started), 1))

    async def apply(self, awaitable: Awaitable[_T], outcome: str, *, extra: float = 0) -> _T:
        """Await something until the time is over.

        It is then cancelled, and awaited to its end so that it can release its locks. A step that
        restores a mount or forward gets up to 10 seconds for that, as after an interrupt.

        Args:
            awaitable: The awaitable to wait for.
            outcome: The text about the command for the error.
            extra: The number of seconds to wait longer.

        Returns:
            The result of the awaitable.

        Raises:
            SessionTimeoutError: If the time is over first.
        """
        task = asyncio.ensure_future(awaitable)
        remaining = self.remaining()
        try:
            await asyncio.wait([task], timeout=None if remaining is None else remaining + extra)
            if task.done():
                return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait([task])
        if not task.cancelled():
            task.exception()  # Asked for, so that the loop doesn't report it as lost.
        msg = f"The session did not answer within {self.seconds} seconds, {outcome}"
        raise SessionTimeoutError(msg)


def connect(registry: SessionRegistry, host: str | None) -> Diavlos:
    """Return an entry point for the sessions of one host.

    A `Diavlos` reaches every session through its one transport, and refuses a session on another
    host, so each session needs the entry point of its own host.
    A record names no machine for a local session, so a registry file must stay on one machine.

    Args:
        registry: The registry holding the sessions.
        host: The SSH host, such as `user@address`, or `None` for the local machine.

    Returns:
        The entry point.
    """
    transport = (
        LocalTransport()
        if host is None
        # Never prompt: several hosts are asked at once. `attach` still uses the terminal.
        # The connect timeout doesn't cover a shared connection whose host stopped answering.
        else SSHTransport(
            host,
            batch_mode=True,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            timeout=REMOTE_TIMEOUT_SECONDS,
        )
    )
    return Diavlos(transport, SessionFactory(), registry, host)


def get_record(registry: SessionRegistry, handle_id: str) -> dict[str, Any]:
    """Return the record of a session that must exist.

    Args:
        registry: The registry to search.
        handle_id: The handle of the session.

    Returns:
        The registry record.

    Raises:
        RegistryDataError: If this version can't read the record.
        SessionStateError: If the registry has no such session.
    """
    record = registry.get_record(handle_id)
    if record is None:
        msg = f"No session has the handle {handle_id!r}"
        raise SessionStateError(msg)
    return record


def session_name(record: dict[str, Any]) -> str | None:
    """Return the name that the tmux session, screen session, or container of a record has.

    Args:
        record: The record of the session.

    Returns:
        The name; `None` for a dtach session, which has none, and for a container whose record
        lacks it.
    """
    data = record["data"]
    if record["type"] != SessionType.DOCKER:
        return data.get("name")
    return data["runtime"].get("name")


def holds_text(value: object, text: str) -> bool:
    """Return whether a JSON value is a text, or holds it at any depth, also as a key.

    Args:
        value: The value.
        text: The text.
    """
    if isinstance(value, dict):
        members = cast("dict[str, object]", value)
        value = [*members, *members.values()]
    if isinstance(value, list):
        return any(holds_text(item, text) for item in cast("list[object]", value))
    return value == text


def resolve_handle(registry: SessionRegistry, reference: str) -> str:
    """Return the handle of the session that a user named.

    A session is never guessed: all sessions that match by name or by prefix count together, so
    that `terminate` can't end one of several. A record that can't be read matches if it holds the
    name anywhere, because another version can store the name in another place.

    Args:
        registry: The registry to search.
        reference: A handle, the start of one, or the name of a session.

    Returns:
        The handle; the reference itself if nothing matches, so that the command reports it.

    Raises:
        SessionStateError: If several sessions match.
    """
    handles = registry.list_handles(include_incomplete=True)
    if reference in handles or reference in registry.unreadable:
        return reference
    names = {handle_id: session_name(get_record(registry, handle_id)) for handle_id in handles}
    for handle_id, unreadable in registry.unreadable.items():
        names[handle_id] = reference if holds_text(unreadable.record, reference) else None
    matches = [
        handle_id
        for handle_id, name in names.items()
        if name == reference
        or (len(reference) >= MIN_PREFIX_LENGTH and handle_id.startswith(reference))
    ]
    if len(matches) > 1:
        found = ", ".join(f"{handle_id} ({names[handle_id] or '-'})" for handle_id in matches)
        msg = f"Several sessions match {reference!r}, so use a handle: {found}"
        raise SessionStateError(msg)
    return matches[0] if matches else reference


def connect_to(registry: SessionRegistry, handle_id: str) -> Diavlos:
    """Return the entry point for the host of one session.

    Args:
        registry: The registry holding the session.
        handle_id: The handle of the session.

    Returns:
        The entry point.

    Raises:
        SessionStateError: If the registry has no such session.
    """
    return connect(registry, get_record(registry, handle_id)["data"]["host"])


async def open_session(file: RegistryFile, handle_id: str) -> Session:
    """Rebuild a running session, restoring any of its mounts and forwards that are down.

    The lock is released on return, so a long command or attach doesn't keep other commands from
    the session. The returned session is only for running commands, not for changing its mounts or
    forwards, which needs the lock. It doesn't notice if another process terminates the session:
    its next command fails, and can leave an empty session root in `/tmp`.

    Args:
        file: The registry file.
        handle_id: The handle of the session.

    Returns:
        The session. The caller closes it.

    Raises:
        SessionBusyError: If another command has the session.
        SessionStateError: If the session doesn't exist, no longer runs, or is incomplete.
    """
    while True:
        # Two commands must not restore the same mount. One that has nothing to restore shares
        # the session, so that commands can start at the same time.
        alone = has_resources(get_record(file.read(), handle_id))
        async with file.session(handle_id, alone=alone) as registry:
            if alone or not has_resources(get_record(registry, handle_id)):
                return await rebuild_session(registry, handle_id)


async def open_jobs(
    file: RegistryFile, handle_id: str
) -> AbstractContextManager[Session | EndedSession]:
    """Open a session for its jobs, which can outlive it.

    Args:
        file: The registry file.
        handle_id: The handle of the session.

    Returns:
        A context that gives the session, or what is left of one that no longer runs.

    Raises:
        SessionBusyError: If another command has the session.
        SessionStateError: If the session doesn't exist or is incomplete, or if it no longer runs
            and left no jobs.
    """
    try:
        return await open_session(file, handle_id)
    except SessionEndedError:
        ended = await connect_to(file.read(), handle_id).get_ended_session(handle_id)
        if ended is None:
            raise
        return contextlib.nullcontext(ended)


def has_resources(record: dict[str, Any]) -> bool:
    """Return whether a session has mounts or forwards, which its next use may restore.

    Args:
        record: The registry record of the session.
    """
    return any(record["data"].get(key) for key in ("mounts", "forwards", "reverse_forwards"))


async def rebuild_session(registry: SessionRegistry, handle_id: str) -> Session:
    """Rebuild a running session whose lock is held.

    The session can change its record for as long as the caller holds the lock alone.

    Args:
        registry: The registry, loaded under the lock.
        handle_id: The handle of the session.

    Returns:
        The session. The caller closes it.

    Raises:
        SessionStateError: If the session doesn't exist, no longer runs, or is incomplete.
    """
    state = get_record(registry, handle_id)["state"]
    if state != "active":
        msg = f"Session {handle_id!r} is {state}; end it with: diavlos-cli terminate {handle_id}"
        raise SessionStateError(msg)
    diavlos = connect_to(registry, handle_id)
    session = await diavlos.get_session(handle_id)
    if session is None:
        if await diavlos.session_status(handle_id) is not SessionStatus.ENDED:
            # It can still run, so the error must not suggest to end it.
            msg = f"The record of session {handle_id!r} can't be used"
            raise SessionStateError(msg)
        msg = (
            f"Session {handle_id!r} no longer runs; "
            f"release it with: diavlos-cli terminate {handle_id}"
        )
        raise SessionEndedError(msg)
    return session


@asynccontextmanager
async def locked_session(file: RegistryFile, handle_id: str) -> AsyncGenerator[Session]:
    """Rebuild a running session, and keep other commands from it for as long as it is used.

    A command that changes the forwards of a session needs the lock to its end, because each step
    of the change is saved.

    Args:
        file: The registry file.
        handle_id: The handle of the session.

    Yields:
        The session.

    Raises:
        SessionBusyError: If another command has the session.
        SessionStateError: If the session doesn't exist, no longer runs, or is incomplete.
    """
    async with file.session(handle_id) as registry:
        with await rebuild_session(registry, handle_id) as session:
            yield session


def lift_time_limit(session: Session) -> None:
    """Let what a session runs next take longer than the calls that rebuilt it.

    Args:
        session: The session.
    """
    if isinstance(session.transport, SSHTransport):
        session.transport.timeout = None


async def for_each(
    function: Callable[[_Item], Awaitable[_T]],
    items: Iterable[_Item],
    slots: asyncio.Semaphore | None = None,
) -> list[_T]:
    """Call a function for each item, several at once.

    If a call fails, the others still finish before the error is raised, because the caller can then
    close what they use.

    Args:
        function: The function.
        items: The items.
        slots: The limit, to share one with other calls; `PROBE_WORKERS` calls by default.

    Returns:
        The results, in the order of the items.
    """
    limit = asyncio.Semaphore(PROBE_WORKERS) if slots is None else slots

    async def limited(item: _Item) -> _T:
        async with limit:
            return await function(item)

    tasks = [asyncio.create_task(limited(item)) for item in items]
    try:
        return await asyncio.gather(*tasks)
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)


async def probe(registry: SessionRegistry) -> dict[str, SessionStatus | Exception]:
    """Ask the host of each session for its status, several at once.

    Args:
        registry: The registry holding the sessions.

    Returns:
        The status of each handle, or the error if its host couldn't answer.
    """

    async def status(handle_id: str) -> SessionStatus | Exception:
        """Return one status, or the error, so that one host can't hide the others."""
        try:
            return await connect_to(registry, handle_id).session_status(handle_id)
        except Exception as exc:
            return exc

    handle_ids = registry.list_handles(include_incomplete=True)
    statuses = dict(zip(handle_ids, await for_each(status, handle_ids), strict=True))
    return statuses | dict.fromkeys(registry.unreadable, SessionStatus.UNUSABLE)


async def create(file: RegistryFile, args: argparse.Namespace) -> int:
    """Create a session of a named type and print its handle.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.

    Raises:
        ValueError: If the workspace on a remote host is relative.
    """
    session_type = SessionType(args.type)
    options: dict[str, Any]
    if session_type is SessionType.DOCKER:
        options = docker_options(args)
    else:
        options = {"workspace": host_workspace(args.workspace, args.host)}
        if session_type is SessionType.TMUX or session_type is SessionType.SCREEN:
            options["name"] = args.name
        else:
            options["keep_log"] = args.keep_log
    # `create screen` doesn't have the option.
    if getattr(args, "session_root_parent", None) is not None:
        options["session_root_parent"] = args.session_root_parent

    async def start(diavlos: Diavlos, user_data: object) -> Session:
        return await diavlos.create_session(session_type, user_data=user_data, **options)

    with await create_recorded(file, args, start) as session:
        print(session.handle_id)
    return 0


async def create_auto(file: RegistryFile, args: argparse.Namespace) -> int:
    """Create a session of the type that Diavlos picks, and print its handle.

    The picked type is printed on stderr, so that stdout holds only the handle.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.

    Raises:
        ValueError: If the workspace is relative on a remote host or in a container, or only one of
            `--image` and `--need isolation` is given.
    """
    isolation = Feature.ISOLATION in args.need
    # The library refuses these too, but names its own arguments.
    if args.image is not None and not isolation:
        msg = "--image needs --need isolation"
        raise ValueError(msg)
    if isolation and not args.image:
        msg = "--need isolation needs --image"
        raise ValueError(msg)
    workspace = args.workspace
    # The library refuses an empty workspace, which would become the current directory here.
    if workspace:
        if not isolation:
            workspace = host_workspace(workspace, args.host)
        elif not workspace.startswith("/"):
            msg = f"The workspace in a container must be an absolute path: {workspace!r}"
            raise ValueError(msg)

    async def start(diavlos: Diavlos, user_data: object) -> Session:
        return await diavlos.create_auto_session(
            workspace=workspace,
            required_features=args.need,
            image=args.image,
            session_root_parent=args.session_root_parent,
            user_data=user_data,
        )

    with await create_recorded(file, args, start) as session:
        print(f"Picked {session.session_type}", file=sys.stderr)
        print(session.handle_id)
    return 0


def host_workspace(workspace: str, host: str | None) -> str:
    """Return the workspace of a session that runs on a host, not in a container.

    Args:
        workspace: The argument.
        host: The SSH host, or `None` for the local machine.

    Returns:
        The workspace, made absolute if the host is the local machine.

    Raises:
        ValueError: If the workspace is empty, or relative on a remote host.
    """
    if host is None:
        return absolute_path(workspace)
    if not workspace.startswith("/"):
        msg = f"The workspace on a remote host must be an absolute path: {workspace!r}"
        raise ValueError(msg)
    return workspace


async def create_recorded(
    file: RegistryFile,
    args: argparse.Namespace,
    start: Callable[[Diavlos, object], Coroutine[Any, Any, Session]],
) -> Session:
    """Create a session in the registry file, and release it if the command is interrupted.

    Args:
        file: The registry file.
        args: The parsed arguments.
        start: A coroutine function that creates the session through the entry point of the host,
            and stores the data that it is given as `user_data`.

    Returns:
        The session. The caller closes it.
    """
    user_data = {
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "label": args.label,
    }
    async with file.new_session() as registry:
        existing = registry.list_handles(include_incomplete=True)
        creation = asyncio.create_task(start(connect(registry, args.host), user_data))
        try:
            await asyncio.wait([creation])
        except asyncio.CancelledError:
            # An interrupt reaches a running command as a cancellation. Diavlos then releases
            # what it made, but first waits for a step that it can't stop, such as an image
            # pull. A second interrupt ends that wait, because it cancels every task.
            print(
                "Interrupted; waiting for the current step to end before releasing the session. "
                "Interrupt again to stop waiting.",
                file=sys.stderr,
            )
            creation.cancel()
            while not creation.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait([creation])
            if not creation.cancelled() and creation.exception() is None:
                creation.result().close()
            for handle_id in registry.list_handles(include_incomplete=True):
                if handle_id not in existing:
                    print(f"To release it: diavlos-cli terminate {handle_id}", file=sys.stderr)
            raise
        return creation.result()


async def show_tools(file: RegistryFile, args: argparse.Namespace) -> int:  # noqa: ARG001
    """Print which session types can be used on a host.

    It doesn't read the registry, so it works also if the file is damaged.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status, which is 0 also if no type can be used.
    """
    statuses = await connect(SessionRegistry(), args.host).check_tools()
    if args.json:
        rows = [
            {
                "type": status.session_type,
                "usable": status.usable,
                "version": status.version,
                "features": sorted(status.features),
                "reason": status.reason,
            }
            for status in statuses
        ]
        print(json.dumps(rows, indent=2))
        return 0
    layout = "{:<6}  {:<6}  {:<10}  {:<29}  {}"
    print(layout.format("TYPE", "USABLE", "VERSION", "FEATURES", "REASON"))
    for status in statuses:
        usable = "yes" if status.usable else "no"
        features = ",".join(sorted(status.features)) or "-"
        version, reason = (printable(value or "-") for value in (status.version, status.reason))
        print(layout.format(status.session_type, usable, version, features, reason))
    return 0


def absolute_path(path: str) -> str:
    """Return a local path as an absolute one.

    This reads only the working directory of the process, so it doesn't block the event loop.

    Args:
        path: The path, which can be relative to the working directory.

    Returns:
        The absolute path, with any symbolic link or `..` in it kept.

    Raises:
        ValueError: If the path is empty, as that of an unset variable. It would become the working
            directory.
    """
    if not path:
        msg = "A path must not be empty; use . for the current directory"
        raise ValueError(msg)
    return str(Path(path).absolute())


def docker_options(args: argparse.Namespace) -> dict[str, Any]:
    """Return the options of a Docker session.

    Args:
        args: The parsed arguments.

    Returns:
        The keyword arguments for `create_session()`.

    Raises:
        MountConfigurationError: If the options for mounts can't be used.
        ValueError: If a container option isn't valid.
    """
    config = mount_config(args)
    if (args.late_mount_root is None) != (config is None):
        msg = "--late-mount-root and --source-host need each other"
        raise ValueError(msg)
    return {
        "image": args.image,
        "name": args.name,
        "forwards": args.forward,
        "late_mount_root": args.late_mount_root,
        "mount_config": config,
        "options": ContainerOptions(
            environment=environment(args),
            working_dir=args.workdir,
            user=args.user,
            command=args.command,
            mem_limit=args.memory,
            cpus=args.cpus,
            gpus=args.gpus,
            devices=tuple(args.device),
            network=args.network,
        ),
    }


def environment(args: argparse.Namespace) -> dict[str, str] | None:
    """Return the environment variables that `--env` sets.

    Args:
        args: The parsed arguments.

    Returns:
        The variables, or `None` if there are none, so that the command needs no subshell.
    """
    return dict(args.env) if args.env else None


def mount_config(args: argparse.Namespace) -> SSHFSConfig | None:
    """Return how the session host reaches this machine for a mount.

    Args:
        args: The parsed arguments.

    Returns:
        The configuration, or `None` if no source host is named.

    Raises:
        MountConfigurationError: If a value can't be used.
        ValueError: If an option has no effect without a source host.
    """
    if args.source_host is None:
        has_port = args.source_port is not None
        if has_port or args.identity_file or args.known_hosts_file or args.sshfs_option:
            msg = "The options for the connection of a mount need --source-host"
            raise ValueError(msg)
        return None
    return SSHFSConfig(
        source_host=args.source_host,
        port=22 if args.source_port is None else args.source_port,
        identity_file=args.identity_file,
        known_hosts_file=args.known_hosts_file,
        options=tuple(args.sshfs_option),
    )


def session_details(record: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return what `create` stored about a session, if it did.

    The registry leaves this data to the application. It is absent if another application made the
    session, or if `create` was killed before it stored it.

    Args:
        record: The record of the session.

    Returns:
        The time at which the session was created, and its label.
    """
    details = record["user_data"]
    if not isinstance(details, dict):
        return None, None
    values = (cast("dict[object, object]", details).get(key) for key in ("created_at", "label"))
    created_at, label = (value if isinstance(value, str) else None for value in values)
    return created_at, label


def session_row(
    registry: SessionRegistry, handle_id: str, status: SessionStatus | Exception
) -> dict[str, Any]:
    """Return what the registry and a probe say about a session.

    Args:
        registry: The registry holding the session.
        handle_id: The handle of the session.
        status: The status, or the error if its host couldn't answer.

    Returns:
        The row. Only the handle, the status, and the error are set if the record can't be read.
    """
    failed = isinstance(status, Exception)
    row: dict[str, Any] = {
        "handle_id": handle_id,
        "name": None,
        "type": None,
        "host": None,
        "status": "unreachable" if failed else status.value,
        "error": str(status).strip() if failed else None,
        "created_at": None,
        "label": None,
    }
    if handle_id in registry.unreadable:
        return row | {"error": registry.unreadable[handle_id].reason}
    record = get_record(registry, handle_id)
    created_at, label = session_details(record)
    return row | {
        "name": session_name(record),
        "type": record["type"],
        "host": record["data"]["host"],
        "created_at": created_at,
        "label": label,
    }


async def list_sessions(file: RegistryFile, args: argparse.Namespace) -> int:
    """Print each session with its type, host, and status.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    if args.unrecorded:
        return await list_unrecorded(file, args)
    require_unrecorded(args)
    registry = file.read()
    rows = [
        session_row(registry, handle_id, status)
        for handle_id, status in (await probe(registry)).items()
    ]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    layout = "{:<36}  {:<16}  {:<6}  {:<11}  {:<25}  {:<20}  {}"
    print(layout.format("HANDLE", "NAME", "TYPE", "STATUS", "CREATED", "HOST", "LABEL"))
    for row in rows:
        name, created, label = (
            printable(row[key] or "-") for key in ("name", "created_at", "label")
        )
        # Without a type, the record can't be read, so the host isn't known.
        host = row["host"] or ("local" if row["type"] else "-")
        # The handle of a record that can't be read can be any text.
        handle_id = printable(row["handle_id"])
        values = (handle_id, name, row["type"] or "-", row["status"], created, host, label)
        print(layout.format(*values))
        if row["error"] is not None:
            print(f"{handle_id}: {printable_lines(row['error'])}", file=sys.stderr)
    return 0


def require_unrecorded(args: argparse.Namespace) -> None:
    """Refuse the options that only a command with `--unrecorded` uses.

    Args:
        args: The parsed arguments, without `--unrecorded`.

    Raises:
        ValueError: If one of them is given.
    """
    if given := search_options(args):
        msg = f"{given[0]} needs --unrecorded"
        raise ValueError(msg)


def search_options(args: argparse.Namespace) -> list[str]:
    """Return the options that say where to search, as they were given.

    Args:
        args: The parsed arguments of a command that has `add_unrecorded_options`.

    Returns:
        Each option, followed by its value.
    """
    values = {"--host": args.host, "--session-root-parent": args.session_root_parent}
    return [
        word for option, value in values.items() if value is not None for word in (option, value)
    ]


def print_unrecorded(rows: list[dict[str, str | None]]) -> None:
    """Print a table of the sessions that no record names, and their problems on stderr.

    Args:
        rows: The sessions.
    """
    layout = "{:<36}  {:<16}  {:<6}  {:<8}  {:<20}  {}"
    print(layout.format("HANDLE", "NAME", "TYPE", "STATUS", "HOST", "DIRECTORY"))
    for row in rows:
        name, kind, root = (printable(row[key] or "-") for key in ("name", "type", "session_root"))
        host = row["host"] or "local"
        print(layout.format(row["handle_id"], name, kind, row["status"], host, root))
        if row["error"] is not None:
            print(f"{row['handle_id']}: {printable_lines(row['error'])}", file=sys.stderr)


async def list_unrecorded(file: RegistryFile, args: argparse.Namespace) -> int:
    """Print the sessions on one host that the registry file doesn't name.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status, which is 0 also if a session type couldn't be searched.
    """
    report = await connect(file.read(), args.host).find_unrecorded_sessions(
        session_root_parent=args.session_root_parent
    )
    # Another command may have recorded a session since. It does so before the session exists.
    registry = file.read()
    recorded = {*registry.list_handles(include_incomplete=True), *registry.unreadable}
    statuses = {
        RuntimeStatus.PRESENT: SessionStatus.ACTIVE,
        RuntimeStatus.ABSENT: SessionStatus.ENDED,
        None: SessionStatus.UNKNOWN,
    }
    rows = [
        {
            "handle_id": session.handle_id,
            "name": session.name,
            "type": session.session_type,
            "host": args.host,
            "status": statuses[session.status].value,
            "error": session.problem,
            "session_root": session.session_root,
        }
        for session in report.sessions
        if session.handle_id not in recorded
    ]
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print_unrecorded(rows)
    for session_type, reason in report.not_searched.items():
        print(f"{session_type} was not searched: {printable_lines(reason)}", file=sys.stderr)
    if rows:
        print(
            f"{file.path} does not name these sessions. They can belong to another registry, such "
            "as that of another agent. To end one that is yours: "
            "diavlos-cli terminate --unrecorded HANDLE",
            file=sys.stderr,
        )
    return 0


async def inspect(file: RegistryFile, args: argparse.Namespace) -> int:
    """Print the status and the whole record of one session as JSON.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    registry = file.read()
    status = await connect_to(registry, args.handle).session_status(args.handle)
    print(json.dumps({"status": status, **get_record(registry, args.handle)}, indent=2))
    return 0


def command_line(name: str, words: list[str]) -> str:
    """Return the line of shell that the last arguments of a command name.

    Args:
        name: The name of the command, for the error.
        words: The arguments.

    Returns:
        The line of shell.

    Raises:
        ValueError: If there are no arguments.
    """
    # Python versions differ in whether argparse removes the `--` before the command.
    words = words[1:] if words[:1] == ["--"] else words
    if not words:
        msg = f"{name} needs a command to run"
        raise ValueError(msg)
    # One argument is a line of shell; several are the words of one command.
    return words[0] if len(words) == 1 else shlex.join(words)


async def write_output(
    stdout: str, stderr: str, limit: int, save: Callable[[str, str], Path] | None = None
) -> None:
    """Print the output of a command, without the middle of a stream that has too many lines.

    The end is the larger part, because most programs report their result there.

    Args:
        stdout: The text that the command wrote to stdout.
        stderr: The text that the command wrote to stderr.
        limit: The most lines to print of each stream, or -1 to print all.
        save: A function that keeps a stream that is printed in part, given its name and its text,
            and returns the file. If it fails, all lines are printed. `None` if the output can be
            read again.
    """
    for name, text, stream in (("stdout", stdout, sys.stdout), ("stderr", stderr, sys.stderr)):
        count = text.count("\n") + (not text.endswith("\n") and bool(text))
        if limit < 0 or count <= limit:
            stream.write(text)
            continue
        where = "without --max-lines, all are printed"
        if save is not None:
            try:
                where = f"all are in {await asyncio.to_thread(save, name, text)}"
            except OSError as exc:
                logger.warning("Could not save the output: %s", type(exc).__name__)
                stream.write(text)
                continue
        lines = text.split("\n")
        head = limit // 4
        end = count - (limit - head)
        stream.write("".join(f"{line}\n" for line in lines[:head]))
        stream.write(f"[diavlos-cli: {count - limit} lines left out; {where}]\n")
        stream.write("\n".join(lines[end:]))


async def execute(file: RegistryFile, args: argparse.Namespace) -> int:
    """Run a command in a session, and print its output once it ends or the time is over.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status of the command.

    Raises:
        ValueError: If there is no command.
    """
    limit = TimeLimit(args.timeout)
    command = command_line("exec", args.command)
    save = partial(file.save_output, args.handle)
    opening = open_session(file, args.handle)
    with await limit.apply(opening, "so the command was not started") as session:
        lift_time_limit(session)  # `--timeout` limits the command
        try:
            result = await session.run(
                command, cwd=args.cwd, env=environment(args), timeout=limit.remaining()
            )
        except (SessionTimeoutError, SessionExecutionError) as exc:
            await write_output(exc.stdout, exc.stderr, args.max_lines, save)
            if exc.stderr and not exc.stderr.endswith("\n"):
                sys.stderr.write("\n")  # so that the error starts a line
            raise
    await write_output(result.stdout, result.stderr, args.max_lines, save)
    return result.exit_code


async def start(file: RegistryFile, args: argparse.Namespace) -> int:
    """Start a command in the background of a session, and print the ID of its job.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.

    Raises:
        ValueError: If there is no command.
    """
    command = command_line("start", args.command)
    with await open_session(file, args.handle) as session:
        print((await session.start_job(command, cwd=args.cwd, env=environment(args))).id)
    return 0


async def interrupt(file: RegistryFile, args: argparse.Namespace) -> int:
    """Stop the command that keeps the shell of a session busy.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    limit = TimeLimit(args.timeout)
    opening = open_session(file, args.handle)
    with await limit.apply(opening, "so nothing was interrupted") as session:
        # The extra time lets `interrupt()` report a busy shell itself, and finish once it is free.
        interrupting = session.interrupt(timeout=limit.remaining() or args.timeout)
        await limit.apply(interrupting, "so the command may still run", extra=ANSWER_SECONDS)
    return 0


async def capture(file: RegistryFile, args: argparse.Namespace) -> int:
    """Print the recent output of the terminal of a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_session(file, args.handle) as session:
        sys.stdout.write(await session.capture_output(lines=args.lines))
    return 0


async def get_job(session: Session | EndedSession, job_id: str) -> Job:
    """Return a job that must exist.

    Args:
        session: The session of the job.
        job_id: The ID of the job, or its first characters if no other job has the same.

    Returns:
        The job.

    Raises:
        SessionStateError: If the session has no such job, or several.
    """
    if MIN_PREFIX_LENGTH <= len(job_id) < JOB_ID_LENGTH:
        matches = [job for job in await session.list_jobs() if job.id.startswith(job_id)]
        if len(matches) > 1:
            found = ", ".join(job.id for job in matches)
            msg = f"Several jobs match {job_id!r}: {found}"
            raise SessionStateError(msg)
        job = matches[0] if matches else None
    else:
        job = await session.get_job(job_id)
    if job is None:
        msg = f"No job has the ID {job_id!r}"
        raise SessionStateError(msg)
    return job


def printable(text: str) -> str:
    """Escape what could control a terminal, because a session can rewrite the text.

    Args:
        text: The text.

    Returns:
        The text, with an escape sequence in place of each character that isn't printable.
    """
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def printable_lines(text: str) -> str:
    """Escape what could control a terminal in each line of an error.

    Args:
        text: The text of the error, which can hold the output of a command in a session.

    Returns:
        The text without surrounding white space, with its line breaks kept.
    """
    return "\n".join(map(printable, text.strip().splitlines()))


async def job_rows(
    session: Session | EndedSession, slots: asyncio.Semaphore | None = None
) -> list[dict[str, str]]:
    """Return each job of a session with its status and command, oldest first.

    Args:
        session: The session.
        slots: The limit for the jobs to ask at once, as for `for_each()`.

    Returns:
        The rows, without the jobs that were removed after they were listed.
    """

    async def describe(job: Job) -> dict[str, str] | None:
        """Return one row, or `None` if the job was removed after it was listed."""
        try:
            status = await job.status()
        except SessionExecutionError:
            if await session.get_job(job.id) is None:
                return None
            raise
        return {"id": job.id, "status": status, "command": job.command}

    described = await for_each(describe, await session.list_jobs(), slots)
    return [row for row in described if row is not None]


def print_jobs(rows: list[dict[str, str]]) -> None:
    """Print a table of jobs.

    Args:
        rows: The jobs.
    """
    layout = "{:<32}  {:<9}  {}"
    print(layout.format("JOB", "STATUS", "COMMAND"))
    for row in rows:
        first, *rest = map(printable, row["command"].splitlines() or [""])
        print(layout.format(row["id"], row["status"], f"{first} ..." if rest else first))


async def list_jobs(file: RegistryFile, args: argparse.Namespace) -> int:
    """Print each job of a session with its status and command, oldest first.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_jobs(file, args.handle) as session:
        rows = await job_rows(session)
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print_jobs(rows)
    return 0


async def session_contents(
    session: Session | EndedSession, slots: asyncio.Semaphore | None = None
) -> dict[str, Any]:
    """Return the jobs and forwards of a session.

    Args:
        session: The session.
        slots: The limit for the jobs to ask at once, as for `for_each()`.

    Returns:
        The rows of both.
    """
    forwards = [] if isinstance(session, EndedSession) else forward_rows(session)
    return {"jobs": await job_rows(session, slots), "forwards": forwards}


async def report_all(registry: SessionRegistry) -> list[dict[str, Any]]:
    """Return each session with its jobs and forwards, and change nothing.

    It takes no lock: a command can lock only one session, and nothing here is restored. So it
    doesn't open a session with mounts or forwards, which would restore those that are down.

    Args:
        registry: The registry holding the sessions.

    Returns:
        The rows. The jobs and forwards are `None` if they weren't read.
    """
    slots = asyncio.Semaphore(PROBE_WORKERS)
    statuses = await probe(registry)

    async def report(handle_id: str) -> dict[str, Any]:
        """Return one row, with the error in it, so that one session can't hide the others."""
        status = statuses[handle_id]
        row = session_row(registry, handle_id, status) | {"jobs": None, "forwards": None}
        try:
            if status is SessionStatus.ACTIVE and not has_resources(
                get_record(registry, handle_id)
            ):
                with await rebuild_session(registry, handle_id) as session:
                    row |= await session_contents(session, slots)
            elif status is SessionStatus.ENDED:
                ended = await connect_to(registry, handle_id).get_ended_session(handle_id)
                if ended is not None:
                    row |= await session_contents(ended, slots)
        except Exception as exc:
            row["error"] = str(exc).strip() or type(exc).__name__
        return row

    return await for_each(report, statuses)


def print_report(row: dict[str, Any]) -> None:
    """Print a session with its jobs and forwards.

    Args:
        row: The row of the session, with its `session_contents()`.
    """
    for key in ("handle_id", "name", "type", "host", "status", "label"):
        if row[key] is not None:
            print(f"{key.removesuffix('_id')}: {printable(row[key])}")
    if row["error"] is not None:
        print(f"error: {printable_lines(row['error'])}")
    elif row["jobs"] is None and row["status"] == SessionStatus.ACTIVE:
        print(f"jobs and forwards: run diavlos-cli status {row['handle_id']}")
    if row["jobs"]:
        print_jobs(row["jobs"])
    if row["forwards"]:
        print_forwards(row["forwards"])


async def show_status(file: RegistryFile, args: argparse.Namespace) -> int:
    """Print one session or all, with jobs and forwards, so that one call shows what runs.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    registry = file.read()
    if args.handle is None:
        rows = await report_all(registry)
    else:
        with await open_jobs(file, args.handle) as session:
            ended = isinstance(session, EndedSession)
            status = SessionStatus.ENDED if ended else SessionStatus.ACTIVE
            row = session_row(registry, args.handle, status)
            rows = [row | await session_contents(session)]
    if args.json:
        print(json.dumps(rows if args.handle is None else rows[0], indent=2))
        return 0
    for number, row in enumerate(rows):
        if number:
            print()
        print_report(row)
    return 0


async def logs(file: RegistryFile, args: argparse.Namespace) -> int:
    """Copy what a job wrote to stdout and stderr.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_jobs(file, args.handle) as session:
        job = await get_job(session, args.job)
        if args.follow or args.max_lines < 0:
            async for chunk in job.stream(follow=args.follow):
                stream = sys.stdout if chunk.stream == "stdout" else sys.stderr
                stream.write(chunk.text)
                stream.flush()
            return 0
        parts: dict[str, list[str]] = {"stdout": [], "stderr": []}
        try:
            async for chunk in job.stream(follow=False):
                parts[chunk.stream].append(chunk.text)
        finally:  # An error in between doesn't hide what was read.
            await write_output("".join(parts["stdout"]), "".join(parts["stderr"]), args.max_lines)
    return 0


async def wait(file: RegistryFile, args: argparse.Namespace) -> int:
    """Wait for a job to end, and print its output.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status of the job.
    """
    limit = TimeLimit(args.timeout)
    outcome = "so the state of the job is unknown"
    with await limit.apply(open_jobs(file, args.handle), outcome) as session:
        job = await limit.apply(get_job(session, args.job), outcome)
        result = await job.wait(limit.remaining())
    await write_output(result.stdout, result.stderr, args.max_lines)
    return result.exit_code


async def cancel(file: RegistryFile, args: argparse.Namespace) -> int:
    """End the processes of a job, or keep it from starting.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_jobs(file, args.handle) as session:
        await (await get_job(session, args.job)).cancel()
    return 0


async def remove_job(file: RegistryFile, args: argparse.Namespace) -> int:
    """Delete the output and the exit code of a job that has ended.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_jobs(file, args.handle) as session:
        await (await get_job(session, args.job)).remove()
    return 0


async def push(file: RegistryFile, args: argparse.Namespace) -> int:
    """Copy a file or directory from this machine to a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_session(file, args.handle) as session:
        lift_time_limit(session)
        await session.push(args.local, args.remote)
    return 0


async def push_manifest(file: RegistryFile, args: argparse.Namespace) -> int:
    """Copy the files that a JSON manifest lists from this machine to a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_session(file, args.handle) as session:
        lift_time_limit(session)
        await session.push_manifest(
            args.manifest, args.base_path, max_concurrency=args.max_concurrency
        )
    return 0


async def pull(file: RegistryFile, args: argparse.Namespace) -> int:
    """Copy a file or directory from a session to this machine.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_session(file, args.handle) as session:
        lift_time_limit(session)
        await session.pull(args.remote, args.local)
    return 0


def address(host: str, port: int | None) -> str:
    """Join a host and a port, with an IPv6 address in brackets.

    Args:
        host: The host.
        port: The port.

    Returns:
        The address.
    """
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


async def forward(file: RegistryFile, args: argparse.Namespace) -> int:
    """Make a port of a session reachable on this machine, and print the local port.

    The tunnel is a process of its own, so it stays open after this one exits.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    spec = ForwardSpec(
        session_port=args.remote_port, caller_port=args.local_port, target_host=args.target_host
    )
    async with locked_session(file, args.handle) as session:
        (added,) = await session.add_forwards([spec])
    print(added.caller_port)
    return 0


async def reverse_forward(file: RegistryFile, args: argparse.Namespace) -> int:
    """Make a port of this machine reachable from a session, and print the address to use there.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    spec = ReverseForwardSpec(
        caller_port=args.local_port, session_port=args.remote_port, target_host=args.local_host
    )
    async with locked_session(file, args.handle) as session:
        (added,) = await session.add_reverse_forwards([spec])
    print(address(added.session_host, added.session_port))
    return 0


def forward_rows(session: Session) -> list[dict[str, Any]]:
    """Return each forward and reverse forward of a session.

    Args:
        session: The session.

    Returns:
        The rows.
    """
    return [
        {
            "type": "forward",
            "local_host": "127.0.0.1",
            "local_port": item.caller_port,
            "remote_host": item.spec.target_host,
            "remote_port": item.spec.session_port,
            "open": item.state is ResourceState.OWNED,
        }
        for item in session.forwards
    ] + [
        {
            "type": "reverse",
            "local_host": item.spec.target_host,
            "local_port": item.caller_port,
            "remote_host": item.session_host,
            "remote_port": item.session_port,
            "open": item.state is ResourceState.OWNED,
        }
        for item in session.reverse_forwards
    ]


def print_forwards(rows: list[dict[str, Any]]) -> None:
    """Print a table of forwards.

    Args:
        rows: The forwards.
    """
    layout = "{:<7}  {:<4}  {:<21}  {}"
    print(layout.format("TYPE", "OPEN", "LOCAL", "REMOTE"))
    for row in rows:
        local = address(row["local_host"], row["local_port"])
        remote = address(row["remote_host"], row["remote_port"])
        print(layout.format(row["type"], "yes" if row["open"] else "no", local, remote))


async def list_forwards(file: RegistryFile, args: argparse.Namespace) -> int:
    """Print each forward and reverse forward of a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_session(file, args.handle) as session:
        rows = forward_rows(session)
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print_forwards(rows)
    return 0


async def remove_forward(file: RegistryFile, args: argparse.Namespace) -> int:
    """Close a forward of a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    async with locked_session(file, args.handle) as session:
        await session.remove_forward(args.local_port)
    return 0


async def remove_reverse_forward(file: RegistryFile, args: argparse.Namespace) -> int:
    """Close a reverse forward of a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    async with locked_session(file, args.handle) as session:
        await session.remove_reverse_forward(args.local_port)
    return 0


async def mount(file: RegistryFile, args: argparse.Namespace) -> int:
    """Mount a directory of this machine in a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    source = absolute_path(args.source)
    access = MountAccess.READ_WRITE if args.read_write else MountAccess.READ_ONLY
    spec = MountSpec(source_path=source, target_path=args.target, access=access)
    config = mount_config(args)
    async with locked_session(file, args.handle) as session:
        await session.add_mounts([spec], config)
    return 0


async def list_mounts(file: RegistryFile, args: argparse.Namespace) -> int:
    """Print each mount of a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    with await open_session(file, args.handle) as session:
        rows = [item.spec.to_dict() for item in session.mounts]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    layout = "{:<6}  {:<30}  {}"
    print(layout.format("ACCESS", "SOURCE", "TARGET"))
    for row in rows:
        source, target = printable(row["source_path"]), printable(row["target_path"])
        print(layout.format(row["access"], source, target))
    return 0


async def remove_mount(file: RegistryFile, args: argparse.Namespace) -> int:
    """Unmount a directory from a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    async with locked_session(file, args.handle) as session:
        await session.remove_mount(args.target)
    return 0


async def attach(file: RegistryFile, args: argparse.Namespace) -> int:
    """Attach the terminal to a session.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status of the program that had the terminal, which reports its own errors. A
        Docker shell exits with the status of its last command.
    """
    with await open_session(file, args.handle) as session:
        try:
            await session.attach()
        except TransportError as exc:
            if isinstance(exc.__cause__, subprocess.CalledProcessError):
                return exc.__cause__.returncode
            raise
    return 0


async def terminate(file: RegistryFile, args: argparse.Namespace) -> int:
    """End a session in any state, and release everything it owns.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    if args.unrecorded:
        return await terminate_unrecorded(file, args)
    require_unrecorded(args)
    async with file.session(args.handle) as registry:
        await connect_to(registry, args.handle).terminate_session(
            args.handle, kill_children=not args.keep_children
        )
        await asyncio.to_thread(file.remove_output, args.handle)
    return 0


async def terminate_unrecorded(file: RegistryFile, args: argparse.Namespace) -> int:
    """End a session that the registry file doesn't name, by its whole handle.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status: nonzero if something of the session is left.

    Raises:
        SessionStateError: If the file names the session, or the host doesn't have it.
    """
    async with file.session(args.handle) as registry:
        if args.handle in registry.list_handles(include_incomplete=True):
            msg = (
                f"Session {args.handle!r} has a record; "
                f"end it with: diavlos-cli terminate {args.handle}"
            )
            raise SessionStateError(msg)
        try:
            session = await connect(registry, args.host).terminate_unrecorded_session(
                args.handle,
                session_root_parent=args.session_root_parent,
                kill_children=not args.keep_children,
            )
        except SessionCleanupError as exc:
            retry = shlex.join(["--unrecorded", *search_options(args), args.handle])
            report_error(exc, retry=retry)
            return FAILURE
        # The output can outlive a lost registry, because it is in files of its own.
        await asyncio.to_thread(file.remove_output, args.handle)
    if session.session_root is None:
        print(
            f"The session ended, but its directory diavlos-session-{args.handle} was not found. "
            "If the session was created with --session-root-parent, give that option here too.",
            file=sys.stderr,
        )
    return 0


async def reconcile(file: RegistryFile, args: argparse.Namespace) -> int:
    """Release what is left of the sessions that no longer run.

    `Diavlos.reconcile()` releases only the sessions of its one host, which suits an application
    with one host. The sessions here can be on several, so each is probed and released through its
    own.

    The sessions are probed without a lock, so that other commands can use them. What the probe
    found may have changed once the lock of a session is held, so each one is checked again before
    it is released. A session that another command has, such as one being created, is kept.

    Args:
        file: The registry file.
        args: The parsed arguments.

    Returns:
        The exit status: nonzero if a session couldn't be probed or released.
    """
    releasable = {SessionStatus.ENDED}
    if args.incomplete:
        releasable.add(SessionStatus.INCOMPLETE)
    exit_status = 0
    stale: list[str] = []
    for handle_id, status in (await probe(file.read())).items():
        if isinstance(status, Exception):
            report_error(status, handle_id)
            exit_status = FAILURE
        elif status not in releasable:
            print(f"{printable(handle_id)}: {status}, kept")
        elif args.dry_run:
            print(f"{handle_id}: {status}, would be released")
        else:
            stale.append(handle_id)
    for handle_id in stale:
        try:
            async with file.session(handle_id) as registry:
                if registry.get_record(handle_id) is None:
                    continue  # another process released it
                diavlos = connect_to(registry, handle_id)
                status = await diavlos.session_status(handle_id)
                if status in releasable:
                    await diavlos.terminate_session(handle_id)
                    await asyncio.to_thread(file.remove_output, handle_id)
        except SessionBusyError:
            print(f"{handle_id}: in use by another command, kept")
        except (DiavlosError, OSError) as exc:
            report_error(exc, handle_id)
            exit_status = FAILURE
        else:
            print(f"{handle_id}: {status}, {'released' if status in releasable else 'kept'}")
    return exit_status


def report_error(
    error: Exception, subject: str = "diavlos-cli", *, retry: str | None = None
) -> None:
    """Print an error, with the details that its message leaves out.

    These are the reason that a forward failed, each failed copy, and each resource that a failed
    cleanup left behind.

    Args:
        error: The error.
        subject: The subject of the error.
        retry: The arguments of `terminate` that retry a failed cleanup; the handle by default.
    """
    if isinstance(error, NoUsableToolError):
        print(f"{subject}: No tool can start the session", file=sys.stderr)
        for session_type, reason in error.reasons:
            print(f"  {printable(session_type)}: {printable(reason)}", file=sys.stderr)
        return
    print(f"{subject}: {printable_lines(str(error))}", file=sys.stderr)
    setup = error.__cause__ if isinstance(error, SessionSetupError) else error
    if isinstance(setup, ForwardSetupError) and setup.__cause__ is not None:
        reason = str(setup.__cause__)
        if reason not in str(error):
            print(f"  reason: {printable_lines(reason)}", file=sys.stderr)
    if isinstance(error, BatchSyncError):
        for failed in error.failures:
            source, destination = map(printable, failed.mapping)
            print(
                f"  not copied: {source} to {destination}: {printable_lines(str(failed.error))}",
                file=sys.stderr,
            )
    cleanup = error.cleanup_error if isinstance(error, SessionSetupError) else error
    if isinstance(cleanup, (ForwardCleanupError, MountCleanupError, SessionCleanupError)):
        for failure in cleanup.failures:
            print(
                f"  not released: {failure.resource_type} {failure.locator}: "
                f"{printable_lines(str(failure.error))}",
                file=sys.stderr,
            )
    if isinstance(cleanup, SessionCleanupError):
        arguments = cleanup.handle_id if retry is None else retry
        print(f"  to retry: diavlos-cli terminate {arguments}", file=sys.stderr)


def configure_logging(verbosity: int) -> None:
    """Send log records to stderr: warnings, and more from Diavlos if asked.

    Args:
        verbosity: The number of times `--verbose` was given.
    """
    logging.basicConfig(format="%(levelname)s: %(message)s")
    if verbosity:
        logging.getLogger("diavlos").setLevel(logging.INFO if verbosity == 1 else logging.DEBUG)


def default_registry() -> Path:
    """Return the registry file to use when no option names one.

    Returns:
        The file that `DIAVLOS_REGISTRY` names, or one in the user's state directory.
    """
    if configured := os.environ.get(REGISTRY_VARIABLE):
        return Path(configured)
    state = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(state) / "diavlos" / "sessions.json"


def add_command_line(parser: argparse.ArgumentParser) -> None:
    """Have a command take a line of shell as its last arguments.

    Args:
        parser: The parser of the command.
    """
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,  # the only form that keeps each `--` of the command itself
        help="one line of shell, or a program and its arguments; options go before HANDLE",
    )


def line_limit(value: str) -> int:
    """Read the argument of `--max-lines`.

    Args:
        value: The argument.

    Returns:
        The number of lines, or -1 for no limit.

    Raises:
        ArgumentTypeError: If the argument is something else.
    """
    try:
        limit = int(value)
    except ValueError:
        limit = -2
    if limit < -1:
        msg = f"{value!r} is not a number of lines, or -1 for all"
        raise argparse.ArgumentTypeError(msg)
    return limit


def add_line_limit(add_argument: Callable[..., argparse.Action]) -> None:
    """Add the option that limits how much output a command prints.

    Args:
        add_argument: The method of a parser, or of a group, that adds an option.
    """
    add_argument(
        "--max-lines",
        type=line_limit,
        default=-1,
        metavar="N",
        help="most lines to print of stdout, and of stderr, without the middle of a longer one; "
        "the default, -1, prints all",
    )


def add_shell_commands(
    add_parser: Callable[..., argparse.ArgumentParser], handle: argparse.ArgumentParser
) -> None:
    """Add the commands that use the shell and the terminal of a session.

    Args:
        add_parser: The function that adds a command.
        handle: The parser of the handle, which each command takes first.
    """
    command = add_parser("exec", parents=[handle], help="run a command, and exit with its status")
    command.set_defaults(run=execute)
    command.add_argument("--timeout", type=float, metavar="SECONDS", help="longest time to take")
    add_line_limit(command.add_argument)
    add_scope_options(command)
    add_command_line(command)
    command = add_parser(
        "interrupt",
        parents=[handle],
        help="stop the command that keeps a tmux or dtach session busy; jobs go on",
    )
    command.set_defaults(run=interrupt)
    command.add_argument(
        "--timeout",
        type=float,
        default=Session.DEFAULT_INTERRUPT_TIMEOUT,
        metavar="SECONDS",
        help="longest time to take; the default is %(default)s",
    )
    command = add_parser(
        "capture", parents=[handle], help="print the recent output of the terminal"
    )
    command.set_defaults(run=capture)
    command.add_argument(
        "--lines",
        type=int,
        default=Session.DEFAULT_CAPTURE_LINES,
        metavar="N",
        help="lines; the default is %(default)s",
    )


def add_json_option(parser: argparse.ArgumentParser) -> None:
    """Add the option that prints JSON in place of a table.

    Args:
        parser: The parser of the command.
    """
    parser.add_argument("--json", action="store_true", help="print JSON")


def add_host_option(parser: argparse.ArgumentParser) -> None:
    """Add the option that names the host of a session.

    Args:
        parser: The parser of the command.
    """
    parser.add_argument(
        "--host", help="SSH host, such as user@address; the default is this machine"
    )


def add_unrecorded_options(parser: argparse.ArgumentParser, purpose: str) -> None:
    """Add the options that reach the sessions without a record.

    Args:
        parser: The parser of the command.
        purpose: The help text for `--unrecorded`.
    """
    parser.add_argument("--unrecorded", action="store_true", help=purpose)
    parser.add_argument(
        "--host", help="with --unrecorded: SSH host to search; the default is this machine"
    )
    parser.add_argument(
        "--session-root-parent",
        metavar="DIR",
        help="with --unrecorded: directory to search for the files of sessions, besides /tmp",
    )


def add_overview_commands(add_parser: Callable[..., argparse.ArgumentParser]) -> None:
    """Add the commands that show all sessions.

    Args:
        add_parser: The function that adds a command.
    """
    command = add_parser("list", help="list the sessions with their status")
    command.set_defaults(run=list_sessions)
    add_json_option(command)
    add_unrecorded_options(command, "list instead the sessions on a host that no record names")
    summary = "show one session, or all, with the jobs and forwards"
    command = add_parser("status", help=summary, description=f"{summary.capitalize()}.")
    command.set_defaults(run=show_status)
    command.add_argument("handle", nargs="?", help=f"{HANDLE_HELP}; the default is all sessions")
    add_json_option(command)


def add_job_commands(
    add_parser: Callable[..., argparse.ArgumentParser], handle: argparse.ArgumentParser
) -> None:
    """Add the commands that start and manage the jobs of a session.

    Args:
        add_parser: The function that adds a command.
        handle: The parser of the handle, which each command takes first.
    """
    command = add_parser(
        "start", parents=[handle], help="start a command in the background, and print its job ID"
    )
    command.set_defaults(run=start)
    add_scope_options(command)
    add_command_line(command)
    command = add_parser("jobs", parents=[handle], help="list the jobs of a session")
    command.set_defaults(run=list_jobs)
    add_json_option(command)
    job = argparse.ArgumentParser(add_help=False, parents=[handle])
    job.add_argument("job", help="ID of the job, or its first 4 or more characters")
    command = add_parser("logs", parents=[job], help="print what a job wrote")
    command.set_defaults(run=logs)
    group = command.add_mutually_exclusive_group()
    group.add_argument(
        "-f", "--follow", action="store_true", help="print all, and go on until the job ends"
    )
    add_line_limit(group.add_argument)
    command = add_parser(
        "wait", parents=[job], help="wait for a job, print its output, and exit with its status"
    )
    command.set_defaults(run=wait)
    command.add_argument("--timeout", type=float, metavar="SECONDS", help="longest time to take")
    add_line_limit(command.add_argument)
    command = add_parser("cancel", parents=[job], help="end a job")
    command.set_defaults(run=cancel)
    command = add_parser("remove-job", parents=[job], help="delete a job that has ended")
    command.set_defaults(run=remove_job)


def add_copy_commands(
    add_parser: Callable[..., argparse.ArgumentParser], handle: argparse.ArgumentParser
) -> None:
    """Add the commands that copy files to and from a session.

    Args:
        add_parser: The function that adds a command.
        handle: The parser of the handle, which each command takes first.
    """
    summary = "copy a file or directory to a session"
    command = add_parser(
        "push", parents=[handle], help=summary, description=f"{summary.capitalize()}."
    )
    command.set_defaults(run=push)
    command.add_argument("local", help="path on this machine")
    command.add_argument("remote", help="path in the session; use an absolute path")
    command = add_parser(
        "push-manifest",
        parents=[handle],
        help="copy the files that a JSON manifest lists to a session",
        description="Copy the files that a JSON manifest lists to a session. The manifest is a "
        "list of objects, each with a src and a dest string.",
    )
    command.set_defaults(run=push_manifest)
    command.add_argument("manifest", help="path of the manifest on this machine")
    command.add_argument(
        "--base-path",
        metavar="DIR",
        help="directory of each relative src; the default is that of the manifest",
    )
    command.add_argument(
        "--max-concurrency",
        type=int,
        metavar="N",
        help="most copies to run at once; 1 copies in the order of the manifest",
    )
    summary = "copy a file or directory from a session"
    command = add_parser(
        "pull",
        parents=[handle],
        help=summary,
        description=f"{summary.capitalize()}. From a tmux, screen, or dtach session it follows "
        "symlinks, so untrusted code there can make it copy any file that you can read on the "
        "session host.",
    )
    command.set_defaults(run=pull)
    command.add_argument("remote", help="path in the session; use an absolute path")
    command.add_argument("local", help="path on this machine")


def forward_argument(value: str) -> ForwardSpec:
    """Parse a forward that is declared at creation.

    Args:
        value: The port of the container, after the local port and a colon if one is named.

    Returns:
        The forward.

    Raises:
        argparse.ArgumentTypeError: If the value doesn't name usable ports.
    """
    local, colon, remote = value.rpartition(":")
    try:
        return ForwardSpec(session_port=int(remote), caller_port=int(local) if colon else None)
    except (DiavlosError, ValueError) as exc:
        msg = f"{value!r} is not [LOCAL_PORT:]PORT with ports from 1 to {MAX_PORT}"
        raise argparse.ArgumentTypeError(msg) from exc


def environment_variable(value: str) -> tuple[str, str]:
    """Parse one environment variable.

    Args:
        value: The name of the variable, an equals sign, and its value.

    Returns:
        The name and the value.

    Raises:
        argparse.ArgumentTypeError: If the name or the equals sign is missing.
    """
    name, equals, content = value.partition("=")
    if not name or not equals:
        msg = f"{value!r} is not NAME=VALUE"
        raise argparse.ArgumentTypeError(msg)
    return name, content


def add_environment_option(parser: argparse.ArgumentParser, purpose: str) -> None:
    """Add the option that sets environment variables, which `environment()` returns.

    Args:
        parser: The parser of the command.
        purpose: The use of the variables, for the help text.
    """
    parser.add_argument(
        "--env",
        type=environment_variable,
        action="append",
        metavar="NAME=VALUE",
        help=f"environment variable for {purpose}; other users can see it; can be repeated",
    )


def add_scope_options(parser: argparse.ArgumentParser) -> None:
    """Add the options that give a command a directory and environment of its own.

    Args:
        parser: The parser of the command.
    """
    parser.add_argument("--cwd", metavar="DIR", help="absolute path to run the command in")
    add_environment_option(parser, "the command")


def add_container_options(parser: argparse.ArgumentParser) -> None:
    """Add the options that configure a container.

    Args:
        parser: The parser of `create docker`.
    """

    def gpus(value: str) -> int | str:
        return value if value == "all" else int(value)

    add_environment_option(parser, "the container")
    parser.add_argument("--workdir", metavar="DIR", help="directory that commands start in")
    parser.add_argument("--user", help="user, or UID:GID, that the container runs as")
    parser.add_argument(
        "--command",
        metavar="LINE",
        help="main process, instead of that of the image; the session needs it to keep running",
    )
    parser.add_argument("--network", help="Docker network to join, or none")
    parser.add_argument("--memory", metavar="SIZE", help="memory limit, such as 512m or 2g")
    parser.add_argument("--cpus", type=float, metavar="N", help="CPU limit, such as 1.5")
    parser.add_argument("--gpus", type=gpus, metavar="N|all", help="number of GPUs, or all")
    parser.add_argument(
        "--device", action="append", default=[], help="device of the host; can be repeated"
    )
    parser.add_argument(
        "--late-mount-root",
        metavar="DIR",
        help="directory of the container under which the command mount can mount; needs "
        "--source-host",
    )
    add_mount_options(parser)


def add_mount_options(parser: argparse.ArgumentParser) -> None:
    """Add the options that tell a session host how to reach this machine for a mount.

    Args:
        parser: The parser of the command.
    """
    parser.add_argument(
        "--source-host",
        metavar="HOST",
        help="this machine, as the session host reaches it over SSH, such as user@address",
    )
    parser.add_argument(
        "--source-port", type=int, metavar="PORT", help="its SSH port; the default is 22"
    )
    parser.add_argument(
        "--identity-file", metavar="PATH", help="private key on the session host, not here"
    )
    parser.add_argument(
        "--known-hosts-file", metavar="PATH", help="known-hosts file on the session host"
    )
    parser.add_argument(
        "--sshfs-option",
        action="append",
        default=[],
        metavar="NAME[=VALUE]",
        help="SSHFS option; can be repeated",
    )


def add_mount_commands(
    add_parser: Callable[..., argparse.ArgumentParser], handle: argparse.ArgumentParser
) -> None:
    """Add the commands that manage the mounts of a session.

    Args:
        add_parser: The function that adds a command.
        handle: The parser of the handle, which each command takes first.
    """
    summary = "mount a directory of this machine in a session"
    command = add_parser(
        "mount",
        parents=[handle],
        help=summary,
        description=f"{summary.capitalize()}, read-only by default. The session host connects "
        "back over SSH, with a key that code in the session can also use.",
    )
    command.set_defaults(run=mount)
    command.add_argument("source", help="directory on this machine")
    command.add_argument("target", help="absolute path in the session")
    command.add_argument(
        "--read-write", action="store_true", help="let the session change the directory"
    )
    add_mount_options(command)
    command = add_parser("mounts", parents=[handle], help="list the mounts of a session")
    command.set_defaults(run=list_mounts)
    add_json_option(command)
    command = add_parser("remove-mount", parents=[handle], help="unmount a directory")
    command.set_defaults(run=remove_mount)
    command.add_argument("target", help="its path in the session")


def port_number(value: str) -> int:
    """Read the argument of a port, so that an error names the option as the user typed it.

    Args:
        value: The argument.

    Returns:
        The port.

    Raises:
        ArgumentTypeError: If the argument isn't a port.
    """
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= MAX_PORT:
        msg = f"{value!r} is not a port from 1 to {MAX_PORT}"
        raise argparse.ArgumentTypeError(msg)
    return port


def target_address(value: str) -> str:
    """Read the argument of an address, so that an error names the option as the user typed it.

    Args:
        value: The argument.

    Returns:
        The address.

    Raises:
        ArgumentTypeError: If the argument isn't an address.
    """
    try:
        return ForwardSpec(session_port=1, target_host=value).target_host
    except DiavlosError as exc:
        msg = f"{value!r} is not the address of a host"
        raise argparse.ArgumentTypeError(msg) from exc


def add_tunnel_command(
    add_parser: Callable[..., argparse.ArgumentParser],
    name: str,
    handle: argparse.ArgumentParser,
    *,
    summary: str,
    exposure: str,
    port: str,
    listen_option: str,
    address_option: str,
    source: str,
) -> argparse.ArgumentParser:
    """Add a command that makes a port reachable on another machine.

    Args:
        add_parser: The function that adds a command.
        name: The name of the command.
        handle: The parser of the handle, which the command takes first.
        summary: A description of what the command does.
        exposure: A description of who can connect to the port.
        port: The name of the argument for the port to reach.
        listen_option: The option for the port to listen on.
        address_option: The option for the address of the port to reach.
        source: The machine that connects to that address.

    Returns:
        The parser of the command.
    """
    command = add_parser(
        name,
        parents=[handle],
        help=summary,
        description=f"{summary.capitalize()}. {exposure}",
    )
    command.add_argument(port, type=port_number, help="port to reach")
    command.add_argument(
        listen_option,
        type=port_number,
        metavar="PORT",
        help="port to listen on; the default is a free one",
    )
    command.add_argument(
        address_option,
        type=target_address,
        default="127.0.0.1",
        metavar="ADDRESS",
        help=f"address that {source} reaches the port at; the default is %(default)s",
    )
    return command


def add_forward_commands(
    add_parser: Callable[..., argparse.ArgumentParser], handle: argparse.ArgumentParser
) -> None:
    """Add the commands that manage the forwards of a session.

    Args:
        add_parser: The function that adds a command.
        handle: The parser of the handle, which each command takes first.
    """
    command = add_tunnel_command(
        add_parser,
        "forward",
        handle,
        summary="make a port of a session reachable on this machine, and print the local port",
        exposure="Every local user of this machine can connect to it, and Diavlos adds no "
        "authentication.",
        port="remote_port",
        listen_option="--local-port",
        address_option="--target-host",
        source="the session host",
    )
    command.set_defaults(run=forward)
    command = add_tunnel_command(
        add_parser,
        "reverse-forward",
        handle,
        summary="make a port of this machine reachable from a session, and print its address there",
        exposure="Every local user of the session host can connect to it, and so can every "
        "container there if the session is a container. Diavlos adds no authentication.",
        port="local_port",
        listen_option="--remote-port",
        address_option="--local-host",
        source="this machine",
    )
    command.set_defaults(run=reverse_forward)

    command = add_parser(
        "forwards", parents=[handle], help="list the forwards and reverse forwards of a session"
    )
    command.set_defaults(run=list_forwards)
    add_json_option(command)

    port = argparse.ArgumentParser(add_help=False, parents=[handle])
    port.add_argument("local_port", type=int, help="its port on this machine")
    command = add_parser("remove-forward", parents=[port], help="close a forward")
    command.set_defaults(run=remove_forward)
    command = add_parser("remove-reverse-forward", parents=[port], help="close a reverse forward")
    command.set_defaults(run=remove_reverse_forward)


def add_auto_commands(
    add_type: Callable[..., argparse.ArgumentParser],
    add_parser: Callable[..., argparse.ArgumentParser],
    parents: list[argparse.ArgumentParser],
) -> None:
    """Add `create auto`, and the command that shows what it can pick.

    Args:
        add_type: The function that adds a type of `create`.
        add_parser: The function that adds a command.
        parents: The parsers of the options that `create auto` shares with other types.
    """
    auto = add_type(
        "auto",
        parents=parents,
        help="a session of the first type that works on the host",
        description="A session of the first type that works on the host: tmux, screen, or dtach. "
        "With --need isolation, a Docker container. The picked type is printed on stderr.",
    )
    auto.set_defaults(run=create_auto)
    auto.add_argument(
        "workspace",
        help="directory the session starts in; with --need isolation, a path in the container",
    )
    features = [feature.value for feature in Feature]
    auto.add_argument(
        "--need",
        action="append",
        choices=features,
        default=[],
        metavar="FEATURE",
        help=f"feature that the session must have: {', '.join(features)}; can be repeated",
    )
    auto.add_argument("--image", help="image of the container; needs --need isolation")

    command = add_parser("tools", help="show which session types work on a host")
    command.set_defaults(run=show_tools)
    add_host_option(command)
    add_json_option(command)


def add_create_commands(add_parser: Callable[..., argparse.ArgumentParser]) -> None:
    """Add `create` with a command for each type of session, and `tools`.

    Args:
        add_parser: The function that adds a command.
    """
    command = add_parser("create", help="create a session and print its handle")
    command.set_defaults(run=create)
    types = command.add_subparsers(title="types", required=True, dest="type", metavar="TYPE")
    host = argparse.ArgumentParser(add_help=False)
    add_host_option(host)
    host.add_argument("--label", metavar="TEXT", help="note that list shows, such as your name")
    root = argparse.ArgumentParser(add_help=False)
    root.add_argument(
        "--session-root-parent",
        metavar="DIR",
        help="absolute path of the directory on the session host for the session's files; "
        "the default is /tmp",
    )
    tmux = types.add_parser("tmux", parents=[host, root], help="a tmux session")
    tmux.add_argument("name", help="name of the tmux session")
    tmux.add_argument("workspace", help="directory the session starts in")
    screen = types.add_parser("screen", parents=[host], help="a GNU screen session")
    screen.add_argument("name", help="name of the screen session")
    screen.add_argument("workspace", help="directory the session starts in")
    dtach = types.add_parser("dtach", parents=[host, root], help="a dtach session")
    dtach.add_argument("workspace", help="directory recorded for the session; not entered")
    dtach.add_argument("--keep-log", action="store_true", help="keep a log of the output")
    docker = types.add_parser("docker", parents=[host, root], help="a Docker container")
    docker.add_argument("image", help="image to run")
    docker.add_argument("--name", help="name of the container")
    docker.add_argument(
        "--forward",
        action="append",
        type=forward_argument,
        default=[],
        metavar="[LOCAL_PORT:]PORT",
        help="make a port of the container reachable on this machine, for every local user, and "
        "on the Docker host for its local users; the default local port is a free one, which the "
        "command forwards lists; can be repeated",
    )
    add_container_options(docker)
    add_auto_commands(types.add_parser, add_parser, [host, root])


def add_end_commands(
    add_parser: Callable[..., argparse.ArgumentParser], handle: argparse.ArgumentParser
) -> None:
    """Add the commands that release sessions.

    Args:
        add_parser: The function that adds a command.
        handle: The parser of the handle, which `terminate` takes first.
    """
    command = add_parser("terminate", parents=[handle], help="end a session in any state")
    command.add_argument(
        "--keep-children",
        action="store_true",
        help="leave the processes running that outlive the terminal, also if they cannot be killed",
    )
    add_unrecorded_options(command, "end a session that no record names; needs the whole handle")
    command.set_defaults(run=terminate)

    command = add_parser("reconcile", help="release sessions that no longer run")
    command.set_defaults(run=reconcile)
    command.add_argument("--dry-run", action="store_true", help="only print what would be released")
    command.add_argument(
        "--incomplete",
        action="store_true",
        help="also release sessions whose creation or release was interrupted",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the parser, in which each command names the function that runs it.

    Returns:
        The argument parser.
    """
    parser = argparse.ArgumentParser(
        prog="diavlos-cli",
        description="Manage Diavlos sessions kept in a JSON file.",
        epilog=f"Guide for agents:\n  {AGENT_GUIDE}",
        # The default one could break the address at its hyphen.
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=default_registry(),
        metavar="FILE",
        help=f"registry file; the default is ${REGISTRY_VARIABLE} or %(default)s",
    )
    parser.add_argument(
        "-v", "--verbose", action="count", default=0, help="log changes; -vv logs every step"
    )
    commands = parser.add_subparsers(title="commands", required=True, metavar="COMMAND")

    add_create_commands(commands.add_parser)
    add_overview_commands(commands.add_parser)

    handle = argparse.ArgumentParser(add_help=False)
    handle.add_argument("handle", help=HANDLE_HELP)
    command = commands.add_parser("inspect", parents=[handle], help="print one record as JSON")
    command.set_defaults(run=inspect)
    command = commands.add_parser("attach", parents=[handle], help="attach the terminal")
    command.set_defaults(run=attach)
    add_shell_commands(commands.add_parser, handle)
    add_job_commands(commands.add_parser, handle)
    add_copy_commands(commands.add_parser, handle)
    add_forward_commands(commands.add_parser, handle)
    add_mount_commands(commands.add_parser, handle)
    add_end_commands(commands.add_parser, handle)
    return parser


def discard_closed_output() -> bool:
    """Discard the rest of the standard output if its reader is gone, as after `| head`.

    Otherwise, Python would try to write the rest at its exit, and report the failure.

    Returns:
        `True` if the reader is gone; `False` if it isn't, so that something else closed a pipe.
    """
    try:
        output = sys.stdout.fileno()
    except (OSError, ValueError):
        return False  # An output without a file, such as one that a test captures.
    poll = select.poll()
    poll.register(output, select.POLLOUT)  # Asked for nothing, macOS doesn't report a closed end.
    if not any(events & ~select.POLLOUT for _, events in poll.poll(0)):
        return False
    discard_output()
    return True


def discard_output() -> None:
    """Send the rest of the standard output nowhere."""
    discard = os.open(os.devnull, os.O_WRONLY)
    os.dup2(discard, sys.stdout.fileno())
    os.close(discard)


def prepare_output() -> None:
    """Make the standard streams accept everything that a command prints.

    Otherwise, a command could take effect and then fail, only because its output can't be printed.
    """
    # Python has no stream for a file descriptor that the caller closed.
    if sys.stdout is None:
        sys.stdout = Path(os.devnull).open("w", encoding="utf-8")  # noqa: SIM115 - open to the end
    if sys.stderr is None:
        sys.stderr = Path(os.devnull).open("w", encoding="utf-8")  # noqa: SIM115 - open to the end
    # The encoding of the locale can lack a character. Python already escapes those on stderr.
    output: object = sys.stdout
    if isinstance(output, io.TextIOWrapper) and output.errors == "strict":
        output.reconfigure(errors="backslashreplace")


def finish_output(status: int) -> int:
    """Print what is left of the output of a command that failed.

    Left to the exit, a closed pipe or a full disk would change the exit status.

    Args:
        status: The exit status of the command.

    Returns:
        The exit status; that of a closed pipe if the reader is gone.
    """
    try:
        sys.stdout.flush()
    except OSError as exc:
        if isinstance(exc, BrokenPipeError) and discard_closed_output():
            return BROKEN_PIPE
        discard_output()
    return status


def check_exec_input() -> None:
    """Refuse available redirected input without reading or waiting for it.

    An empty, open pipe may be inherited from the caller. Warn rather than wait for the writer
    to close it, since that can deadlock a caller that waits for this command to end.

    Raises:
        ValueError: If redirected standard input already contains bytes.
    """
    try:
        if sys.stdin is None or sys.stdin.closed or sys.stdin.isatty():
            return
        descriptor = sys.stdin.fileno()
        info = os.fstat(descriptor)
    except (OSError, ValueError):
        return  # No input file (including a closed or test-captured input).

    if stat.S_ISREG(info.st_mode):
        available = info.st_size - os.lseek(descriptor, 0, os.SEEK_CUR)
    elif stat.S_ISFIFO(info.st_mode) or stat.S_ISSOCK(info.st_mode):
        poll = select.poll()
        poll.register(descriptor, select.POLLIN)
        events = poll.poll(0)
        count = array.array("i", [0])
        try:
            fcntl.ioctl(descriptor, termios.FIONREAD, count)
        except OSError:
            available = None
        else:
            available = count[0]
        if available is None or (
            not available and not any(mask & select.POLLHUP for _, mask in events)
        ):
            print(
                "diavlos-cli: warning: exec ignores standard input; use push to send a file "
                "or pipe input inside the command",
                file=sys.stderr,
            )
    else:
        return

    if available is not None and available > 0:
        message = (
            "exec does not forward standard input; command was not started. "
            "Use push to send a file or pipe input inside the command"
        )
        raise ValueError(message)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command.

    Args:
        argv: The arguments, or `None` to use those of the process.

    Returns:
        The exit status.
    """
    prepare_output()
    args = build_parser().parse_args(argv)
    configure_logging(args.verbose)
    try:
        if args.run is execute:
            check_exec_input()
        file = RegistryFile(args.registry)
        # A name or a prefix can only be that of a session with a record.
        if getattr(args, "handle", None) is not None and not getattr(args, "unrecorded", False):
            args.handle = resolve_handle(file.read(), args.handle)
        status = asyncio.run(args.run(file, args))
        sys.stdout.flush()  # Not left to the exit, which would report a closed pipe itself.
    except (DiavlosError, OSError, ValueError) as exc:
        if isinstance(exc, BrokenPipeError) and discard_closed_output():
            return BROKEN_PIPE
        report_error(exc)
        # After the error, which starts a line of its own also if both go to one file.
        return finish_output(FAILURE)
    except KeyboardInterrupt:
        return finish_output(INTERRUPTED)
    return status


if __name__ == "__main__":
    sys.exit(main())
