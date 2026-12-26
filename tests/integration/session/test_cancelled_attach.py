# SPDX-License-Identifier: Apache-2.0
"""A cancelled attach must not leave its program holding the terminal."""

import asyncio
import contextlib
import os
import pty
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from diavlos.registry import SessionRegistry
from diavlos.session import SessionFactory
from diavlos.session_type import SessionType
from diavlos.transport import Transport

from .. import support

pytestmark = [pytest.mark.integration, pytest.mark.local]

ATTACH = """
import asyncio, fcntl, os, sys, termios
from diavlos.transport import LocalTransport
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
async def main():
    task = asyncio.create_task(LocalTransport().interactive(sys.argv[1]))
    while not os.path.exists(sys.argv[2]):
        await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.wait([task])
    await asyncio.sleep(60)
asyncio.run(main())
"""


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param(SessionType.TMUX, marks=pytest.mark.tmux),
        pytest.param(SessionType.DTACH, marks=pytest.mark.dtach),
    ],
)
async def test_a_cancelled_local_attach_ends(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_registry: SessionRegistry,
    wait_until: Callable[..., None],
    kind: SessionType,
) -> None:
    transport: Transport = request.getfixturevalue(f"local_{kind.value}_transport")
    name = {"session_name": f"diavlos-{uuid.uuid4().hex}"} if kind is SessionType.TMUX else {}
    session = await SessionFactory().create(
        kind, transport, isolated_registry, host=None, workspace="/tmp", **name
    )
    support.add_finalizer(request, session.terminate)
    interactive = AsyncMock()
    monkeypatch.setattr(transport, "interactive", interactive)
    await session.interactive_shell()
    command = interactive.call_args.args[0]
    cancel = tmp_path / "cancel"
    master, slave = pty.openpty()
    os.set_blocking(master, False)
    caller = subprocess.Popen(
        [sys.executable, "-c", ATTACH, command, str(cancel)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        env={**os.environ, "TERM": "xterm"},
    )

    def attached() -> bool:
        """Whether the caller's terminal has another process than the caller."""
        with contextlib.suppress(BlockingIOError):
            os.read(master, 65536)  # so that the program is not blocked writing to it
        output = subprocess.run(
            ["pgrep", "-s", str(caller.pid)], capture_output=True, text=True, check=False
        ).stdout
        return len(output.split()) > 1

    try:
        await wait_until(attached, description="the attach")
        await asyncio.sleep(0.5)
        assert attached()

        cancel.touch()

        await wait_until(lambda: not attached(), description="the attached program to end")
        assert caller.poll() is None
    finally:
        caller.kill()
        caller.wait()
        os.close(master)
        os.close(slave)
