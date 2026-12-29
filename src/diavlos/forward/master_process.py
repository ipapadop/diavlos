# SPDX-License-Identifier: Apache-2.0
"""Ending the SSH master of a tunnel whose control socket is gone.

The file of a control socket can vanish while its master runs. For example, ssh binds the socket
under another name first, so a cleanup of `/tmp` doesn't see that it is in use. The tunnel then
stays open, and ssh can't close it any more. Its master is still known by the control path in its
arguments.
"""

import asyncio
import logging
import os
import signal
from collections.abc import Sequence
from functools import partial

from diavlos.concurrency import call_in_thread
from diavlos.exceptions import TransportError
from diavlos.local_processes import own_arguments, process_ids

logger = logging.getLogger(__name__)

EXIT_SECONDS = 5.0
"""Seconds a master has to exit on each signal. Module scope because the tests patch it."""

_POLL_SECONDS = 0.02


async def end_masters(control_path: str) -> bool:
    """End each SSH master of this user that was started with a control path.

    Args:
        control_path: The control path of one tunnel, which no other program is started with.

    Returns:
        `True` if a master ran; `False` if none did, or if the system can't list its
        processes, which is logged.

    Raises:
        TransportError: If a master can't be signalled, or still runs after `SIGKILL`.
    """
    pids = await call_in_thread(process_ids)
    if not pids:
        logger.warning(
            "An SSH master that lost its control socket %s can't be found on this system",
            control_path,
        )
        return False
    masters = await call_in_thread(partial(_find_masters, pids, control_path))
    if not masters:
        return False
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGKILL):
        _signal(masters, control_path, number)
        deadline = loop.time() + EXIT_SECONDS
        while masters and loop.time() < deadline:
            await asyncio.sleep(_POLL_SECONDS)
            # Each is recognized again, because another process can get the ID of one that ended.
            masters = await call_in_thread(partial(_find_masters, masters, control_path))
        if not masters:
            return True
    msg = f"The SSH master of {control_path!r} doesn't end"
    raise TransportError(msg)


def master_options(control_path: str) -> tuple[str, ...]:
    """Return the ssh options that start a master, by which `is_master` recognizes it.

    Args:
        control_path: The control path of the master.
    """
    return ("-M", "-S", control_path)


def is_master(cmdline: bytes, control_path: str) -> bool:
    """Return whether the arguments of a process are those of a control path's master.

    Args:
        cmdline: The arguments, each ended by a null byte, and on macOS more before and after them.
            They are empty for a process that ended.
        control_path: The control path.
    """
    options = os.fsencode("\0".join(["", *master_options(control_path), ""]))
    # OpenSSH can replace the arguments of a master in the background with a title. It starts with
    # the name of the program.
    title = os.fsencode(f": {control_path} [mux]\0")
    return options in cmdline or title in cmdline


def _find_masters(pids: Sequence[int], control_path: str) -> list[int]:
    """Return which processes are running masters of a control path that belong to this user.

    Args:
        pids: The process IDs to look at.
        control_path: The control path.
    """
    return [pid for pid in pids if is_master(own_arguments(pid), control_path)]


def _signal(pids: Sequence[int], control_path: str, number: signal.Signals) -> None:
    """Send a signal to the masters of a control path.

    Args:
        pids: The process IDs. One that has ended is skipped.
        control_path: The control path.
        number: The signal.

    Raises:
        TransportError: If one can't be signalled.
    """
    for pid in pids:
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass
        except OSError as exc:
            msg = f"The SSH master of {control_path!r} can't be signalled"
            raise TransportError(msg) from exc
