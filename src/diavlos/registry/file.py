# SPDX-License-Identifier: Apache-2.0
"""Optional registry that saves each change to a JSON file."""

import contextlib
import fcntl
import json
import os
import tempfile
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any, ClassVar, cast

from diavlos.exceptions import RegistryConflictError, RegistryDataError, RegistryLockError
from diavlos.registry.registry import SessionRegistry


class FileSessionRegistry(SessionRegistry):
    """A session registry that saves each change to a JSON file, which processes can share.

    The file is loaded once. A change takes a lock, loads the file again, and replaces only the
    record of its own session, so it keeps what other processes changed. If another process
    changed the same session since this registry loaded or saved it, the change is refused. This
    registry doesn't show the changes of other processes: build another one to see them.

    A change blocks the event loop until the file is on disk. It also waits for the lock, which
    other registries hold only while they save.

    The lock is advisory, and needs a local filesystem. A record names no machine for a local
    session, so a file must stay on one machine.

    Attributes:
        path: The JSON file, with symbolic links resolved so that a save keeps them.
        lock_timeout: The number of seconds that a change waits for the lock.
    """

    _LOCK_POLL_SECONDS: ClassVar[float] = 0.01

    def __init__(self, path: str | os.PathLike[str], *, lock_timeout: float = 10) -> None:
        """Load the registry from its file.

        Args:
            path: The JSON file. The first change creates it, and its directory, if they don't
                exist.
            lock_timeout: The number of seconds that a change waits for the lock.

        Raises:
            RegistryDataError: If the file doesn't hold a valid registry.
        """
        self.path = Path(path).expanduser().resolve()
        self.lock_timeout = lock_timeout
        data = self._load()
        super().__init__(data)
        # As text, because a caller can change the records in `data`.
        self._known: dict[str, str] = {
            handle_id: json.dumps(record) for handle_id, record in data["sessions"].items()
        }

    def _commit(self, handle_id: str, record: dict[str, Any] | None) -> None:
        """Save one record, or its removal, and then change it in memory.

        Args:
            handle_id: The unique handle identifier for the session.
            record: The new record, or `None` to remove the session.

        Raises:
            RegistryConflictError: If another process changed the session.
            RegistryDataError: If the file no longer holds a registry.
            RegistryLockError: If another process holds the lock for too long.
        """
        # Encoded and decoded, so that it compares equal to what a later load returns.
        saved = None if record is None else json.loads(json.dumps(record))
        with self._locked():
            data = self._load()
            sessions = data["sessions"]
            stored = json.dumps(sessions[handle_id]) if handle_id in sessions else None
            # A removal of a record that is already gone has nothing to lose.
            if stored != self._known.get(handle_id) and not (stored is None and saved is None):
                msg = f"Another process changed session {handle_id!r} in {self.path}"
                raise RegistryConflictError(msg)
            if saved is None:
                sessions.pop(handle_id, None)
            else:
                sessions[handle_id] = saved
            self._replace(data)
            # Set before the directory is synced: if that fails, the file still holds the change,
            # and a rollback by the caller must not look like a conflict.
            if saved is None:
                self._known.pop(handle_id, None)
            else:
                self._known[handle_id] = json.dumps(saved)
            self._sync_directory()
        super()._commit(handle_id, record)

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
        lock_path = self.path.with_name(f"{self.path.name}.lock")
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
