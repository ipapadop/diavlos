# SPDX-License-Identifier: Apache-2.0
"""Ending the SSH master of a tunnel whose control socket is gone.

The file of a control socket can vanish while its master runs: a logout can remove
`XDG_RUNTIME_DIR`, and a cleanup of `/tmp` can remove a socket in use, because ssh binds it under
another name first. The tunnel then stays open, and ssh can't close it any more. Its master is still
known by its arguments, which hold the control path, and that path holds the handle of the session.
"""

import asyncio
import logging
import os
import signal
from contextlib import suppress
from pathlib import Path

from diavlos.concurrency import call_in_thread
from diavlos.exceptions import TransportError

logger = logging.getLogger(__name__)

PROC = Path("/proc")
"""Where Linux lists the processes. Module scope because the tests patch it."""

EXIT_SECONDS = 5.0
"""Seconds a master has to exit on each signal. Module scope because the tests patch it."""

_POLL_SECONDS = 0.02


async def end_masters(control_path: str) -> bool:
    """End each SSH master of this user that was started with a control path.

    Args:
        control_path: The control path of one tunnel, which no other program is started with.

    Returns:
        `True` if a master ran; `False` if none did, or if the system has no `/proc` to find it in,
        which is logged.

    Raises:
        TransportError: If a master can't be signalled, or still runs after `SIGKILL`.
    """
    if not PROC.joinpath("self").exists():
        logger.warning(
            "Without /proc, an SSH master that lost its control socket %s can't be found",
            control_path,
        )
        return False
    found = False
    for number in (signal.SIGTERM, signal.SIGKILL):
        if not await call_in_thread(lambda number=number: _signal_masters(control_path, number)):
            return found
        found = True
        deadline = asyncio.get_running_loop().time() + EXIT_SECONDS
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(_POLL_SECONDS)
            if not await call_in_thread(lambda: _masters(control_path)):
                return found
    msg = f"The SSH master of {control_path!r} doesn't end"
    raise TransportError(msg)


def is_master(cmdline: bytes, control_path: str) -> bool:
    """Return whether the arguments of a process are those of a control path's master.

    Args:
        cmdline: The arguments, each ended by a null byte. They are empty for a process that ended.
        control_path: The control path.
    """
    arguments = cmdline.split(b"\0")
    path = os.fsencode(control_path)
    # OpenSSH can replace the arguments of a master in the background with a title.
    return arguments[0] == b"ssh: " + path + b" [mux]" or any(
        arguments[index : index + 3] == [b"-M", b"-S", path] for index in range(len(arguments))
    )


def _masters(control_path: str) -> list[int]:
    """Find the running masters of a control path.

    Args:
        control_path: The control path.

    Returns:
        The process IDs of those that belong to this user.
    """
    found: list[int] = []
    for process in PROC.iterdir():
        if not process.name.isdecimal():
            continue
        # A process can end while it is read, and another user's can be hidden.
        with suppress(OSError):
            if is_master((process / "cmdline").read_bytes(), control_path) and _is_own(process):
                found.append(int(process.name))
    return found


def _is_own(process: Path) -> bool:
    """Return whether a process runs as this user, since any user can copy its arguments.

    Args:
        process: The directory of the process. Its owner isn't always the user of the process.
    """
    status = (process / "status").read_text(encoding="utf-8", errors="replace")
    return any(
        line.startswith("Uid:") and int(line.split()[1]) == os.getuid()
        for line in status.splitlines()
    )


def _signal_masters(control_path: str, number: signal.Signals) -> bool:
    """Send a signal to each master of a control path.

    Args:
        control_path: The control path.
        number: The signal.

    Returns:
        `True` if one ran; `False` otherwise.

    Raises:
        TransportError: If one can't be signalled.
    """
    masters = _masters(control_path)
    for pid in masters:
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass
        except OSError as exc:
            msg = f"The SSH master of {control_path!r} can't be signalled"
            raise TransportError(msg) from exc
    return bool(masters)
