# SPDX-License-Identifier: Apache-2.0
"""Real GNU Screen sessions."""

import asyncio
import contextlib
import os
import pty
import select
import shlex
import subprocess
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from diavlos import (
    Diavlos,
    Session,
    SessionFactory,
    SessionRegistry,
    SessionStatus,
    SessionType,
)
from diavlos.exceptions import SessionExecutionError, SessionSetupError
from diavlos.session_root import session_root_path
from diavlos.transport import SSHTransport, Transport
from tests import waiting

from .. import support

pytestmark = [pytest.mark.integration, pytest.mark.screen]

TRANSPORTS = [
    pytest.param("local_screen_transport", marks=pytest.mark.local, id="local"),
    pytest.param("ssh_screen_transport", marks=pytest.mark.ssh, id="ssh"),
]


def _diavlos(transport: Transport, registry: SessionRegistry) -> Diavlos:
    host = transport.host if isinstance(transport, SSHTransport) else None
    return Diavlos(transport, SessionFactory(), registry, host)


async def _create(request: pytest.FixtureRequest, diavlos: Diavlos, workspace: str) -> Session:
    session = await diavlos.create_session(
        SessionType.SCREEN, session_name=f"diavlos-{uuid.uuid4().hex[:8]}", workspace=workspace
    )

    async def terminate() -> None:
        if diavlos.registry.get_session(session.handle_id) is not None:
            await diavlos.terminate_session(session.handle_id)

    support.add_finalizer(request, terminate)
    return session


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_create_exec_and_terminate(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    workspace = tmp_path / "work space"
    workspace.mkdir()
    diavlos = _diavlos(transport, isolated_registry)
    session = await _create(request, diavlos, str(workspace))

    assert (await session.exec_cmd("pwd", timeout=20)).stdout == f"{workspace}\n"
    assert (await session.exec_cmd("(exit 3)", timeout=20)).exit_code == 3
    await session.terminate()

    assert not Path(session_root_path(session.handle_id)).exists()
    assert isolated_registry.list_sessions(include_incomplete=True) == []


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_terminate_ends_the_jobs(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    """A job, and a background process of the shell that ignores the hangup, both end."""
    transport: Transport = request.getfixturevalue(transport_fixture)
    session = await _create(request, _diavlos(transport, isolated_registry), str(tmp_path))
    numbers = [f"9{uuid.uuid4().int % 10**8:08d}" for _ in range(2)]
    # The brackets keep the pattern from matching the shell that runs pgrep.
    patterns = [shlex.quote(f"[s]leep {number}") for number in numbers]

    async def running(pattern: str) -> bool:
        return bool((await transport.run(f"pgrep -f -- {pattern} || true")).strip())

    async def kill_leftovers() -> None:
        for pattern in patterns:
            with contextlib.suppress(Exception):
                await transport.run(f"pkill -KILL -f -- {pattern}")

    support.add_finalizer(request, kill_leftovers)
    await session.start_job(f"sleep {numbers[0]}")
    await session.exec_cmd(f"nohup sleep {numbers[1]} >/dev/null 2>&1 &", timeout=20)
    for pattern in patterns:
        await waiting.wait_until(lambda p=pattern: running(p), description="the sleep to start")

    await session.terminate()

    assert [await running(pattern) for pattern in patterns] == [False, False]


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_renamed_session(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    """A session that a user renamed stays active, and every operation reaches it."""
    transport: Transport = request.getfixturevalue(transport_fixture)
    diavlos = _diavlos(transport, isolated_registry)
    session = await _create(request, diavlos, str(tmp_path))
    await session.exec_cmd("screen -X sessionname renamed", timeout=20)

    assert await diavlos.session_status(session.handle_id) is SessionStatus.ACTIVE
    assert (await diavlos.reconcile()).active == [session.handle_id]
    assert ".renamed" in (await session.exec_cmd("screen -ls", timeout=20)).stdout
    await session.capture_output()
    await session.terminate()

    assert not Path(session_root_path(session.handle_id)).exists()


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_session_with_a_name_that_is_too_long(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    """Screen can't reach such a session and lists it as dead, but its programs still run."""
    transport: Transport = request.getfixturevalue(transport_fixture)
    diavlos = _diavlos(transport, isolated_registry)
    session = await _create(request, diavlos, str(tmp_path))
    root = Path(session_root_path(session.handle_id))
    pid, _, screen_pid = (root / "screen" / "shell").read_text().split()
    await session.run_cmd(f"screen -X sessionname {'n' * 80}")

    async def listed_as_dead() -> bool:
        listing = await transport.run(f"SCREENDIR={root}/screen screen -ls || true")
        return "(Dead" in listing

    async def ended() -> bool:
        return not await transport.run(f"ps -o pid= -p {pid} -p {screen_pid} || true")

    await waiting.wait_until(listed_as_dead, description="the long name")

    assert await diavlos.session_status(session.handle_id) is SessionStatus.ACTIVE
    assert (await diavlos.reconcile()).active == [session.handle_id]
    await session.terminate()

    assert not root.exists()
    await waiting.wait_until(ended, description="the end of screen")


@pytest.mark.local
async def test_two_terminals_share_a_session(
    local_screen_transport: Transport,
    request: pytest.FixtureRequest,
    isolated_registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A terminal that is left open elsewhere doesn't keep another one out."""
    session = await _create(
        request, _diavlos(local_screen_transport, isolated_registry), str(tmp_path)
    )
    interactive = AsyncMock()
    monkeypatch.setattr(local_screen_transport, "interactive", interactive)
    await session.interactive_shell()
    command = interactive.call_args.args[0]
    terminals: list[tuple[subprocess.Popen[bytes], int]] = []

    def close() -> None:
        for client, master in terminals:
            client.kill()
            client.wait()
            os.close(master)

    request.addfinalizer(close)

    def read_until(master: int, text: bytes) -> bool:
        shown = b""
        while text not in shown and select.select([master], [], [], 10)[0]:
            try:
                shown += os.read(master, 65536)
            except OSError:  # The client has ended.
                break
        return text in shown

    await session.run_cmd("echo rea''dy")
    for _ in range(2):
        master, slave = pty.openpty()
        client = subprocess.Popen(
            ["sh", "-c", command],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
            env={**os.environ, "TERM": "xterm"},
        )
        os.close(slave)
        terminals.append((client, master))
        # Two that attach at the same moment don't keep each other out, whatever the option is.
        assert await asyncio.to_thread(read_until, master, b"ready")
    await session.run_cmd("echo sh''own")

    for _, master in terminals:
        assert await asyncio.to_thread(read_until, master, b"shown")
    assert [client.poll() for client, _ in terminals] == [None, None]


@pytest.mark.local
async def test_no_24_bit_colors(
    local_screen_transport: Transport,
    request: pytest.FixtureRequest,
    isolated_registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Screen 4 reads such a color as other attributes, so no program may be told to send it."""
    monkeypatch.setenv("COLORTERM", "truecolor")
    session = await _create(
        request, _diavlos(local_screen_transport, isolated_registry), str(tmp_path)
    )

    result = await session.exec_cmd('echo "[${COLORTERM-unset}]"', timeout=20)

    assert result.stdout == "[unset]\n"


@pytest.mark.local
async def test_windows_of_the_user(
    local_screen_transport: Transport,
    request: pytest.FixtureRequest,
    isolated_registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Diavlos keeps to its own window, and the session ends with the shell in it."""
    child = f"sleep 9{uuid.uuid4().int % 10**8:08d}"
    config = tmp_path / "screenrc"
    config.write_text(f"screen -t mine {child}\n")
    monkeypatch.setenv("SCREENRC", str(config))
    diavlos = _diavlos(local_screen_transport, isolated_registry)
    session = await _create(request, diavlos, str(tmp_path))
    runs = f"pgrep -f -- '^[s]{child[1:]}' || true"

    # The configuration opens its window first, so that one has the number 0.
    assert (await session.exec_cmd("echo $WINDOW", timeout=20)).stdout == "1\n"
    await session.run_cmd("echo of-this-window")

    async def shown() -> bool:
        return "\nof-this-window" in await session.capture_output()

    await waiting.wait_until(shown, description="the output")
    with pytest.raises(SessionExecutionError, match="Session ended before reporting"):
        await session.exec_cmd("exit", timeout=30)
    assert await local_screen_transport.run(runs)
    assert await diavlos.session_status(session.handle_id) is SessionStatus.VANISHED
    assert (await diavlos.reconcile()).released == [session.handle_id]

    assert await local_screen_transport.run(runs) == ""
    assert not Path(session_root_path(session.handle_id)).exists()


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_missing_workspace_fails(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    diavlos = _diavlos(transport, isolated_registry)

    with pytest.raises(SessionSetupError) as caught:
        await _create(request, diavlos, str(tmp_path / "absent"))

    assert (caught.value.failed_step, caught.value.cleanup_error) == ("runtime", None)
    assert isolated_registry.list_sessions(include_incomplete=True) == []


@pytest.mark.parametrize("transport_fixture", TRANSPORTS)
async def test_lines_sent_at_once_stay_whole(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    """Screen types a long line in several parts, which must not mix with those of another line."""
    transport: Transport = request.getfixturevalue(transport_fixture)
    diavlos = _diavlos(transport, isolated_registry)
    session = await _create(request, diavlos, str(tmp_path))
    # Another object for the same session shares no lock, as another process.
    other = await diavlos.get_session(session.handle_id)
    assert other is not None

    results = await asyncio.gather(
        *([session, other][n % 2].exec_cmd(f"echo {n}", timeout=60) for n in range(12))
    )
    assert [result.stdout for result in results] == [f"{n}\n" for n in range(12)]

    texts = [letter * 1500 for letter in "abcd"]
    await asyncio.gather(*(session.run_cmd(f"echo {text} > {text[0]}") for text in texts))
    assert (await session.exec_cmd("cat a b c d", timeout=60)).stdout.split() == texts


@pytest.mark.local
async def test_capture_ends_with_the_output(
    request: pytest.FixtureRequest,
    local_screen_transport: Transport,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    """The window is higher than its output, and the empty rows must not count as lines."""
    session = await _create(
        request, _diavlos(local_screen_transport, isolated_registry), str(tmp_path)
    )
    await session.exec_cmd("printf 'first\\n\\nlast\\n' > /dev/tty", timeout=20)

    # The prompt after the output takes more than one row if the path is long.
    captured = (await session.capture_output(lines=6)).splitlines()

    assert captured[-1]
    start = captured.index("first")
    assert captured[start : start + 3] == ["first", "", "last"]
