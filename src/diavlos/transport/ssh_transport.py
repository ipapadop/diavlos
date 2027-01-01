# SPDX-License-Identifier: Apache-2.0
"""The transport that runs commands on a remote host over SSH."""

import asyncio
import logging
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Sequence
from functools import cached_property, partial
from pathlib import Path
from typing import ClassVar, Literal
from weakref import WeakValueDictionary

from diavlos.command import Command
from diavlos.concurrency import call_in_thread
from diavlos.exceptions import TransportError
from diavlos.symlinks import refuse_links_out

from .process import exit_code_of, run_process
from .releasing import release_time_limit
from .transport import MOST_WAITS, Transport

logger = logging.getLogger(__name__)

_wait_slots: WeakValueDictionary[tuple[str, str], asyncio.Semaphore] = WeakValueDictionary()
"""The slots of each shared connection of this process, by control path and host."""

_MAX_SOCKET_PATH = 103
"""The longest path of a Unix socket on macOS, in bytes. Linux allows four more."""

_SOCKET_NAME_LENGTH = 65
"""The most bytes that follow the directory of a control socket.

They are the separator, `rfwd-<handle>-<port>` with a UUID as the handle, and the 17 characters that
ssh appends while it makes the socket. The name with `%C`, which stands for 40, is shorter."""


def control_directory_name() -> str:
    """Return the name of this user's SSH control-socket directory.

    The directory's parent is an absolute `XDG_RUNTIME_DIR`, the temporary directory, or `/tmp`,
    so it depends on the environment. The name doesn't, so a process with another
    environment can still recognize a recorded control socket as one Diavlos made.

    Returns:
        The directory name, which embeds the user ID.
    """
    return f"diavlos-ssh-{os.getuid()}"


def control_directory() -> Path | None:
    """Return a private directory for SSH control sockets, or `None` if none is safe.

    A control socket grants whoever can reach it the master connection's access, so a
    path that isn't a directory owned by, and accessible only to, this user is refused with
    a logged warning. Without a directory, an `SSHTransport` opens a connection for each
    command, and a session can't start port forwards that need a tunnel.

    Returns:
        The control-socket directory, or `None` if it can't be made or isn't private.
    """
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    # A relative or unnormalized base would name sockets a later process refuses to close.
    if runtime_dir and Path(runtime_dir).is_absolute():
        base = runtime_dir
    else:
        base = tempfile.gettempdir()
        longest = len(os.fsencode(Path(base, control_directory_name()))) + _SOCKET_NAME_LENGTH
        if longest > _MAX_SOCKET_PATH:
            # As on macOS. The checks below make a shared parent safe.
            base = "/tmp"  # noqa: S108
    directory = Path(os.path.normpath(base)) / control_directory_name()
    return directory if make_private(directory) else None


def make_private(directory: Path) -> bool:
    """Make a control-socket directory if it is absent, and check that only this user can reach it.

    Args:
        directory: The directory.

    Returns:
        `True` if it is private; `False`, after a logged warning, otherwise.
    """
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("SSH control directory %s is unusable: %s", directory, exc)
        return False
    return is_private(directory)


def is_private(directory: Path) -> bool:
    """Check that only this user can reach a control-socket directory.

    A host can delete the directory from `/tmp`, and another user can then make it again. So check
    it before each connection to a socket in it.

    Args:
        directory: The directory.

    Returns:
        `True` if it is private; `False` if it is absent or, after a logged warning, if it isn't
        private.
    """
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("SSH control directory %s is unusable: %s", directory, exc)
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        logger.warning(
            "SSH control directory %s is not a private directory of this user", directory
        )
        return False
    return True


NO_FORWARDING_OPTIONS: tuple[str, ...] = (
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ForwardX11=no",
    "-o",
    "PermitLocalCommand=no",
)
"""ssh options that keep the caller's ssh_config from forwarding anything or running a command.

They drop its `LocalForward`, `RemoteForward`, `DynamicForward`, and `Tunnel`, any `-L` or `-R`
given with them, agent and X11 forwarding, and `LocalCommand`.
"""

_NO_REMOTE_COMMAND = ("-o", "RemoteCommand=none")
"""ssh options that drop the `RemoteCommand` of the caller's ssh_config.

ssh refuses to run a command next to it."""

_ADDRESS_FAMILY_TAGS = {None: "", "inet": "4", "inet6": "6"}
"""What marks the control sockets of each address family, because `%C` doesn't depend on it."""

