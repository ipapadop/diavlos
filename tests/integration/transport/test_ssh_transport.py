# SPDX-License-Identifier: Apache-2.0
import asyncio
import contextlib
import os
import shlex
import shutil
import socket
import subprocess
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from diavlos.exceptions import TransportError
from diavlos.transport import SSHTransport
from tests import waiting
from tests.integration import support

pytestmark = [pytest.mark.integration, pytest.mark.ssh]


async def test_run_captures_stdout(ssh_transport: SSHTransport) -> None:
    assert await ssh_transport.run("printf diavlos-ssh") == "diavlos-ssh"


async def test_push_and_pull_round_trip(ssh_transport: SSHTransport, tmp_path: Path) -> None:
    token = uuid.uuid4().hex
    remote_path = f"/tmp/diavlos-integration-{token}.txt"
    source = tmp_path / "source.txt"
    pulled = tmp_path / "pulled.txt"
    source.write_text(token)
    try:
        await ssh_transport.push(str(source), remote_path)
        await ssh_transport.pull(remote_path, str(pulled))
        assert pulled.read_text() == token
    finally:
        with contextlib.suppress(Exception):
            await ssh_transport.run(f"rm -f {shlex.quote(remote_path)}")


async def test_failing_command(ssh_transport: SSHTransport) -> None:
    with pytest.raises(TransportError, match="SSH command failed"):
        await ssh_transport.run("sh -c 'printf expected-failure >&2; exit 23'")


_HOSTILE_NAMES = (
    "semi;touch {marker};#",
    "sp ace $HOME `id`",
    "star*",
    "a[1b]",
    "quote'\"",
    "back\\slash",
    "~tilde",
)


@pytest.fixture
async def remote_directory(ssh_transport: SSHTransport) -> AsyncIterator[str]:
    # The decoys are what a glob of "a[1b]" or "star*" would also match.
    directory = (
        await ssh_transport.run(
            'd=$(mktemp -d /tmp/diavlos-integration-XXXXXX) && cd "$d" '
            "&& touch a1 ab star-decoy starx && pwd"
        )
    ).strip()
    try:
        yield directory
    finally:
        with contextlib.suppress(Exception):
            await ssh_transport.run(f"rm -rf -- {shlex.quote(directory)}")


@pytest.fixture(params=["default", "legacy-wrapper"])
def literal_transport(
    request: pytest.FixtureRequest,
    ssh_transport: SSHTransport,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> SSHTransport:
    """The shared transport, optionally behind an scp that asks for the legacy protocol."""
    if request.param == "legacy-wrapper":
        scp = shutil.which("scp")
        assert scp is not None
        wrapper = tmp_path / "scp-legacy"
        wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(scp)} -O "$@"\n')
        wrapper.chmod(0o755)
        monkeypatch.setattr(SSHTransport, "scp_executable", str(wrapper))
    return ssh_transport


@pytest.mark.parametrize("template", _HOSTILE_NAMES)
async def test_literal_remote_paths(
    literal_transport: SSHTransport,
    remote_directory: str,
    tmp_path: Path,
    template: str,
) -> None:
    marker = f"diavlos-pwned-{uuid.uuid4().hex}"
    name = template.format(marker=marker)
    remote_path = f"{remote_directory}/{name}"
    source = tmp_path / "source.txt"
    source.write_text(name)
    pulled = tmp_path / "pulled"
    pulled.mkdir()
    try:
        await literal_transport.push(source, remote_path)
        assert await literal_transport.run(f"cat -- {shlex.quote(remote_path)}") == name

        await literal_transport.pull(remote_path, pulled)
        assert [entry.name for entry in pulled.iterdir()] == [name]
        assert (pulled / name).read_text() == name
    finally:
        injected = await literal_transport.run(
            f"test -e {shlex.quote(marker)} && echo injected; rm -f -- {shlex.quote(marker)}"
        )
    assert injected == ""


