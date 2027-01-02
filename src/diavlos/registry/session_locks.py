# SPDX-License-Identifier: Apache-2.0
"""The locks that keep two holders from working on one session of a registry file."""

import asyncio
import fcntl
import hashlib
import os
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Self

from diavlos.exceptions import RegistryLockError, SessionBusyError

POLL_SECONDS = 0.05
"""The time between two attempts. Nothing in this process can signal the release of another."""


@dataclass(slots=True)
class _LockFile:
    """The open file of the locks of one registry, which all holders in this process share.

    The system drops the locks of a process as soon as the process closes the file anywhere, and
    doesn't keep two holders in one process apart. So the file is open once, and closed after the
    last lock.

    Attributes:
        descriptor: The open file.
        held: The number of holders of each locked byte, or `None` if one holder has it alone.
    """

    descriptor: int
    held: dict[int, int | None] = field(default_factory=dict[int, int | None])


_open_files: dict[tuple[int, Path], _LockFile] = {}
"""The open lock files by process and path. A forked child must not use those of its parent."""


class SessionLocks:
    """The locks of one holder on sessions of a registry file, released together at its end.

    One byte of `FILE.sessions.lock` stands for each session, at an offset that its handle gives,
    so no file is left for each session. A lock ends with its process, so a crash doesn't leave it
    behind. `diavlos-cli` 0.2.0 takes the same locks.
    """

    def __init__(self, path: Path, *, shared: bool = False) -> None:
        """Name the file, without a lock.

        Args:
            path: The registry file, with symbolic links resolved. Its directory must exist.
            shared: `True` to share each session with holders that pass `True` too.
        """
        self._key = (os.getpid(), path.with_name(f"{path.name}.sessions.lock"))
        self._shared = shared
        self._offsets: set[int] = set()

    def __enter__(self) -> Self:
        """Return the locks."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Release every lock of this holder."""
        for offset in self._offsets:
            self._release(offset)
        self._offsets.clear()

    def lock(self, handle_id: str) -> None:
        """Lock a session, unless this holder has it already.

        Args:
            handle_id: The handle of the session.

        Raises:
            SessionBusyError: If another holder has the session, in this process or another one.
        """
        # 7 bytes: an offset is a signed number of 8.
        offset = int.from_bytes(hashlib.sha256(os.fsencode(handle_id)).digest()[:7])
        if offset in self._offsets:
            return
        if not self._acquire(offset):
            msg = f"Session {handle_id!r} is in use by another process or task; try again"
            raise SessionBusyError(msg)
        self._offsets.add(offset)

    async def wait_for(self, handle_id: str, seconds: float) -> None:
        """Lock a session, and try again for some time if another holder has it.

        Args:
            handle_id: The handle of the session.
            seconds: The time to try for, or 0 to try once.

        Raises:
            SessionBusyError: If another holder still has the session.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            try:
                return self.lock(handle_id)
            except SessionBusyError:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise
            await asyncio.sleep(min(POLL_SECONDS, remaining))

    def _acquire(self, offset: int) -> bool:
        """Lock one byte, and return whether that was possible."""
        file = _open_files.get(self._key)
        if file is None:
            file = _LockFile(os.open(self._key[1], os.O_RDWR | os.O_CREAT, 0o600))
            _open_files[self._key] = file
        holders = file.held.get(offset, 0)
        if holders is None or (holders and not self._shared):
            return False
        if not holders:
            operation = fcntl.LOCK_SH if self._shared else fcntl.LOCK_EX
            try:
                fcntl.lockf(file.descriptor, operation | fcntl.LOCK_NB, 1, offset)
            except OSError as exc:
                self._close_unused(file)
                if isinstance(exc, (BlockingIOError, PermissionError)):  # Systems differ.
                    return False
                raise
        file.held[offset] = holders + 1 if self._shared else None
        return True

    def _release(self, offset: int) -> None:
        """Release one byte, and close the file after the last one."""
        file = _open_files[self._key]
        holders = file.held[offset]
        if holders is not None and holders > 1:
            file.held[offset] = holders - 1
            return
        del file.held[offset]
        fcntl.lockf(file.descriptor, fcntl.LOCK_UN, 1, offset)
        self._close_unused(file)

    def _close_unused(self, file: _LockFile) -> None:
        """Close a lock file that holds no lock."""
        if not file.held:
            del _open_files[self._key]
            os.close(file.descriptor)


@contextmanager
def open_file(path: Path, flags: int = os.O_RDWR | os.O_CREAT) -> Generator[int]:
    """Open a file, by default a lock file that only its owner can use, and close it at the end.

    Args:
        path: The file, or a directory.
        flags: The flags of `os.open()`.

    Yields:
        The descriptor.
    """
    descriptor = os.open(path, flags, 0o600)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@asynccontextmanager
async def share_file(path: Path, timeout: float) -> AsyncGenerator[None]:
    """Keep out a program that locks the whole registry file, as `diavlos-cli` 0.1.0 does.

    Args:
        path: The registry file, with symbolic links resolved. Its directory must exist.
        timeout: The number of seconds to wait for such a program.

    Raises:
        RegistryLockError: If the program holds the lock for longer.
    """
    lock_path = path.with_name(f"{path.name}.lock")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    with open_file(lock_path) as descriptor:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if loop.time() >= deadline:
                    msg = f"Another process still holds {lock_path} after {timeout}s"
                    raise RegistryLockError(msg) from None
            await asyncio.sleep(POLL_SECONDS)
        yield