_GLOB_ESCAPES = str.maketrans({character: f"\\{character}" for character in r"\*?["})
_MAX_COMMAND_EXIT_CODE = 254
"""The highest exit code that ssh passes on; it exits with 255 for failures of its own too."""

_REJECTED = re.compile(
    r"Permission denied \(|Too many authentication failures|Host key verification failed"
)
"""What ssh prints if a login or a host key is rejected. More attempts can lead to a ban."""

_NO_MASTER = re.compile(
    r"^Control socket connect\(.*\): (No such file or directory|Connection refused)\s*$",
    re.MULTILINE,
)


def _remote_operand(path: str, *, globbed: bool) -> str:
    """Render a remote path so scp's SFTP mode takes it literally.

    SFTP mode globs a remote source but not a remote target. It reads an empty path or a
    leading `~` as a home directory, so those are rejected rather than silently given that
    meaning.

    Args:
        path: The remote path.
        globbed: `True` if scp globs this operand, as it does a source; `False` otherwise.

    Returns:
        The path, glob-escaped if globbed.

    Raises:
        ValueError: If the path is empty or starts with `~`.
    """
    if not path or path.startswith("~"):
        msg = f"Remote path must be non-empty and not start with '~': {path!r}"
        raise ValueError(msg)
    return path.translate(_GLOB_ESCAPES) if globbed else path


def binding_address(address: str) -> str:
    """Return an address as it must appear in a colon-separated SSH argument.

    An `ssh -L` or `-R` binding and an scp `host:path` operand separate their fields with
    colons, so an IPv6 address is bracketed.

    Args:
        address: A host name or IP address.

    Returns:
        The address, bracketed if it is an unbracketed IPv6 address.
    """
    return f"[{address}]" if ":" in address and not address.startswith("[") else address


def operand_host(host: str) -> str:
    """Return a `[user@]host` string as it must appear before the `:` of a `host:path` operand.

    scp and sshfs end the host at its first `:` unless the address is in brackets, so an
    IPv6 address is bracketed, as in `user@[2001:db8::5]`. ssh takes the address without
    brackets.

    Args:
        host: The host string, such as `user@address`.

    Returns:
        The host, with an IPv6 address bracketed.
    """
    user, at, address = host.rpartition("@")
    return f"{user}{at}{binding_address(address)}"


def validate_host(host: str) -> None:
    """Check that ssh and scp read a host string as the destination host.

    A host starting with `-` reads as an option. scp reads an operand with a `/` before
    its first `:` as a local path, so a push to such a host copies locally. Whitespace and
    control characters are no part of a host name. `user@host` and IPv6 addresses pass.

    Args:
        host: The host string, such as `user@address`.

    Raises:
        ValueError: If ssh or scp could read the host as something else.
    """
    if not host or host.startswith("-") or "/" in host or " " in host or not host.isprintable():
        msg = (
            "SSH host must be non-empty, must not start with '-', and must not contain '/', "
            f"whitespace, or control characters: {host!r}"
        )
        raise ValueError(msg)


def ssh_argv(executable: str, options: Sequence[str], host: str, *operands: str) -> list[str]:
    """Build an ssh command line that ends its options before the host.

    ssh keeps parsing options after the host, so without `--` a remote command starting
    with `-`, such as `-oProxyCommand=...`, would configure the local ssh.

    Args:
        executable: The ssh program.
        options: The options for ssh.
        host: The destination host.
        *operands: The remote command, if any.

    Returns:
        The argument list.
    """
    return [executable, *options, "--", host, *operands]


def _local_operand(path: str | os.PathLike[str]) -> str:
    """Render a local path so scp reads it as a local file.

    scp reads a relative path with a `:` before its first `/` as `host:path`, and one
    starting with `-` as an option, so a relative path gets a `./` prefix. An absolute
    path starts with `/` and is already local.

    Args:
        path: The local path.

    Returns:
        The path, prefixed with `./` if relative.

    Raises:
        ValueError: If the path is empty, which `Path` would read as the working directory.
    """
    if not os.fspath(path):
        msg = "Local path must be non-empty"
        raise ValueError(msg)
    local = Path(path)
    return str(local) if local.is_absolute() else f"./{local}"


