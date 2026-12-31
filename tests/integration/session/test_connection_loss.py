# SPDX-License-Identifier: Apache-2.0
"""`exec_cmd()` while the SSH connection fails, through a proxy that the tests cut."""

import asyncio
import contextlib
import shlex
import subprocess
import uuid
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath

import pytest

from diavlos import Diavlos, Session, SessionFactory
from diavlos.exceptions import SessionExecutionError, TransportError
from diavlos.registry import SessionRegistry
from diavlos.transport import SSHTransport
from tests.waiting import wait_until

from .. import support

pytestmark = [pytest.mark.integration, pytest.mark.ssh]


class Proxy:
    """A TCP proxy in front of sshd. While it is down, it refuses connections."""

    def __init__(self, host: str, port: int) -> None:
        self.target = (host, port)
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def up(self) -> None:
        if self._server is not None and self._server.is_serving():
            return
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def down(self) -> None:
        assert self._server is not None
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            upstream_reader, upstream_writer = await asyncio.open_connection(*self.target)
            self._writers |= {writer, upstream_writer}
            await asyncio.gather(
                self._copy(reader, upstream_writer), self._copy(upstream_reader, writer)
            )

    @staticmethod
    async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        writer.close()


@pytest.fixture
async def proxy(ssh_transport: SSHTransport) -> AsyncIterator[Proxy]:
    """A proxy in front of the sshd of the test host."""
    config = subprocess.run(
        ["ssh", "-G", ssh_transport.host], check=True, capture_output=True, text=True
    ).stdout
    settings = dict(line.split(" ", 1) for line in config.splitlines() if " " in line)
    proxy = Proxy(settings["hostname"], int(settings["port"]))
    await proxy.up()
    yield proxy
    await proxy.down()


@pytest.fixture
def proxied_transport(ssh_transport: SSHTransport, proxy: Proxy, tmp_path: Path) -> SSHTransport:
    """A transport that reaches the test host through the proxy."""
    wrapper = tmp_path / "ssh"
    alias = ssh_transport.host.rpartition("@")[2]
    wrapper.write_text(
        f"#!/bin/sh\nexec ssh -o HostName=127.0.0.1 -o Port={proxy.port} "
        f'-o HostKeyAlias={shlex.quote(alias)} "$@"\n'
    )
    wrapper.chmod(0o700)
    transport = SSHTransport(ssh_transport.host, batch_mode=True, connect_timeout=5)
    transport.executable = str(wrapper)  # type: ignore[misc]
    return transport


@pytest.fixture(params=["tmux", "dtach"])
async def session(
    request: pytest.FixtureRequest, proxied_transport: SSHTransport, proxy: Proxy
) -> AsyncIterator[Session]:
    request.getfixturevalue(f"ssh_{request.param}_transport")
    diavlos = Diavlos(proxied_transport, SessionFactory(), SessionRegistry())
    options = {"session_name": f"loss-{uuid.uuid4().hex[:8]}"} if request.param == "tmux" else {}
    session = await diavlos.create_session(request.param, workspace="/tmp", **options)
    yield session
    await proxy.up()  # a failed test can leave it down
    await session.terminate()


@pytest.fixture
async def directory(request: pytest.FixtureRequest, ssh_transport: SSHTransport) -> str:
    """A directory on the host. The connection to it isn't cut."""
    return await support.make_directory(request, ssh_transport)


async def cut_once_begun(proxy: Proxy, transport: SSHTransport, begun: str) -> None:
    """Cut the connection once the command has made a file."""

    async def has_begun() -> bool:
        return await transport.run(f"test -e {begun} && echo yes || :") == "yes\n"

    await wait_until(has_begun, description="the command to begin")
    await asyncio.sleep(0.3)  # so that the call that waits for the result is running
    await proxy.down()


async def test_result_after_lost_connection(
    session: Session, proxy: Proxy, ssh_transport: SSHTransport, directory: str
) -> None:
    """The command runs once, and its result arrives, although the connection was down."""
    ran = f"{directory}/ran"
    command = f"echo ran >> {ran}; sleep 3; cat {ran}; (exit 3)"
    running = asyncio.create_task(session.exec_cmd(command, timeout=30))

    await cut_once_begun(proxy, ssh_transport, ran)
    await asyncio.sleep(1.5)
    assert not running.done()
    await proxy.up()

    result = await running
    assert (result.exit_code, result.stdout) == (3, "ran\n")


async def test_result_can_be_read_after_giving_up(
    session: Session, proxy: Proxy, ssh_transport: SSHTransport, directory: str
) -> None:
    """The error gives the reason and the directory with the result."""
    command = f"touch {directory}/begun; sleep 3; echo late; (exit 4)"
    running = asyncio.create_task(session.exec_cmd(command, timeout=3))
    await cut_once_begun(proxy, ssh_transport, f"{directory}/begun")

    with pytest.raises(TransportError, match=r"may still run\..* Connection refused") as error:
        await running

    await proxy.up()
    spool = next(word for word in str(error.value).split() if "/exec/" in word)
    assert PurePosixPath(spool).parent == session.session_root / "exec"
    # The shell takes this command only once the first one has ended.
    result = await session.exec_cmd(f"cat {spool}/out {spool}/rc", timeout=20)
    assert result.stdout == "late\n4"


@pytest.mark.parametrize("session", ["tmux"], indirect=True)
async def test_lost_interrupt_ends_the_wait(
    session: Session, ssh_transport: SSHTransport, directory: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dropped command is reported although `interrupt()` lost the connection."""
    begun = f"{directory}/begun"
    dropped = asyncio.create_task(session.exec_cmd(f"touch {begun}; sleep 60"))

    async def has_begun() -> bool:
        return await ssh_transport.run(f"test -e {begun} && echo yes || :") == "yes\n"

    await wait_until(has_begun, description="the command to begin")
    run = session.transport.run
    lost = False

    async def lossy_run(command: str) -> str:
        nonlocal lost
        output = "" if lost else await run(command)
        if lost or "DIAVLOS_SCRIPT_" in command:  # the call that starts the last command
            lost = True
            msg = "lost"
            raise TransportError(msg)
        return output

    monkeypatch.setattr(session.transport, "run", lossy_run)
    with pytest.raises(TransportError, match="may still run"):
        await session.interrupt()
    lost = False
    monkeypatch.setattr(session.transport, "run", run)

    with pytest.raises(SessionExecutionError, match="was interrupted"):
        await asyncio.wait_for(dropped, 20)