@pytest.mark.parametrize("name", ["a:b", "-a"])
async def test_literal_relative_local_paths(
    ssh_transport: SSHTransport,
    remote_directory: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    # scp reads a relative "a:b" as host "a" and a leading "-" as an option.
    monkeypatch.chdir(tmp_path)
    Path(name).write_text(name)
    remote_path = f"{remote_directory}/pushed"
    await ssh_transport.push(name, remote_path)
    assert await ssh_transport.run(f"cat -- {shlex.quote(remote_path)}") == name

    Path(name).unlink()
    await ssh_transport.pull(remote_path, name)
    assert Path(name).read_text() == name


async def test_option_like_command(ssh_transport: SSHTransport, tmp_path: Path) -> None:
    """OpenSSH parses options after the host; without `--` this runs a local command.

    A shared master would skip the proxy command either way, so this connects on its own.
    """
    transport = SSHTransport(
        ssh_transport.host, batch_mode=True, connect_timeout=5, timeout=10, multiplex=False
    )
    marker = tmp_path / "proxy-command-ran"

    with contextlib.suppress(TransportError):
        await transport.run(f"-oProxyCommand=touch {shlex.quote(str(marker))}")

    assert not marker.exists()


async def test_run_ignores_ssh_config_forwards(
    ssh_transport: SSHTransport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The master `run()` opens forwards no agent or port and runs no `LocalCommand`.

    The config includes `~/.ssh/config` rather than editing it. A direct ssh with the same
    config shows that it does forward the agent and the port and run the command, so the
    check is not vacuous; the agent part needs an agent on this machine.
    """
    if not os.environ.get("SSH_AUTH_SOCK"):
        pytest.skip("needs a local SSH agent to forward")
    port = support.free_port()
    marker = tmp_path / "local-command-ran"
    config = tmp_path / "ssh_config"
    config.write_text(
        "Host *\n"
        "    ForwardAgent yes\n"
        f"    LocalForward 127.0.0.1:{port} 127.0.0.1:22\n"
        "    PermitLocalCommand yes\n"
        f"    LocalCommand touch {shlex.quote(str(marker))}\n"
        "    Include ~/.ssh/config\n"
    )
    ssh = [
        SSHTransport.executable,
        "-F",
        str(config),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
    ]
    show_agent = 'printf %s "${SSH_AUTH_SOCK-}"'

    def port_open() -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            return client.connect_ex(("127.0.0.1", port)) == 0

    with subprocess.Popen(
        [*ssh, "-o", "ControlPath=none", "--", ssh_transport.host, f"{show_agent}; sleep 2"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
    ) as direct:
        try:
            await waiting.wait_until(port_open, description="the configured LocalForward")
            stdout, _ = direct.communicate(timeout=10)
        finally:
            direct.kill()
    assert stdout
    assert marker.exists()
    marker.unlink()

    wrapper = tmp_path / "ssh"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.join(ssh)} "$@"\n')
    wrapper.chmod(0o700)
    monkeypatch.setattr(SSHTransport, "executable", str(wrapper))
    transport = SSHTransport(ssh_transport.host, batch_mode=True, connect_timeout=5, timeout=10)
    # A master of its own, so the earlier tests' master cannot answer for this one.
    transport.control_path = str(tmp_path / "cm")
    try:
        assert await transport.run(show_agent) == ""
        assert not port_open()
        assert not marker.exists()
        assert await transport.run(show_agent) == ""
    finally:
        subprocess.run(
            [*ssh, "-S", transport.control_path, "-O", "exit", "--", ssh_transport.host],
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )


@pytest.fixture
def own_masters(ssh_transport: SSHTransport, tmp_path: Path) -> Iterator[SSHTransport]:
    """A transport with masters of its own, so closing them leaves those of other tests alone."""
    transport = SSHTransport(ssh_transport.host, batch_mode=True, connect_timeout=5, timeout=10)
    paths = [str(tmp_path / "cb"), str(tmp_path / "ci")]
    transport.control_path, transport.interactive_control_path = paths
    yield transport
    for path in paths:
        support.close_master(path, transport.host)


def _masters_running(transport: SSHTransport) -> list[bool]:
    """Whether the command master and the interactive master of a transport run."""
    return [
        subprocess.run(
            ["ssh", "-S", str(path), "-O", "check", "--", transport.host],
            capture_output=True,
            check=False,
            timeout=10,
        ).returncode
        == 0
        for path in (transport.control_path, transport.interactive_control_path)
    ]


async def test_close_ends_idle_masters(
    own_masters: SSHTransport,
) -> None:
    """Close ends idle masters and the transport stays usable."""
    transport = own_masters
    # The remote parent of a command is the sshd process that serves the master's connection.
    connection = (await transport.run("echo $PPID")).strip()
    await transport.interactive("true")
    assert _masters_running(transport) == [True, True]

    await transport.close()

    assert _masters_running(transport) == [False, False]
    await transport.close()

    async def ended() -> bool:
        output = await transport.run(f"kill -0 {connection} 2>/dev/null || echo gone")
        return output.strip() == "gone"

    await waiting.wait_until(ended, description="the closed connection ending on the host")


async def test_close_reports_unreachable_master(
    own_masters: SSHTransport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = own_masters
    await transport.run("true")
    broken = tmp_path / "ssh"
    broken.write_text('#!/bin/sh\nexec ssh -o NoSuchOption=yes "$@"\n')
    broken.chmod(0o700)

    with monkeypatch.context() as patched:
        patched.setattr(SSHTransport, "executable", str(broken))
        with pytest.raises(TransportError, match=r"(?i)nosuchoption"):
            await transport.close()

    assert _masters_running(transport) == [True, False]


async def test_close_lets_a_running_command_finish(
    own_masters: SSHTransport, ssh_transport: SSHTransport
) -> None:
    """Other transports and processes share the master, so closing must not cut them off."""
    transport = own_masters
    await transport.run("true")
    # The command runs until its marker is removed, over the other transport's connection.
    marker = f"/tmp/diavlos-test-{uuid.uuid4()}"
    command = (
        f"touch {marker}; i=0; "
        f"while [ -e {marker} ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done; printf finished"
    )

    async def started() -> bool:
        output = await ssh_transport.run(f"test -e {marker} && echo yes || true")
        return output.strip() == "yes"

    running = asyncio.create_task(transport.run(command))
    try:
        await waiting.wait_until(started, description="the command starting")

        await transport.close()

        assert _masters_running(transport)[0] is False
        assert not running.done()
    finally:
        await ssh_transport.run(f"rm -f {marker}")
    assert await asyncio.wait_for(running, 10) == "finished"


async def test_ssh_config_for_logins(
    ssh_transport: SSHTransport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ssh_config that starts a program in a terminal at each login leaves commands alone."""
    config = tmp_path / "ssh_config"
    config.write_text(
        "Host *\n    RemoteCommand echo login\n    RequestTTY force\n    Include ~/.ssh/config\n"
    )
    for program in ("ssh", "scp"):
        wrapper = tmp_path / program
        wrapper.write_text(f'#!/bin/sh\nexec {program} -F {shlex.quote(str(config))} "$@"\n')
        wrapper.chmod(0o700)
    monkeypatch.setattr(SSHTransport, "executable", str(tmp_path / "ssh"))
    monkeypatch.setattr(SSHTransport, "scp_executable", str(tmp_path / "scp"))
    transport = SSHTransport(ssh_transport.host, batch_mode=True, timeout=10, multiplex=False)

    assert await transport.run("echo out; echo err >&2") == "out\n"
    await transport.interactive("exit 0")
    remote = (await transport.run("mktemp")).strip()
    try:
        await transport.pull(remote, tmp_path / "got")
    finally:
        await transport.run(f"rm -f -- {shlex.quote(remote)}")
    assert (tmp_path / "got").exists()
