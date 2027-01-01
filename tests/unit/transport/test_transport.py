# SPDX-License-Identifier: Apache-2.0
import asyncio
import logging
import os
import shutil
import stat
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from diavlos import Command
from diavlos.exceptions import TransportError
from diavlos.transport import LocalTransport, SSHTransport, Transport
from diavlos.transport.releasing import releasing

# What every noninteractive ssh and scp call passes so the caller's ssh_config opens nothing.
NO_FORWARDING = [
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ForwardX11=no",
    "-o",
    "PermitLocalCommand=no",
]
# What they pass without multiplexing, so no master the caller's ssh_config names is used.
KEEP_ALIVE = ["-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
COMMAND_ONLY = ["-o", "RemoteCommand=none", "-o", "RequestTTY=no"]
UNSHARED = [*NO_FORWARDING, *COMMAND_ONLY, "-o", "ControlPath=none", *KEEP_ALIVE]


class DummyCommand(Command):
    """A dummy command for testing."""

    def render(self) -> str:
        return "echo 'hello'"


@patch("diavlos.transport.local_transport.run_process")
async def test_local_transport_run_command(mock_run) -> None:
    """Test LocalTransport.run with a Command object."""
    mock_run.return_value = MagicMock(stdout="hello\n")
    t = LocalTransport()
    res = await t.run(DummyCommand())
    assert res == "hello\n"
    mock_run.assert_called_once_with(
        "echo 'hello'",
        capture_output=True,
        check=True,
        group=True,
    )


@patch("diavlos.transport.local_transport.run_process")
async def test_local_transport_run_str(mock_run) -> None:
    """Test LocalTransport.run with a raw string."""
    mock_run.return_value = MagicMock(stdout="hello\n")
    t = LocalTransport()
    res = await t.run("echo 'hello'")
    assert res == "hello\n"
    mock_run.assert_called_once_with(
        "echo 'hello'",
        capture_output=True,
        check=True,
        group=True,
    )


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_transport_run_command(mock_run) -> None:
    """Test SSHTransport.run with a Command object."""
    mock_run.return_value = MagicMock(stdout="hello\n")
    t = SSHTransport(host="remote-host", multiplex=False)
    res = await t.run(DummyCommand())
    assert res == "hello\n"
    mock_run.assert_called_once_with(
        ["ssh", *UNSHARED, "--", "remote-host", "echo 'hello'"],
        capture_output=True,
        check=True,
        stdin=None,
        timeout=None,
        detach=False,
    )


def test_wait_slots_are_shared_like_the_connection() -> None:
    """The limit is for the sessions of one shared connection, whichever transport uses it."""
    first, second = SSHTransport("remote-host"), SSHTransport("remote-host")

    assert first.wait_slots is second.wait_slots
    assert first.wait_slots is not SSHTransport("other-host").wait_slots
    assert first.wait_slots is not SSHTransport("remote-host", address_family="inet").wait_slots
    assert first.wait_slots is not SSHTransport("remote-host", multiplex=False).wait_slots
    assert LocalTransport().wait_slots is not LocalTransport().wait_slots


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_transport_run_str(mock_run) -> None:
    """Test SSHTransport.run with a raw string."""
    mock_run.return_value = MagicMock(stdout="hello\n")
    t = SSHTransport(host="remote-host", multiplex=False)
    res = await t.run("echo 'hello'")
    assert res == "hello\n"
    mock_run.assert_called_once_with(
        ["ssh", *UNSHARED, "--", "remote-host", "echo 'hello'"],
        capture_output=True,
        check=True,
        stdin=None,
        timeout=None,
        detach=False,
    )


@patch("shutil.copy2")
async def test_local_transport_push_file(mock_copy) -> None:
    """Test LocalTransport.push for a file."""
    with patch("os.path.isdir", return_value=False):
        t = LocalTransport()
        await t.push("local.txt", "remote.txt")
        mock_copy.assert_called_once_with("local.txt", "remote.txt")


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_transport_push(mock_run) -> None:
    """Test SSHTransport.push."""
    t = SSHTransport(host="remote-host", multiplex=False)
    await t.push("local.txt", "/tmp/remote.txt")
    mock_run.assert_called_once_with(
        ["scp", "-s", *UNSHARED, "-r", "--", "./local.txt", "remote-host:/tmp/remote.txt"],
        check=True,
        stdin=None,
        timeout=None,
        detach=False,
    )


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_transport_pull(mock_run) -> None:
    """Test SSHTransport.pull."""
    t = SSHTransport(host="remote-host", multiplex=False)
    await t.pull("/tmp/remote.txt", "local.txt")
    mock_run.assert_called_once_with(
        ["scp", "-s", *UNSHARED, "-r", "--", "remote-host:/tmp/remote.txt", "./local.txt"],
        check=True,
        stdin=None,
        timeout=None,
        detach=False,
    )


@pytest.mark.parametrize(
    ("remote_path", "operand"),
    [
        ("/dst/y;touch /tmp/pwned;#", "/dst/y;touch /tmp/pwned;#"),
        ("/dst/a[1b]*?\\x", "/dst/a[1b]*?\\x"),
        ("/dst/~x", "/dst/~x"),
    ],
)
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_push_remote_path(mock_run: MagicMock, remote_path: str, operand: str) -> None:
    """SFTP mode reaches no remote shell and opens the target without globbing it."""
    await SSHTransport(host="remote-host", multiplex=False).push("local.txt", remote_path)

    assert mock_run.call_args.args[0] == [
        "scp",
        "-s",
        *UNSHARED,
        "-r",
        "--",
        "./local.txt",
        f"remote-host:{operand}",
    ]


@pytest.mark.parametrize(
    ("remote_path", "operand"),
    [
        ("/f;touch /tmp/pwned;#", "/f;touch /tmp/pwned;#"),
        ("/src/a[1b]", "/src/a\\[1b]"),
        ("/src/*?", "/src/\\*\\?"),
        ("/src/back\\slash", "/src/back\\\\slash"),
    ],
)
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_pull_remote_path(mock_run: MagicMock, remote_path: str, operand: str) -> None:
    """SFTP mode globs the source, so glob metacharacters are escaped."""
    await SSHTransport(host="remote-host", multiplex=False).pull(remote_path, "local.txt")

    assert mock_run.call_args.args[0] == [
        "scp",
        "-s",
        *UNSHARED,
        "-r",
        "--",
        f"remote-host:{operand}",
        "./local.txt",
    ]


@pytest.mark.parametrize("remote_path", ["", "~", "~/dst", "~user/dst"])
@pytest.mark.parametrize("method", ["push", "pull"])
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_rejects_home_paths(mock_run: MagicMock, method: str, remote_path: str) -> None:
    """These read as a home directory to scp, which a literal path cannot express."""
    transport = SSHTransport(host="remote-host", multiplex=False)

    if method == "push":
        call = transport.push("local.txt", remote_path)
    else:
        call = transport.pull(remote_path, "local.txt")
    with pytest.raises(ValueError, match="Remote path"):
        await call
    mock_run.assert_not_called()


@pytest.mark.parametrize("method", ["push", "pull"])
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_rejects_empty_local_path(mock_run: MagicMock, method: str) -> None:
    """`Path("")` is the working directory, which scp would copy as a whole."""
    transport = SSHTransport(host="remote-host", multiplex=False)
    paths = ("", "/dst") if method == "push" else ("/src", "")

    with pytest.raises(ValueError, match="Local path must be non-empty"):
        await getattr(transport, method)(*paths)
    mock_run.assert_not_called()


@pytest.mark.parametrize("method", ["run", "interactive"])
async def test_local_wraps_start_failure(method: str) -> None:
    """A command that is too long can't be started at all."""
    with pytest.raises(TransportError, match="Argument list too long"):
        await getattr(LocalTransport(), method)("true " + "x" * 2_000_000)


@pytest.mark.parametrize(
    ("local_path", "operand"),
    [
        ("report:v2.txt", "./report:v2.txt"),
        ("otherhost:secret.txt", "./otherhost:secret.txt"),
        ("[::1]:x", "./[::1]:x"),
        ("-oProxyCommand=x", "./-oProxyCommand=x"),
        (":lead", "./:lead"),
        ("/abs/a:b", "/abs/a:b"),
    ],
)
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_local_path(mock_run: MagicMock, local_path: str, operand: str) -> None:
    """A relative ``host:path`` reads to scp as remote, and a leading ``-`` as an option."""
    transport = SSHTransport(host="remote-host", multiplex=False)

    await transport.push(local_path, "/dst")
    await transport.pull("/src", local_path)

    assert [c.args[0] for c in mock_run.call_args_list] == [
        ["scp", "-s", *UNSHARED, "-r", "--", operand, "remote-host:/dst"],
        ["scp", "-s", *UNSHARED, "-r", "--", "remote-host:/src", operand],
    ]


@pytest.mark.parametrize(
    ("host", "prefix"),
    [
        ("remote-host", "remote-host"),
        ("user@remote-host", "user@remote-host"),
        ("2001:db8::5", "[2001:db8::5]"),
        ("fe80::1%eth0", "[fe80::1%eth0]"),
        ("user@2001:db8::5", "user@[2001:db8::5]"),
        ("a@b@::1", "a@b@[::1]"),
    ],
)
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_brackets_ipv6_for_scp(mock_run: MagicMock, host: str, prefix: str) -> None:
    """An scp ``host:path`` ends the host at its first colon unless it is bracketed."""
    transport = SSHTransport(host=host, multiplex=False)

    await transport.push("/src", "/dst")
    await transport.pull("/dst", "/src")

    assert [c.args[0][-2:] for c in mock_run.call_args_list] == [
        ["/src", f"{prefix}:/dst"],
        [f"{prefix}:/dst", "/src"],
    ]


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_batch_operations(mock_run: MagicMock) -> None:
    """Configured noninteractive operations use SSH options and outer timeouts."""
    mock_run.return_value = MagicMock(stdout="hello\n")
    transport = SSHTransport(
        host="remote-host",
        batch_mode=True,
        connect_timeout=5,
        timeout=10,
        multiplex=False,
    )

    assert await transport.run("printf hello") == "hello\n"
    await transport.push("local.txt", "/tmp/remote.txt")
    await transport.pull("/tmp/remote.txt", "local.txt")

    options = [*UNSHARED, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    assert mock_run.call_args_list == [
        call(
            ["ssh", *options, "--", "remote-host", "printf hello"],
            capture_output=True,
            check=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
            detach=True,
        ),
        call(
            ["scp", "-s", *options, "-r", "--", "./local.txt", "remote-host:/tmp/remote.txt"],
            check=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
            detach=True,
        ),
        call(
            ["scp", "-s", *options, "-r", "--", "remote-host:/tmp/remote.txt", "./local.txt"],
            check=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
            detach=True,
        ),
    ]


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_interactive_is_unchanged(
    mock_run: MagicMock,
) -> None:
    """Interactive SSH allocates a terminal and ignores the batch-mode and timeout settings."""
    transport = SSHTransport(
        host="remote-host",
        batch_mode=True,
        connect_timeout=5,
        timeout=10,
        multiplex=False,
    )

    await transport.interactive("sh")

    mock_run.assert_called_once_with(
        ["ssh", "-t", "-o", "RemoteCommand=none", "--", "remote-host", "sh"], check=True
    )


async def test_local_undecodable_output() -> None:
    output = await LocalTransport().run(r"printf 'a\377b'; printf '\377' >&2")

    assert output == "a\N{REPLACEMENT CHARACTER}b"


async def test_local_undecodable_stderr() -> None:
    """Local transport run reports a failure with undecodable stderr."""
    with pytest.raises(TransportError, match="a\N{REPLACEMENT CHARACTER}b"):
        await LocalTransport().run(r"printf 'a\377b' >&2; exit 1")


async def test_ssh_undecodable_output(tmp_path: Path) -> None:
    program = tmp_path / "ssh"
    program.write_text("#!/bin/sh\nprintf 'a\\377b'; printf '\\377' >&2\n")
    program.chmod(0o700)

    class FakeSSH(SSHTransport):
        executable = str(program)

    output = await FakeSSH("remote-host", multiplex=False).run("true")

    assert output == "a\N{REPLACEMENT CHARACTER}b"


async def test_ssh_interactive_missing_program(tmp_path: Path) -> None:
    """SSH transport interactive reports a missing program."""

    class MissingSSH(SSHTransport):
        executable = str(tmp_path / "ssh")

    with pytest.raises(TransportError):
        await MissingSSH("remote-host", multiplex=False).interactive("sh")


@pytest.mark.parametrize("method", ["run", "push", "pull"])
@pytest.mark.parametrize(
    "error",
    [subprocess.TimeoutExpired("ssh", 10), OSError("ssh missing")],
)
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_wraps_errors(
    mock_run: MagicMock,
    error: Exception,
    method: str,
) -> None:
    """Bounded transport failures use the package transport exception."""
    mock_run.side_effect = error
    transport = SSHTransport("remote-host", timeout=10, multiplex=False)

    if method == "run":
        call = transport.run("true")
    elif method == "push":
        call = transport.push("local", "remote")
    else:
        call = transport.pull("remote", "local")
    with pytest.raises(TransportError):
        await call


@pytest.mark.parametrize(
    "host",
    [
        "-oProxyCommand=bad",
        "--",
        "-test-host",
        "",
        "evil/host",
        "./host",
        "user@host/x",
        "a b",
        "a\tb",
        "host\n",
        "a\x00b",
        "a\x1bb",
    ],
)
def test_ssh_rejects_bad_hosts(host: str) -> None:
    """A host cannot read as an option, or as a local path as scp reads one with a '/'."""
    with pytest.raises(ValueError, match="SSH host"):
        SSHTransport(host)


@pytest.mark.parametrize(
    "host", ["remote-host", "user@remote-host", "::1", "user@[::1]", "fe80::1%eth0"]
)
def test_ssh_accepts_hosts(host: str) -> None:
    assert SSHTransport(host, multiplex=False).host == host


@pytest.mark.parametrize("method", ["run", "interactive"])
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_options_end_before_host(mock_run: MagicMock, method: str) -> None:
    """OpenSSH parses options after the host, so a command starting with '-' is one."""
    mock_run.return_value = MagicMock(stdout="")
    transport = SSHTransport("remote-host", multiplex=False)

    await getattr(transport, method)("-oProxyCommand=touch /tmp/pwned")

    argv = mock_run.call_args.args[0]
    assert argv[-3:] == ["--", "remote-host", "-oProxyCommand=touch /tmp/pwned"]


async def test_local_accepts_path_objects(tmp_path) -> None:
    """A caller holding a Path never has to call str() first."""
    source = tmp_path / "source.txt"
    source.write_text("payload", encoding="utf-8")
    destination = tmp_path / "destination.txt"

    await LocalTransport().push(source, str(destination))

    assert destination.read_text(encoding="utf-8") == "payload"


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_transport_accepts_path_objects(mock_run, tmp_path) -> None:
    """A local Path is normalized to a string before it reaches scp."""
    await SSHTransport(host="remote-host", multiplex=False).push(
        tmp_path / "source.txt", "/tmp/remote.txt"
    )

    mock_run.assert_called_once_with(
        [
            "scp",
            "-s",
            *UNSHARED,
            "-r",
            "--",
            str(tmp_path / "source.txt"),
            "remote-host:/tmp/remote.txt",
        ],
        check=True,
        stdin=None,
        timeout=None,
        detach=False,
    )


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_multiplexes_connections(mock_run, tmp_path, monkeypatch) -> None:
    """Commands and transfers share one master; interactive attaches share another.

    Neither ever joins the other's master.
    """
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    mock_run.return_value = MagicMock(stdout="")
    transport = SSHTransport(host="remote-host")

    directory = f"{tmp_path}/diavlos-ssh-{os.getuid()}"
    assert transport.control_path == f"{directory}/cb-%C"

    def options(control_path: str) -> list[str]:
        return [
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={control_path}",
            "-o",
            "ControlPersist=60",
        ]

    await transport.run("true")
    await transport.push("local.txt", "/tmp/remote.txt")
    await transport.pull("/tmp/remote.txt", "local.txt")
    await transport.interactive("sh")

    batch = [*NO_FORWARDING, *COMMAND_ONLY, *options(f"{directory}/cb-%C"), *KEEP_ALIVE]
    commands = [call_args.args[0] for call_args in mock_run.call_args_list]
    assert commands == [
        ["ssh", *batch, "--", "remote-host", "true"],
        ["scp", "-s", *batch, "-r", "--", "./local.txt", "remote-host:/tmp/remote.txt"],
        ["scp", "-s", *batch, "-r", "--", "remote-host:/tmp/remote.txt", "./local.txt"],
        [
            "ssh",
            "-t",
            "-o",
            "RemoteCommand=none",
            *options(f"{directory}/ci-%C"),
            "--",
            "remote-host",
            "sh",
        ],
    ]


@pytest.mark.parametrize(("address_family", "tag"), [("inet", "4"), ("inet6", "6")])
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_address_family(
    mock_run: MagicMock, address_family, tag: str, tmp_path: Path, monkeypatch
) -> None:
    """Every call asks for the family, and shares no master that could use another one."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    mock_run.return_value = MagicMock(stdout="", stderr="", returncode=0)
    transport = SSHTransport("remote-host", address_family=address_family)

    await transport.run("true")
    await transport.push("local.txt", "/tmp/remote.txt")
    await transport.pull("/tmp/remote.txt", "local.txt")
    await transport.interactive("sh")
    await transport.close()

    commands = [call_args.args[0] for call_args in mock_run.call_args_list]
    assert all(f"AddressFamily={address_family}" in command for command in commands[:4])
    directory = f"{tmp_path}/diavlos-ssh-{os.getuid()}"
    batch, interactive = f"{directory}/cb{tag}-%C", f"{directory}/ci{tag}-%C"
    assert all(f"ControlPath={batch}" in command for command in commands[:3])
    assert f"ControlPath={interactive}" in commands[3]
    assert [command[command.index("-S") + 1] for command in commands[4:]] == [batch, interactive]


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_address_family_unmultiplexed(
    mock_run: MagicMock,
) -> None:
    """SSH transport address family applies without multiplexing."""
    mock_run.return_value = MagicMock(stdout="")
    transport = SSHTransport("remote-host", address_family="inet", multiplex=False)

    await transport.run("true")
    await transport.interactive("sh")

    family = ["-o", "AddressFamily=inet"]
    assert [call_args.args[0] for call_args in mock_run.call_args_list] == [
        ["ssh", *UNSHARED, *family, "--", "remote-host", "true"],
        [
            "ssh",
            "-t",
            "-o",
            "RemoteCommand=none",
            "-o",
            "ControlPath=none",
            *family,
            "--",
            "remote-host",
            "sh",
        ],
    ]


def test_ssh_rejects_address_family() -> None:
    with pytest.raises(ValueError, match="address family"):
        SSHTransport("remote-host", address_family="ipv4")


def test_ssh_private_control_directory(tmp_path, monkeypatch) -> None:
    """The control-socket directory is created user-only."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    SSHTransport(host="remote-host")

    directory = tmp_path / f"diavlos-ssh-{os.getuid()}"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_ssh_control_directory_with_long_path(monkeypatch) -> None:
    """The temporary directory of a macOS user leaves too few characters for a socket."""
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr("tempfile.gettempdir", lambda: "/var/folders/xx/" + "y" * 30 + "/T")

    control_path = SSHTransport(host="remote-host", address_family="inet").control_path

    assert control_path is not None
    assert Path(control_path).parent == Path(f"/tmp/diavlos-ssh-{os.getuid()}")
    # ssh appends 17 characters while it makes the socket, and `%C` stands for 40.
    assert len(control_path) - len("%C") + 40 + 17 < 104


def test_ssh_control_directory_is_made_again(tmp_path, monkeypatch) -> None:
    """The cleaning of `/tmp` can remove it, and ssh fails without it."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    directory = tmp_path / f"diavlos-ssh-{os.getuid()}"
    transport = SSHTransport(host="remote-host")
    directory.rmdir()

    shared = transport._ssh_options()

    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert f"ControlPath={transport.control_path}" in shared
    directory.chmod(0o755)  # as if another user had made it
    assert transport._ssh_options() == UNSHARED


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_close_checks_control_directory(mock_run, tmp_path, monkeypatch) -> None:
    """Another user can make a deleted directory again, with a socket that never answers."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    transport = SSHTransport(host="remote-host")
    directory = tmp_path / f"diavlos-ssh-{os.getuid()}"

    directory.chmod(0o755)  # as if another user had made it
    await transport.close()
    directory.rmdir()
    await transport.close()

    mock_run.assert_not_called()
    assert not directory.exists()


def test_ssh_exposed_control_directory(tmp_path, monkeypatch, caplog) -> None:
    """A control directory others can reach is never used to share a connection."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    exposed = tmp_path / f"diavlos-ssh-{os.getuid()}"
    exposed.mkdir(mode=0o755)

    transport = SSHTransport(host="remote-host")

    assert transport.control_path is None
    assert transport._ssh_options() == UNSHARED
    assert caplog.record_tuples == [
        (
            "diavlos.transport.ssh_transport",
            logging.WARNING,
            f"SSH control directory {exposed} is not a private directory of this user",
        )
    ]


def test_ssh_missing_control_directory(tmp_path, monkeypatch, caplog) -> None:
    """A control directory that cannot be made leaves a transport that still works."""
    (tmp_path / "file").touch()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "file"))

    assert SSHTransport(host="remote-host").control_path is None

    directory = tmp_path / "file" / f"diavlos-ssh-{os.getuid()}"
    [record] = caplog.records
    assert (record.name, record.levelno) == ("diavlos.transport.ssh_transport", logging.WARNING)
    assert record.getMessage().startswith(f"SSH control directory {directory} is unusable: ")


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_multiplex_disabled(mock_run, tmp_path, monkeypatch) -> None:
    """A caller can opt out of connection sharing."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    mock_run.return_value = MagicMock(stdout="")

    transport = SSHTransport(host="remote-host", multiplex=False)
    await transport.run("true")

    assert transport.control_path is None
    assert not (tmp_path / f"diavlos-ssh-{os.getuid()}").exists()
    mock_run.assert_called_once()
    assert mock_run.call_args.args[0] == ["ssh", *UNSHARED, "--", "remote-host", "true"]


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_close_stops_masters(mock_run: MagicMock) -> None:
    mock_run.return_value = MagicMock(returncode=0, stderr="")
    transport = SSHTransport("remote-host", timeout=10)

    await transport.close()

    assert [call.args[0] for call in mock_run.call_args_list] == [
        ["ssh", "-o", "LogLevel=ERROR", "-S", path, "-O", "stop", "--", "remote-host"]
        for path in (transport.control_path, transport.interactive_control_path)
    ]
    assert all(call.kwargs["timeout"] == 10 for call in mock_run.call_args_list)


@pytest.mark.parametrize("reason", ["No such file or directory", "Connection refused"])
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_close_without_masters(mock_run: MagicMock, reason: str) -> None:
    """SSH transport close accepts masters that are not running."""
    stderr = f"Control socket connect(/run/cb-0): {reason}\r\n"
    mock_run.return_value = MagicMock(returncode=255, stderr=stderr)

    await SSHTransport("remote-host").close()


@pytest.mark.parametrize(
    "stderr",
    [
        "Control socket connect(/run/cb-0): Permission denied\n",
        "config: line 1: Bad configuration option: nosuchoption\n",
        "config: No such file or directory\n",
        "",
    ],
)
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_close_reports_running_master(mock_run: MagicMock, stderr: str) -> None:
    """SSH transport close reports a master that may still run."""
    mock_run.return_value = MagicMock(returncode=255, stderr=stderr)

    with pytest.raises(TransportError) as raised:
        await SSHTransport("remote-host").close()

    assert stderr.strip() in str(raised.value)
    # The first failure does not keep the second master from being asked.
    assert mock_run.call_count == 2


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("ssh", 10), OSError("ssh missing")])
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_close_wraps_errors(mock_run: MagicMock, error: Exception) -> None:
    mock_run.side_effect = error

    with pytest.raises(TransportError):
        await SSHTransport("remote-host", timeout=10).close()


