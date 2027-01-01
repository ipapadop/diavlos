# SPDX-License-Identifier: Apache-2.0
"""Real processes for the unit and integration tests, on Linux and macOS."""

import os
import shutil
import subprocess
import sys

import pytest

from diavlos.transport.process import _kill_session, _session_members

SETSID = (
    "setsid"
    if shutil.which("setsid")
    else "perl -MPOSIX -e 'POSIX::setsid() == $$ or fork && exit, POSIX::setsid(); exec @ARGV' --"
)
"""Shell words that run a command in a POSIX session of its own. macOS has no `setsid`, and there
the function of Perl returns a true value also if it fails, as for the leader of a group."""

OWN_GROUP = "timeout 60" if shutil.which("timeout") else "perl -e 'setpgrp; exec @ARGV' --"
"""Shell words that run a command in a process group of its own. macOS has no `timeout`."""

linux_commands = pytest.mark.skipif(
    sys.platform == "darwin",
    reason="a macOS host runs the programs of diavlos.host_fallbacks instead",
)
"""Marks a test of the commands that read `/proc`, filter what `pgrep` finds, or manage mounts."""


def is_running(pid: int) -> bool:
    """Return whether a process exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def has_ended(pid: int) -> bool:
    """Return whether a process is gone, or is a zombie.

    A zombie still exists for `kill`, and stays for as long as its parent doesn't reap it. In some
    containers, the first process never does.
    """
    status = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    return status.stdout.strip()[:1] in {"", "Z"}


def session_members(leader: int) -> set[int]:
    """Return the IDs of the processes in a POSIX session."""
    return _session_members(leader)


def end_session(leader: int) -> None:
    """Kill every process in the POSIX session that a child of this process leads."""
    _kill_session(leader)