class SSHTransport(Transport):
    """Transport for executing commands over SSH.

    Connections are multiplexed by default: the first call opens a master connection that
    later calls, including concurrent ones and those from a later process, reuse instead of
    repeating the TCP and authentication handshake.

    Noninteractive calls forward nothing the caller's ssh_config sets, while `interactive()`
    applies all of it except a `RemoteCommand`, so the two use separate masters. A master
    forwards a client's agent or X11 display only if its own options allow it, and keeps the port
    forwardings any client adds, so sharing one would either deny an interactive attach the
    agent or give later commands its forwardings.

    Attributes:
        executable: The ssh program for commands and interactive sessions. Port forwards read it
            from `SSHTransport` itself, so assign it there, not in a subclass, to repoint them too.
            scp starts its own ssh program and doesn't use this one.
        scp_executable: The scp program used for file transfers.
    """

    executable: ClassVar[str] = "ssh"
    scp_executable: ClassVar[str] = "scp"
    _CONTROL_PERSIST_SECONDS: ClassVar[int] = 60
    _ALIVE_INTERVAL_SECONDS: ClassVar[int] = 15
    _ALIVE_COUNT: ClassVar[int] = 3
    """Unanswered requests, one for each interval, after which ssh ends a connection."""

    def __init__(
        self,
        host: str,
        *,
        batch_mode: bool = False,
        connect_timeout: int | None = None,
        timeout: float | None = None,
        cleanup_timeout: float | None = 60,
        multiplex: bool = True,
        address_family: Literal["inet", "inet6"] | None = None,
    ) -> None:
        """Initialize the SSH transport.

        Args:
            host: The SSH host, such as `user@host`.
            batch_mode: If `True`, noninteractive operations disable prompts and stdin, and run in a
                session of their own, so that Ctrl-C at a terminal reaches them only as the
                cancellation of the call that waits for them.
            connect_timeout: The SSH connection timeout in seconds for noninteractive operations. If
                `None`, ssh applies its own.
            timeout: The time limit in seconds for each noninteractive subprocess, including the
                command or transfer it runs. If `None`, only `cleanup_timeout` limits any.
            cleanup_timeout: The time limit in seconds for each command that releases something a
                session owns, if `timeout` is `None`. A command that waits for a runtime or its
                processes to stop gets the stop timeout of the session on top. If `None`, a release
                can wait forever for a host that stopped answering.
            multiplex: If `True`, calls share master connections, one for noninteractive operations
                and one for `interactive()`. Disabled automatically when no private control-socket
                directory is available.
            address_family: `"inet"` to connect over IPv4 only, or `"inet6"` over IPv6 only. Calls
                with a family share master connections only with each other. If `None`, the caller's
                ssh_config decides. Port forwards and the Docker SDK connection don't use it.

        Raises:
            ValueError: If ssh or scp could read the host as an option or a local path, or if the
                address family is unknown.
        """
        validate_host(host)
        if address_family not in _ADDRESS_FAMILY_TAGS:
            msg = f"SSH address family must be 'inet', 'inet6', or None: {address_family!r}"
            raise ValueError(msg)
        self.host = host
        self.batch_mode = batch_mode
        self.connect_timeout = connect_timeout
        self.timeout = timeout
        self.cleanup_timeout = cleanup_timeout
        self.address_family = address_family
        tag = _ADDRESS_FAMILY_TAGS[address_family]
        directory = control_directory() if multiplex else None
        self.control_path = str(directory / f"cb{tag}-%C") if directory is not None else None
        self.interactive_control_path = (
            str(directory / f"ci{tag}-%C") if directory is not None else None
        )

    async def run(self, command: str | Command) -> str:
        """Run a command over SSH and return its output.

        Args:
            command: The command to run.

        Returns:
            The standard output of the command.

        Raises:
            TransportError: If ssh can't be started, the connection or command fails, or its time
                limit expires.
        """
        try:
            result = await run_process(
                ssh_argv(self.executable, self._ssh_options(), self.host, self._resolve(command)),
                capture_output=True,
                check=True,
                stdin=subprocess.DEVNULL if self.batch_mode else None,
                timeout=self.call_time_limit(),
                detach=self.batch_mode,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            detail = str(exc)
            if isinstance(exc, subprocess.CalledProcessError):
                # ssh prints nothing if a shared connection breaks.
                detail = exc.stderr.strip() or f"exit status {exc.returncode} without a message"
            msg = f"SSH command failed: {detail}"
            exit_code = exit_code_of(exc, maximum=_MAX_COMMAND_EXIT_CODE)
            raise TransportError(msg, exit_code=exit_code) from exc
        else:
            return result.stdout

    async def interactive(self, command: str | Command) -> None:
        """Run a command interactively over SSH.

        Args:
            command: The command to run.

        Raises:
            TransportError: If ssh can't be started, the connection fails, or the command exits with
                a nonzero status.
        """
        options = self._multiplex_options(self.interactive_control_path)
        if not options and self.address_family is not None:
            # A master that the caller's ssh_config names could use another address family.
            options = ["-o", "ControlPath=none"]
        try:
            await run_process(
                ssh_argv(
                    self.executable,
                    ["-t", *_NO_REMOTE_COMMAND, *options, *self._address_family_options()],
                    self.host,
                    self._resolve(command),
                ),
                check=True,
            )
        except (subprocess.CalledProcessError, OSError) as e:
            msg = f"Interactive SSH session failed: {e}"
            exit_code = exit_code_of(e, maximum=_MAX_COMMAND_EXIT_CODE)
            raise TransportError(msg, exit_code=exit_code) from e

    async def push(self, local_path: str | os.PathLike[str], remote_path: str) -> None:
        """Push a file or directory via scp.

        Args:
            local_path: The local source path, taken literally.
            remote_path: The remote destination path, taken literally.

        Raises:
            ValueError: If a path is empty, or the remote path starts with `~`.
            TransportError: If the transfer fails, `timeout` expires, or a symlink in the directory
                leads out of it.
        """
        source, destination = _local_operand(local_path), self._remote(remote_path, globbed=False)
        # scp follows every symlink, and has no option not to.
        await call_in_thread(partial(refuse_links_out, local_path))
        await self._transfer(source, destination, "push")

    async def pull(self, remote_path: str, local_path: str | os.PathLike[str]) -> None:
        """Pull a file or directory via scp.

        Args:
            remote_path: The remote source path, taken literally.
            local_path: The local destination path, taken literally.

        Raises:
            ValueError: If a path is empty, or the remote path starts with `~`.
            TransportError: If the transfer fails or `timeout` expires.
        """
        await self._transfer(
            self._remote(remote_path, globbed=True), _local_operand(local_path), "pull"
        )

    @cached_property
    def wait_slots(self) -> asyncio.Semaphore:
        """The calls that may wait on the host at once, for all transports that share a connection.

        Other processes that share it aren't counted.
        """
        slots = asyncio.Semaphore(MOST_WAITS)
        if self.control_path is None:
            return slots
        return _wait_slots.setdefault((self.control_path, self.host), slots)

    def call_time_limit(self) -> float | None:
        """Return the time limit in seconds for a command or transfer started now."""
        return (
            self.timeout if self.timeout is not None else release_time_limit(self.cleanup_timeout)
        )

    def may_recover(self, failure: TransportError) -> bool:
        """Return whether a failed call could succeed soon; see `Transport.may_recover()`.

        Args:
            failure: The failure.

        Returns:
            `False` also if the login or the host key was rejected.
        """
        cause = failure.__cause__
        rejected = isinstance(cause, subprocess.CalledProcessError) and _REJECTED.search(
            cause.stderr or ""
        )
        return super().may_recover(failure) and not rejected

    async def close(self) -> None:
        """Stop sharing this host's master connections, which end once idle.

        An idle master ends at once instead of 60 seconds after its last call. Every transport and
        process of this user that reaches the host the same way shares the masters, so a command,
        transfer, or attach still running on one finishes first. So does a connection through a
        port that the caller's ssh_config forwards: until it ends, the interactive master keeps
        its forwarded agent and ports, and a second `close()` no longer reaches it.

        A later call opens a new master. Port forwards of a session have masters of their own,
        which stay open. A master that isn't running is no error, and nothing happens if
        multiplexing is off.

        A master isn't found, and ends after its 60 seconds, if the ssh_config sets the host
        name, port, user, or jump host in a `Match` block that depends on the remote command or
        session type.

        Raises:
            TransportError: If a master may still take calls, because ssh couldn't be started,
                failed, or didn't answer within `timeout`. Both masters are asked first.
        """
        if self.control_path is None or self.interactive_control_path is None:
            return
        try:
            await self._stop_master(self.control_path)
        finally:
            await self._stop_master(self.interactive_control_path)

    async def _stop_master(self, control_path: str) -> None:
        """Ask one master to take no more calls and end once idle.

        `-O exit` would instead cut off the calls that are running. ssh reads the caller's
        ssh_config here, because `%C` in the path depends on the host name, port, and user that
        it sets. `LogLevel` overrides one that would hide why ssh failed.

        Nothing is asked if the directory of the socket is gone or isn't private any more. No later
        call uses a master there, and one that still runs ends once idle.

        Args:
            control_path: The master's control socket.

        Raises:
            TransportError: If the master may still take calls.
        """
        if not is_private(Path(control_path).parent):
            return
        options = ["-o", "LogLevel=ERROR", "-S", control_path, "-O", "stop"]
        try:
            result = await run_process(
                ssh_argv(self.executable, options, self.host),
                capture_output=True,
                check=False,
                stdin=subprocess.DEVNULL,
                timeout=self.timeout,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            msg = f"Could not close an SSH master connection: {exc}"
            raise TransportError(msg) from exc
        # ssh exits with 255 for every failure; only these mean that no master listens.
        if result.returncode != 0 and not _NO_MASTER.search(result.stderr):
            msg = f"Could not close an SSH master connection: {result.stderr.strip()}"
            raise TransportError(msg)

    def _multiplex_options(self, control_path: str | None) -> list[str]:
        """Build the options that share the master at a control path.

        The directory of the socket is made and checked each time. A host can delete it from `/tmp`
        if it is empty for some days. ssh would then fail, or use a socket that another user put
        there.

        Args:
            control_path: The master's control socket, or `None` if multiplexing is off.

        Returns:
            The SSH `-o` option arguments, empty when multiplexing is off or the directory of the
            socket isn't private any more.
        """
        if control_path is None or not make_private(Path(control_path).parent):
            return []
        return [
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={control_path}",
            "-o",
            f"ControlPersist={self._CONTROL_PERSIST_SECONDS}",
        ]

    def _address_family_options(self) -> list[str]:
        """Return the options that limit a connection to the address family, if one is set."""
        if self.address_family is None:
            return []
        return ["-o", f"AddressFamily={self.address_family}"]

    def _ssh_options(self) -> list[str]:
        """Build command-line options shared by noninteractive SSH and SCP calls.

        ssh asks a silent server for a sign of life, so that a call ends when the connection
        is dead. A command that runs without output isn't affected.

        scp already sets the forwarding options itself; it gets them here only so that ssh
        and scp options are built in one place. scp also puts `ControlMaster=no` before these
        options, so it can join the master but never opens it. Without multiplexing,
        `ControlPath=none` keeps a call from joining or opening a master that the caller's
        ssh_config names, because the call would share the forwardings of that master.

        Returns:
            The SSH `-o` option arguments.
        """
        options = [
            *NO_FORWARDING_OPTIONS,
            *_NO_REMOTE_COMMAND,
            # A terminal would mix the two output streams, and change the line ends.
            "-o",
            "RequestTTY=no",
            *(self._multiplex_options(self.control_path) or ("-o", "ControlPath=none")),
            "-o",
            f"ServerAliveInterval={self._ALIVE_INTERVAL_SECONDS}",
            "-o",
            f"ServerAliveCountMax={self._ALIVE_COUNT}",
            *self._address_family_options(),
        ]
        if self.batch_mode:
            options.extend(("-o", "BatchMode=yes"))
        if self.connect_timeout is not None:
            options.extend(("-o", f"ConnectTimeout={self.connect_timeout}"))
        return options

    def _remote(self, path: str, *, globbed: bool) -> str:
        """Render this host and a remote path as an scp `host:path` operand.

        Args:
            path: The remote path.
            globbed: `True` if scp globs this operand, as it does a source; `False` otherwise.

        Returns:
            The scp operand.
        """
        return f"{operand_host(self.host)}:{_remote_operand(path, globbed=globbed)}"

    async def _transfer(self, source: str, destination: str, operation: str) -> None:
        """Run an SCP transfer over SFTP and translate subprocess failures.

        `-s` forces the SFTP protocol, which reaches no remote shell. The legacy protocol,
        the default before OpenSSH 9.0, runs the remote path through the login shell. `--`
        ends the options, so no operand reads as one.

        Args:
            source: The SCP source path.
            destination: The SCP destination path.
            operation: The operation name used in error messages.

        Raises:
            TransportError: If the transfer fails or `timeout` expires.
        """
        try:
            await run_process(
                [self.scp_executable, "-s", *self._ssh_options(), "-r", "--", source, destination],
                check=True,
                stdin=subprocess.DEVNULL if self.batch_mode else None,
                timeout=self.call_time_limit(),
                detach=self.batch_mode,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            msg = f"Failed to {operation} files via SCP: {exc}"
            raise TransportError(msg) from exc