@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_close_without_multiplexing(mock_run: MagicMock) -> None:
    """SSH transport close does nothing without multiplexing."""
    await SSHTransport("remote-host", multiplex=False).close()

    mock_run.assert_not_called()


@pytest.mark.parametrize("destination", ["a/sub/x", "a/x", "link/x"])
@pytest.mark.parametrize("operation", ["push", "pull"])
async def test_local_copy_into_itself(tmp_path: Path, operation: str, destination: str) -> None:
    """Copying the output of the copy again would never end."""
    (tmp_path / "a" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to("a")
    copy = getattr(LocalTransport(), operation)

    with pytest.raises(TransportError, match="is inside"):
        await copy(str(tmp_path / "a"), str(tmp_path / destination))

    assert not (tmp_path / "a" / "x").exists()
    assert not list((tmp_path / "a" / "sub").iterdir())
    await copy(str(tmp_path / "a"), str(tmp_path / "ab"))
    assert (tmp_path / "ab" / "sub").is_dir()


async def test_cancelled_local_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled local copy stops after the file in progress."""
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.mkdir()
    for name in ("a", "b", "c"):
        (source / name).write_text(name)
    started, release = threading.Event(), threading.Event()
    copy2 = shutil.copy2

    def slow_copy(src: str, dst: str) -> object:
        started.set()
        release.wait(10)
        return copy2(src, dst)

    monkeypatch.setattr(shutil, "copy2", slow_copy)
    copying = asyncio.create_task(LocalTransport().push(source, str(destination)))
    assert await asyncio.to_thread(started.wait, 10)

    # Nothing can stop the file in progress, so impatience must not leave it to write on.
    for _ in range(3):
        copying.cancel()
        await asyncio.sleep(0.05)
    assert not copying.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await copying
    assert len(list(destination.iterdir())) == 1


@pytest.mark.parametrize(
    ("options", "while_releasing", "otherwise"),
    [
        ({}, 67, None),
        ({"timeout": 5}, 5, 5),
        ({"cleanup_timeout": 9}, 16, None),
        ({"cleanup_timeout": None}, None, None),
    ],
)
@patch("diavlos.transport.ssh_transport.run_process")
async def test_cleanup_timeout_is_for_releases(
    mock_run, options, while_releasing, otherwise
) -> None:
    """Only a command that releases something gets the cleanup timeout."""
    mock_run.return_value = MagicMock(stdout="")
    transport = SSHTransport("remote-host", multiplex=False, **options)

    async def release() -> None:
        # An inner release does not shorten the outer one, and a task it starts is part of it.
        await asyncio.create_task(releasing(transport.run("true")))

    await releasing(release(), 7)
    await transport.run("true")

    limits = [call_args.kwargs["timeout"] for call_args in mock_run.call_args_list]
    assert limits == [while_releasing, otherwise]


@pytest.mark.parametrize("method", ["run", "interactive"])
@pytest.mark.parametrize(("command", "code"), [("exit 3", 3), ("exit 255", 255), ("kill $$", None)])
async def test_local_exit_code(method: str, command: str, code: int | None) -> None:
    with pytest.raises(TransportError) as error:
        await getattr(LocalTransport(), method)(command)

    assert error.value.exit_code == code


@pytest.mark.parametrize("method", ["run", "interactive"])
@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (subprocess.CalledProcessError(3, "ssh", stderr=""), 3),
        (subprocess.CalledProcessError(255, "ssh", stderr=""), None),
        (subprocess.CalledProcessError(-9, "ssh", stderr=""), None),
        (OSError("no ssh"), None),
    ],
)
@patch("diavlos.transport.ssh_transport.run_process")
async def test_ssh_exit_code(
    mock_run: MagicMock, method: str, failure: Exception, code: int | None
) -> None:
    """For a failed connection, ssh exits with 255, so that isn't the command's exit code."""
    mock_run.side_effect = failure

    with pytest.raises(TransportError) as error:
        await getattr(SSHTransport("remote-host", multiplex=False), method)("true")

    assert error.value.exit_code == code


async def test_any_transport_can_be_closed() -> None:
    transport: Transport = LocalTransport()

    await transport.close()

    assert await transport.run("printf ok") == "ok"


@patch("diavlos.transport.ssh_transport.run_process")
async def test_failure_without_a_message(run_process: MagicMock) -> None:
    """The error gives a reason if ssh prints none, as when a shared connection breaks."""
    run_process.side_effect = subprocess.CalledProcessError(255, ["ssh"], "", "")

    with pytest.raises(TransportError, match="failed: exit status 255 without a message") as error:
        await SSHTransport("remote-host").run("true")

    assert error.value.exit_code is None


@pytest.mark.parametrize(
    ("status", "message", "expected"),
    [
        (255, "ssh: connect to host remote-host port 22: Connection refused", True),
        (255, "", True),
        (255, "user@remote-host: Permission denied (publickey).", False),
        (255, "Host key verification failed.", False),
        (1, "", False),
    ],
)
@patch("diavlos.transport.ssh_transport.run_process")
async def test_failures_that_may_recover(
    run_process: MagicMock, status: int, message: str, *, expected: bool
) -> None:
    """A rejected login fails again, and a failed command isn't a failed connection."""
    run_process.side_effect = subprocess.CalledProcessError(status, ["ssh"], "", message)
    transport = SSHTransport("remote-host")

    with pytest.raises(TransportError) as error:
        await transport.run("true")

    assert transport.may_recover(error.value) is expected
