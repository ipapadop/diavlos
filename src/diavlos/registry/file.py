# SPDX-License-Identifier: Apache-2.0
"""Optional registry that saves each change to a JSON file."""

import contextlib
import fcntl
import json
import os
import tempfile
import time
from collections.abc import AsyncGenerator, Generator
from pathlib import Path
from typing import Any, ClassVar, Self, cast

from diavlos.exceptions import RegistryConflictError, RegistryDataError, RegistryLockError
from diavlos.registry.registry import SessionRegistry, UnreadableRecord
from diavlos.registry.schema import SessionRecordState, validate_entry, validate_session_data
from diavlos.registry.session_locks import SessionLocks, share_file


class FileSessionRegistry(SessionRegistry):
    """A session registry that saves each change to a JSON file, which processes can share.

    The file is loaded once. A change takes a lock, loads the file again, and replaces only the
    record of its own session, so it keeps what other processes changed. If another process
    changed the same session since this registry loaded or saved it, the change is refused. The
    `user_data` of a session and the rest of its record are compared separately. A session that
    another process removed can still be released. This registry doesn't show the changes of
    other processes: build another one to see them.

    `hold()` and `hold_new()` keep other holders from a session for longer than one change.

    A record that this version can't read, such as one of a later version, doesn't affect the other
    sessions. It stays in the file as it is, and `unreadable` holds it with the reason.

    A change blocks the event loop until the file is on disk. It also waits for the lock, which
    other registries hold only while they save.

    The lock is advisory, and needs a local filesystem. A record names no machine for a local
    session, so a file must stay on one machine.

    Attributes:
        path: The JSON file, with symbolic links resolved so that a save keeps them.
        lock_timeout: The number of seconds that a change waits for the lock.
    """

    _LOCK_POLL_SECONDS: ClassVar[float] = 0.01

    def __init__(self, path: str | os.PathLike[str], *, lock_timeout: float = 2) -> None:
        """Load the registry from its file.

        Args:
            path: The JSON file. The first change creates it, and its directory, if they don't
                exist.
            lock_timeout: The number of seconds that a change waits for the lock.

        Raises:
            RegistryDataError: If the file isn't JSON, or doesn't have the shape of a registry.
        """
        self.path = _resolve(path)
        self.lock_timeout = lock_timeout
        self._new_session_locks: SessionLocks | None = None
        data = self._load()
        unreadable: dict[str, UnreadableRecord] = {}
        for handle_id, record in list(data["sessions"].items()):
            try:
                validate_entry(handle_id, record)
            except RegistryDataError as exc:
                unreadable[handle_id] = UnreadableRecord(str(exc), record)
                del data["sessions"][handle_id]
        super().__init__(data)
        self.unreadable = unreadable
        self._known: dict[str, tuple[str, str]] = {
            handle_id: _parts(record) for handle_id, record in data["sessions"].items()
        }

    @classmethod
    @contextlib.asynccontextmanager
    async def hold(
        cls,
        path: str | os.PathLike[str],
        handle_id: str,
        *,
        shared: bool = False,
        wait: float = 0,
        lock_timeout: float = 2,
    ) -> AsyncGenerator[Self]:
        """Load the registry while no other holder can have one session.

        It keeps out the other callers of this method, in this process too, and `diavlos-cli`. It
        doesn't stop a program that changes the session without holding it.

        Args:
            path: The JSON file. Its directory is created if it doesn't exist.
            handle_id: The handle of the session. It doesn't need a record.
            shared: `True` to share the session with holders that pass `True` too. Don't change the
                session then.
            wait: The number of seconds to try again if another holder has the session.
            lock_timeout: The number of seconds to wait for a program that locks the whole file, as
                `diavlos-cli` 0.1.0 does, and that each change waits for its lock.

        Yields:
            The registry, loaded after the session was locked. The lock ends with the context.

        Raises:
            RegistryDataError: If the file doesn't hold a registry.
            RegistryLockError: If another program holds the whole file for too long.
            SessionBusyError: If another holder has the session.
        """
        async with cls._holding(path, lock_timeout, shared=shared) as locks:
            await locks.wait_for(handle_id, wait)
            yield cls(path, lock_timeout=lock_timeout)

    @classmethod
    @contextlib.asynccontextmanager
    async def hold_new(
        cls, path: str | os.PathLike[str], *, lock_timeout: float = 2
    ) -> AsyncGenerator[Self]:
        """Load a registry that holds each session that it creates.

        Only the creation itself knows the handle. Without the lock, another process that releases
        incomplete sessions could take the new one for what a crash left.

        Args:
            path: The JSON file. Its directory is created if it doesn't exist.
            lock_timeout: The number of seconds to wait for a lock, as for `hold()`.

        Yields:
            The registry. It locks each new session before it saves the first record, until the
            context ends.

        Raises:
            RegistryDataError: If the file doesn't hold a registry.
            RegistryLockError: If another program holds the whole file for too long.
        """
        async with cls._holding(path, lock_timeout) as locks:
            registry = cls(path, lock_timeout=lock_timeout)
            registry._new_session_locks = locks
            try:
                yield registry
            finally:
                # A lock that is taken later would have no end.
                registry._new_session_locks = None

    @classmethod
    @contextlib.asynccontextmanager
    async def _holding(
        cls, path: str | os.PathLike[str], lock_timeout: float, *, shared: bool = False
    ) -> AsyncGenerator[SessionLocks]:
        """Share the whole file, and give the locks of its sessions, none of them taken yet."""
        resolved = _resolve(path)
        resolved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        async with share_file(resolved, lock_timeout):
            with SessionLocks(resolved, shared=shared) as locks:
                yield locks

    def _commit(self, handle_id: str, record: dict[str, Any] | None) -> None:
        """Save one record, or its removal, and change it in memory.

        Args:
            handle_id: The unique handle identifier for the session.
            record: The new record, or `None` to remove the session.

        Raises:
            RegistryConflictError: If another process changed the session.
            RegistryDataError: If the file no longer holds a registry, or couldn't be loaded
                again with the record.
            RegistryLockError: If another process holds the lock for too long.
            SessionBusyError: If this registry holds its new sessions, and another holder has this
                one.
        """
        if self._new_session_locks is not None and handle_id not in self._known:
            self._new_session_locks.lock(handle_id)
        # Encoded and decoded, so that it equals what a later load returns, such as a list for a
        # tuple. Checked in that form, because a later load would find a bad record unreadable.
        saved = None if record is None else json.loads(json.dumps(record))
        if saved is not None:
            validate_session_data(handle_id, saved["type"], saved["data"])
        with self._locked():
            data = self._load()
            sessions = data["sessions"]
            stored = sessions.get(handle_id)
            if saved is None:
                # A record that is already gone has nothing to lose.
                if stored is not None:
                    self._check_unchanged(handle_id, stored, managed=True, user_data=False)
                sessions.pop(handle_id, None)
            else:
                sessions[handle_id] = self._merge(handle_id, saved, stored)
            self._replace(data)
            if saved is None:
                self._known.pop(handle_id, None)
            else:
                self._known[handle_id] = _parts(saved)
            # The file holds the change now, so the memory must too, even if the sync fails.
            super()._commit(handle_id, record)
            self._sync_directory()

    def _merge(
        self, handle_id: str, saved: dict[str, Any], stored: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Return the record to write, or refuse a change that would lose one of another process.

        `user_data` belongs to the caller and the rest to Diavlos, so a change to one keeps a
        change of another process to the other. The memory doesn't take that change over: an
        operation in progress must not see its record change.

        Args:
            handle_id: The unique handle identifier for the session.
            saved: The new record.
            stored: The record in the file, or `None` if it has none.

        Returns:
            The new record, with the part that it doesn't change as the file has it.

        Raises:
            RegistryConflictError: If another process changed the same part of the record, or
                removed the session.
        """
        known = self._known.get(handle_id)
        if stored is None and saved["state"] == SessionRecordState.CLEANUP_PENDING:
            # Another process ended the session, but it knew only what was recorded then. What
            # this one made since has no other record, so it is recorded again to be released.
            return saved
        managed, user_data = _parts(saved)
        changes_user_data = known is None or user_data != known[1]
        changes_managed = known is None or managed != known[0]
        # A save that changes nothing is checked too: callers save before they act on a host.
        self._check_unchanged(
            handle_id,
            stored,
            managed=changes_managed or not changes_user_data,
            user_data=changes_user_data,
        )
        if stored is None or (changes_managed and changes_user_data):
            return saved
        kept, changed = (saved, stored) if not changes_user_data else (stored, saved)
        return {**kept, "user_data": changed["user_data"]}

    def _check_unchanged(
        self, handle_id: str, stored: object, *, managed: bool, user_data: bool
    ) -> None:
        """Refuse a change to a part of a record that another process changed, added, or removed.

        Args:
            handle_id: The unique handle identifier for the session.
            stored: The record in the file, or `None` if it has none.
            managed: `True` to check the part that Diavlos manages.
            user_data: `True` to check the data of the caller.

        Raises:
            RegistryConflictError: If a checked part differs from what this registry last saw.
        """
        known = self._known.get(handle_id)
        found = None if stored is None else _parts(stored)
        if found is None or known is None:
            conflict = found != known
        else:
            conflict = (managed and found[0] != known[0]) or (user_data and found[1] != known[1])
        if conflict:
            msg = f"Another process changed session {handle_id!r} in {self.path}"
            raise RegistryConflictError(msg)

    def _load(self) -> dict[str, Any]:
        """Read the file, which needs no lock because a save replaces it at once.

        Only the outer shape is checked, so that a change keeps the records of other sessions
        whatever they hold.

        Returns:
            The registry contents; empty if the file doesn't exist.

        Raises:
            RegistryDataError: If the file isn't JSON, or doesn't have the shape of a registry.
        """
        try:
            data: object = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"sessions": {}}
        except ValueError as exc:
            msg = f"{self.path} is not a JSON file: {exc}"
            raise RegistryDataError(msg) from exc
        if isinstance(data, dict):
            contents = cast("dict[str, Any]", data)
            if isinstance(contents.get("sessions"), dict):
                return contents
        msg = f"{self.path} does not hold a session registry"
        raise RegistryDataError(msg)

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        """Hold the lock of the file.

        The lock is on a file of its own, because a save replaces the registry file. It ends with
        the process, so a crash doesn't leave it behind.

        Raises:
            RegistryLockError: If another process holds the lock for too long.
        """
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self.path.with_name(f"{self.path.name}.save.lock")
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + self.lock_timeout
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        msg = f"Another process still holds {lock_path} after {self.lock_timeout}s"
                        raise RegistryLockError(msg) from None
                time.sleep(self._LOCK_POLL_SECONDS)
            yield
        finally:
            os.close(descriptor)

    def _replace(self, data: dict[str, Any]) -> None:
        """Replace the file at once, so that a crash leaves the old contents or the new.

        The file is readable by its owner alone, because it names hosts, paths, and `user_data`.

        Args:
            data: The registry contents.
        """
        descriptor, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(data, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            Path(temporary).replace(self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def _sync_directory(self) -> None:
        """Sync the directory, without which a power failure could bring the old file back."""
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _resolve(path: str | os.PathLike[str]) -> Path:
    """Return the path of a registry file that every name of it shares."""
    return Path(path).expanduser().resolve()


def _parts(record: object) -> tuple[str, str]:
    """Return what Diavlos manages in a record, and the data of the caller.

    Both are text, because a caller can change the records of a registry in place.

    Args:
        record: The record, as JSON returns it. Another process can have written any shape.

    Returns:
        The two parts.
    """
    if not isinstance(record, dict):
        return json.dumps(record), ""
    managed = dict(cast("dict[str, Any]", record))
    user_data = json.dumps(managed.pop("user_data", None))
    return json.dumps(managed), user_data
