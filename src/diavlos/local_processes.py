# SPDX-License-Identifier: Apache-2.0
"""The processes of the machine that runs Diavlos, on Linux and macOS.

These calls block. `host_fallbacks.py` renders the commands that do the same on a session host.
"""

import os
import sys
from contextlib import suppress
from pathlib import Path

if sys.platform == "darwin":
    import ctypes

    _LIBRARY = ctypes.CDLL(None)
    _CTL_KERN = 1
    _KERN_PROCARGS2 = 49

    def process_ids() -> list[int]:
        """Return the ID of every process, or none if the system can't list them."""
        # Room for processes that start between the two calls.
        pids = (ctypes.c_int * (_LIBRARY.proc_listallpids(None, 0) + 256))()
        _LIBRARY.proc_listallpids(pids, ctypes.sizeof(pids))
        return [pid for pid in pids if pid > 0]  # zero where unused, also if the call failed

    def own_arguments(pid: int) -> bytes:
        """Return the arguments of a process of this user.

        Args:
            pid: The process ID.

        Returns:
            The arguments, each ended by a null byte, with the program before them and the
            environment after them. Empty if the process ended or, except for root, is another
            user's.
        """
        name = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
        buffer = ctypes.create_string_buffer(os.sysconf("SC_ARG_MAX"))
        size = ctypes.c_size_t(len(buffer))
        failed = _LIBRARY.sysctl(name, 3, buffer, ctypes.byref(size), None, 0)
        return b"" if failed else ctypes.string_at(buffer, size.value)

else:
    PROC = Path("/proc")
    """Where Linux lists the processes. Module scope because the tests patch it."""

    def process_ids() -> list[int]:
        """Return the ID of every process, or none if the system can't list them."""
        with suppress(OSError):
            return [int(entry.name) for entry in PROC.iterdir() if entry.name.isdecimal()]
        return []

    def own_arguments(pid: int) -> bytes:
        """Return the arguments of a process of this user.

        Args:
            pid: The process ID.

        Returns:
            The arguments, each ended by a null byte. Empty if the process ended or is another
            user's.
        """
        process = PROC / str(pid)
        # An error means that the process ended, or is hidden, as another user's can be.
        with suppress(OSError):
            # The owner of the directory isn't always the user of the process.
            if f"\nUid:\t{os.getuid()}\t".encode() in (process / "status").read_bytes():
                return (process / "cmdline").read_bytes()
        return b""
