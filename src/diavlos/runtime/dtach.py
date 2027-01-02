# SPDX-License-Identifier: Apache-2.0
"""The dtach runtime: a detached process and the private directory holding its files.

Every path a dtach session uses is derived from its session root, which its handle names: a
directory inside the root, holding the dtach socket, the FIFO the shell reads commands from, and
optionally a log of its output. No two sessions share a path, so releasing one record never
touches another session. Release refuses a record that names any other socket.
"""

import os
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from diavlos.command import Command, enter_directory
from diavlos.exceptions import SessionSetupError, SessionStateError
from diavlos.host_fallbacks import IS_MACOS, catches_interrupt_command, timeout_fallback
from diavlos.mount.models import ResolvedMount
from diavlos.private_directory import owned_root_command, private_directory_command
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import OwnedResource, ResourceState
from diavlos.registry.schema import validate_stop_timeout
from diavlos.session_root import DTACH_DIRECTORY, recorded_session_root
from diavlos.session_type import SessionType
from diavlos.tools import Feature, ToolStatus
from diavlos.transport import Transport

from .process_sessions import with_session_variable
from .runtime import TIMED_OUT_PATTERN, Runtime, RuntimeStatus

_SKIP_REST = '[ -z "${BASH_SOURCE-}" ] || [ 1 -eq x ] 2>/dev/null'
"""What bash runs before each command after an interrupt. It fails with 2 inside a script."""

_INTERRUPT = (
    '[ -z "${diavlos_running-}" ] || { [ -n "${BASH_VERSION-}" ] || return 130; '
    f"diavlos_running=stop; shopt -s extdebug; trap {shlex.quote(_SKIP_REST)} DEBUG; }}"
)

INTERRUPT_TRAP = f" trap {shlex.quote(_INTERRUPT)} INT"
"""The line that lets `DtachRuntime.interrupt()` end a command without ending the shell.

The shell of a dtach session reads a pipe, so by default it ends on `SIGINT`. The trap acts only
while `diavlos_running` is set, which it is for an `exec_cmd()` command. Elsewhere, a `return` would
end a zsh.

A `return` leaves only the innermost function or script, and the caller of that goes on. In bash,
the trap therefore makes a `DEBUG` trap fail with 2, which under `extdebug` returns from each level
in turn. `_INTERRUPT_RESET` ends that. Other shells have no such means, so they only `return`.
"""

_INTERRUPT_RESET = (
    ' [ "${diavlos_running-}" != stop ] || { trap - DEBUG; shopt -u extdebug; }; diavlos_running='
)
"""The line that follows each `exec_cmd()` command, and undoes what `INTERRUPT_TRAP` did."""


def interruptible(line: str) -> str:
    """Render the lines that run one command so that an interrupt ends only the command.

    The trap is set again each time, because an earlier command can have changed it.

    Args:
        line: The shell line that runs the command.

    Returns:
        The shell lines.
    """
    return f"{INTERRUPT_TRAP}\n diavlos_running=1\n{line}\n{_INTERRUPT_RESET}"


_ENDED_MARK = "ended"
"""The name of the file, beside the socket, that marks that the shell of the session has ended."""

_OUTLIVE_SHELL = "trap : INT TERM"
"""What keeps a shell alive on a signal that ends the shell of the session, which it waits for."""


@dataclass(frozen=True, slots=True)
class DtachPaths:
    """The files one dtach session runs on.

    Attributes:
        socket: The dtach socket.
        fifo: The FIFO the session's shell reads commands from.
        ended: The file that marks that the shell has ended, which exists only then.
        log: The file the session appends its output to, or `None` if it keeps no log.
    """

    socket: str
    fifo: str
    ended: str
    log: str | None = None


@dataclass(frozen=True, slots=True)
class DtachStartCommand(Command):
    """Command to start a dtach session whose shell reads commands from a FIFO.

    Attributes:
        socket: The path the dtach socket uses.
        fifo: The path of the FIFO the shell reads commands from.
        shell: The shell the dtach process runs.
        log: The file that all output is also appended to, or `None` for no log. `tee` still sends
            the output to an attached terminal, but the shell's stdout and stderr are then a pipe,
            not a tty.
        executable: The dtach program, taken from `DtachRuntime` when not given.
        ended: The file to make when the shell ends, or `None` for none. The shell then runs in a
            subshell that outlives it.
        workspace: The directory to enter before dtach starts, or `None` to start it where the
            command runs. The command fails if the directory can't be entered.
        owner: The handle that the environment of the session names, or `None` for none.
    """

    socket: str
    fifo: str
    shell: str = "/bin/bash"
    log: str | None = None
    executable: str = field(default_factory=lambda: DtachRuntime.executable)
    ended: str | None = None
    workspace: str | None = None
    owner: str | None = None

    def render(self) -> str:
        """Render the dtach command, with the FIFO piped into the shell.

        The dtach process can outlive the shell, so the subshell around the shell marks its end. A
        Ctrl+C on the terminal, or a `kill 0` in a command, signals every process of the group. The
        traps let the subshell live until the mark, and the outer shell too, because the terminal
        closes with it. They don't apply to the shell of the session.

        Returns:
            The dtach shell command string.
        """
        lines = f"echo {shlex.quote(INTERRUPT_TRAP)}; exec tail -f {shlex.quote(self.fifo)}"
        shell = shlex.quote(self.shell)
        if self.ended is not None:
            shell = f"( {_OUTLIVE_SHELL}; {shell}; : >| {shlex.quote(self.ended)} )"
        inner_command = f"{{ {lines}; }} | {shell}"
        if self.ended is not None:
            inner_command = f"{_OUTLIVE_SHELL}; {inner_command}"
        if self.log is not None:
            inner_command = f"{inner_command} 2>&1 | tee -a {shlex.quote(self.log)}"
        start = shlex.join([self.executable, "-n", self.socket, self.shell, "-c", inner_command])
        start = with_session_variable(start, self.owner)
        if self.workspace is None:
            return start
        return f"{enter_directory(self.workspace)} && {start}"


STOP_TIMEOUT_SECONDS = 2
"""Default seconds a dtach process has to exit on `SIGTERM` before it is sent `SIGKILL`."""


MAX_SESSION_ROOT_PARENT_BYTES = 37
"""Longest parent that leaves room for `/diavlos-session-<uuid>/dtach/socket` in the 103 bytes that
macOS allows for the path of a socket. Linux allows 107, but one limit is simpler."""


class DtachRuntime(Runtime):
    """Runtime that starts, inspects, and releases one session's dtach process and directory.

    The files are in `<session root>/dtach`, made by `private_directory_command` in the
    session root, which must be a directory of the session user with mode 0700. Only the
    process is recorded, by its socket. The directory needs no state of its own, because it
    is derived from the session root and removed idempotently once the process is gone.
    """

    session_type = SessionType.DTACH
    locator_key = "socket"
    label = "dtach runtime"
    features = frozenset({Feature.ATTACH, Feature.CAPTURE, Feature.JOBS, Feature.INTERRUPT})
    executable = "dtach"
    _stop_polls = 20
    """Waits of `_stop_poll_seconds` that a process gets after `SIGKILL` to exit."""
    _stop_poll_seconds = 0.1
    _present_sentinel = "__DIAVLOS_DTACH_PRESENT__"
    _absent_sentinel = "__DIAVLOS_DTACH_ABSENT__"

    def __init__(
        self,
        transport: Transport,
        registry: SessionRegistry,
        *,
        workspace: str,
        shell: str = "/bin/bash",
        host: str | None = None,
        keep_log: bool = False,
        stop_timeout: int = STOP_TIMEOUT_SECONDS,
        session_root_parent: str | None = None,
        enter_workspace: bool = False,
    ) -> None:
        """Initialize the dtach runtime for one session.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            workspace: The working directory recorded for the session.
            shell: The shell the dtach process runs.
            host: The host string, such as `user@address`, or `None` for the local machine.
            keep_log: `True` if the session appends its output to a log in its directory; `False`
                otherwise.
            stop_timeout: The number of seconds the process has to exit on `SIGTERM` before it is
                sent `SIGKILL`, recorded so that every later release uses them.
            session_root_parent: The directory that holds the session root, or `None` for
                `/tmp`.
            enter_workspace: `True` if the shell starts in `workspace`; `False` otherwise. It isn't
                recorded, because only the creation needs it.

        Raises:
            ValueError: If `stop_timeout` isn't a whole number of seconds, zero or more, or
                `session_root_parent` isn't a usable absolute path or is too long for the socket.
        """
        self.stop_timeout = validate_stop_timeout(stop_timeout)
        super().__init__(transport, registry, session_root_parent=session_root_parent)
        self.validate_parent_length(self.session_root_parent)
        self.workspace = workspace
        self.shell = shell
        self.host = host
        self.keep_log = keep_log
        self.enter_workspace = enter_workspace
        self._handle_id: str | None = None

    @classmethod
    def validate_parent_length(cls, parent: str | None) -> None:
        """Reject a parent directory of the session root that makes the socket path too long.

        Args:
            parent: The normalized directory, or `None` for `/tmp`.

        Raises:
            ValueError: If it is too long.
        """
        if parent is not None and len(os.fsencode(parent)) > MAX_SESSION_ROOT_PARENT_BYTES:
            msg = (
                "session_root_parent is too long for the socket of a dtach session, which allows "
                f"{MAX_SESSION_ROOT_PARENT_BYTES} bytes: {parent!r}"
            )
            raise ValueError(msg)

    @classmethod
    def check_command(cls) -> str:
        """Return the shell snippet that checks dtach and its helpers on a host.

        Returns:
            The snippet.
        """
        return cls._tool_snippet("--version", "/bin/bash")

    @classmethod
    def read_check(cls, output: str) -> ToolStatus:
        """Read the output of the snippet from `check_command`.

        Args:
            output: The output of the snippet.

        Returns:
            The status of dtach.
        """
        return cls._tool_status(output, None)

    @property
    def locator(self) -> str:
        """The dtach socket this creation intends to own, once `plan` has named the handle.

        Returns:
            The socket path.

        Raises:
            SessionStateError: If no handle has been planned yet.
        """
        return self.paths.socket

    @property
    def paths(self) -> DtachPaths:
        """The files this creation uses, once `plan` has named the handle.

        Returns:
            The derived socket, FIFO, and log paths.

        Raises:
            SessionStateError: If no handle has been planned yet.
        """
        if self._handle_id is None:
            msg = "A dtach session's paths are derived from its handle, which is not planned yet"
            raise SessionStateError(msg)
        return self.session_paths(self.session_root(self._handle_id), keep_log=self.keep_log)

    @classmethod
    def session_directory(cls, root: PurePosixPath) -> PurePosixPath:
        """Return the private directory that holds one session's files.

        Args:
            root: The session root.

        Returns:
            `<session root>/dtach`.
        """
        return root / DTACH_DIRECTORY

    @classmethod
    def session_paths(cls, root: PurePosixPath, *, keep_log: bool) -> DtachPaths:
        """Return the files of the session with this root.

        Args:
            root: The session root.
            keep_log: `True` if the session keeps a log; `False` otherwise.

        Returns:
            The paths, all inside `session_directory(root)`.
        """
        directory = cls.session_directory(root)
        log = str(directory / "log") if keep_log else None
        ended = str(directory / _ENDED_MARK)
        return DtachPaths(str(directory / "socket"), str(directory / "fifo"), ended, log)

    def plan(self, handle_id: str) -> dict[str, Any]:
        """Return the provisional record for a new dtach session.

        Args:
            handle_id: The preallocated session handle.

        Returns:
            The session data naming the process this creation owns, by its socket.
        """
        self._handle_id = handle_id
        return {
            "handle_id": handle_id,
            "host": self.host,
            "workspace": self.workspace,
            "keep_log": self.keep_log,
            "stop_timeout": self.stop_timeout,
            "runtime": OwnedResource(self.locator, ResourceState.PLANNED).to_dict(self.locator_key),
        }

    async def acquire(
        self,
        handle_id: str,
        mounts: Sequence[ResolvedMount],
    ) -> str:
        """Create the directory, FIFO, and log, then start dtach.

        The directory must not exist yet and is created private, so nothing else can be at
        the FIFO or log path; both are also created owner-only.

        Args:
            handle_id: The owning session handle, already recorded as acquiring.
            mounts: The mounts already prepared for this session; dtach binds nothing.

        Returns:
            The dtach socket path.
        """
        root = self.session_root(handle_id)
        paths = self.session_paths(root, keep_log=self.keep_log)
        setup_command = (
            f"{private_directory_command(self.session_directory(root))} "
            f"&& mkfifo -m 600 -- {shlex.quote(paths.fifo)}"
        )
        if paths.log is not None:
            setup_command = f"{setup_command} && : > {shlex.quote(paths.log)}"
        await self.transport.run(setup_command)
        await self.transport.run(
            DtachStartCommand(
                paths.socket,
                paths.fifo,
                self.shell,
                paths.log,
                self.executable,
                ended=paths.ended,
                workspace=self.workspace if self.enter_workspace else None,
                owner=handle_id,
            )
        )
        leaders = self._leaders_command(self._process_pattern(paths.socket))
        await self._see_terminal(leaders, handle_id)
        return paths.socket

    @classmethod
    def recorded_locator(cls, data: dict[str, Any]) -> str:
        """Return the socket path derived from the session root in session data.

        Args:
            data: The session data from the registry record.

        Returns:
            The socket in the session root, whatever the record says about the runtime.

        Raises:
            SessionSetupError: If the data names no session root of its handle.
        """
        root = recorded_session_root(data, data["handle_id"])
        return cls.session_paths(root, keep_log=False).socket

    @classmethod
    async def kill(
        cls, connection: Transport, locator: str, *, stop_timeout: int | None = None
    ) -> None:
        """Kill the dtach process owning one socket, and wait until it has exited.

        The process is sent `SIGTERM`, then `SIGKILL` if it is still running after
        `stop_timeout` elapsed seconds. The call returns only once no process matches.

        The wait is up to `stop_timeout` plus `_stop_polls` sleeps of
        `_stop_poll_seconds`, about four seconds by default. The probes and signals add to
        it, each bounded to `_runtime_timeout_seconds`. A transport timeout must allow for
        the total.

        The call waits only for the process `probe` matches, the dtach master. The shell
        and jobs it started exit when its terminal closes, or not at all if they ignore
        `SIGHUP`. `kill_process_sessions` kills those.

        Args:
            connection: The transport reaching the destination host.
            locator: The path to the dtach socket.
            stop_timeout: The number of seconds the process has to exit on `SIGTERM`; `None` for
                `STOP_TIMEOUT_SECONDS`.

        Raises:
            TransportError: If the process is still running `_stop_polls` waits after `SIGKILL`, or
                a signal or probe fails.
        """
        await connection.run(
            cls._kill_command(
                locator, STOP_TIMEOUT_SECONDS if stop_timeout is None else stop_timeout
            )
        )

    @classmethod
    async def _find_process_sessions(cls, data: dict[str, Any], transport: Transport) -> list[int]:
        """Return the ID of the POSIX session that dtach started for its shell.

        dtach runs its child on a new terminal, so the child leads a session whose ID is the
        child's process ID.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Returns:
            The session ID; empty if the dtach process is gone.
        """
        return await cls._leaders(transport, cls._process_pattern(cls.recorded_locator(data)))

    @classmethod
    async def _leaders(cls, transport: Transport, pattern: str) -> list[int]:
        """Return the child of each dtach process whose command line matches a pattern.

        Args:
            transport: The transport reaching the destination host.
            pattern: The extended regular expression.

        Returns:
            The process IDs.
        """
        output = await transport.run(cls._leaders_command(pattern))
        return [int(pid) for pid in output.split()]

    @classmethod
    def _leaders_command(cls, pattern: str) -> str:
        """Render the command that prints what `_leaders` returns.

        Args:
            pattern: The extended regular expression.

        Returns:
            The shell command.
        """
        processes = cls.own_processes_command(pattern)
        return (
            f"{timeout_fallback(cls.timeout_executable)}"
            f"dtach_pids=$( {processes} ); dtach_rc=$?; "  # `$((` would start arithmetic
            'if [ "$dtach_rc" -eq 1 ]; then exit 0; fi; '
            'if [ "$dtach_rc" -ne 0 ]; then exit "$dtach_rc"; fi; '
            f"{cls._define_children()}"
            'for dtach_pid in $dtach_pids; do dtach_children "$dtach_pid"; dtach_rc=$?; '
            'if [ "$dtach_rc" -gt 1 ]; then exit "$dtach_rc"; fi; done'
        )

    @classmethod
    def attach_command(cls, socket: str) -> str:
        """Render attaching a terminal to the session, so that its program draws the screen again.

        dtach keeps no screen. It sends Ctrl+L on an attach, but only to a program that reads single
        keys, and a terminal of the same size as the last one causes no `SIGWINCH`. The command
        therefore first gives the terminal of the session another height, which the attach corrects.
        The `winch` method of dtach isn't enough: `htop` and the prompt of bash ignore the signal if
        the size is the same.

        Args:
            socket: The path to the dtach socket.

        Returns:
            The shell command. It attaches also if the height can't be changed.
        """
        resize = (
            f"leaders=$( {cls._leaders_command(cls._process_pattern(socket))} )\n"
            "size=$(stty size) || exit\n"
            "for leader in $leaders; do\n"
            '  tty=/dev/$(ps -o tty= -p "$leader" | tr -d " ")\n'
            '  [ ! -c "$tty" ] || stty rows "$((${size% *} + 1))" <"$tty"\n'
            "done"
        )
        return (
            f"sh -c {shlex.quote(resize)} 2>/dev/null; "
            f"exec {shlex.quote(cls.executable)} -a {shlex.quote(socket)}"
        )

    @classmethod
    async def interrupt(cls, data: dict[str, Any], transport: Transport) -> None:
        """Send `SIGINT` to the session's shell and to the processes that it started.

        The shell is the grandchild of the leader of the POSIX session, below the subshell that
        `DtachStartCommand` renders, and catches the signal. One that doesn't would end, and with it
        the session, so nothing is signalled then. The shell gets the signal first: if its command
        ended before that, it would go on with the next one. A background process of the shell
        ignores the signal.

        Without that subshell, as in a session of an earlier version, the grandchild is a program of
        the command, and the shell would run the rest of it. Nothing is signalled then either.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Raises:
            TransportError: If the processes can't be inspected.
        """
        # Bit 1 is SIGINT.
        from_proc = 'grep -qs "^SigCgt:.*[2367abef]$" "/proc/$shell/status"'
        catches = catches_interrupt_command('"$shell"', with_proc=from_proc)
        pattern = f"{cls._process_pattern(cls.recorded_locator(data))}.*>[|] .*/{_ENDED_MARK}"
        for leader in await cls._leaders(transport, pattern):
            script = (
                f"{timeout_fallback(cls.timeout_executable)}{cls._define_children()}\n"
                f"for shell in $(dtach_children $(dtach_children {leader})); do\n"
                f"  {{ {catches}; }} || continue\n"
                "  found=$shell next=$shell\n"
                '  while [ -n "$next" ]; do\n'
                "    next=$(dtach_children $next)\n"
                '    found="$found $next"\n'
                "  done\n"
                '  for pid in $found; do kill -s INT "$pid" 2>/dev/null; done\n'
                "done\n"
                ":"
            )
            await transport.run(f"sh -c {shlex.quote(script)}")

    @classmethod
    def _define_children(cls) -> str:
        """Render defining `dtach_children`, which prints the children of some processes.

        Its arguments are their IDs. Put `timeout_fallback` before it in the same
        shell.
        """
        pgrep = cls._bounded(cls.pgrep_executable)
        # On macOS, `pgrep` leaves out the shell that Diavlos itself runs in without `-a`. On
        # Linux, `-a` prints command lines.
        return (
            f"dtach_all=; ! {IS_MACOS} || dtach_all=-a; "
            f'dtach_children() {{ {pgrep} $dtach_all -P "$(echo $* | tr " " ,)"; }}; '
        )

    @classmethod
    async def release(
        cls,
        transport: Transport,
        registry: SessionRegistry,
        handle_id: str,
        data: dict[str, Any],
    ) -> None:
        """Kill the session's dtach process, then remove its directory.

        Both are found from the session root. A record naming any other socket is refused
        before anything runs. The directory is removed only once the process is confirmed
        gone, so a failed kill, or a process that outlives `SIGKILL`, leaves the directory in
        place for a retry. Every release removes the directory again, because removing one
        that is gone does nothing. A process still recorded as planned has no directory, so
        none is removed. The session root is removed later, with the session.

        Args:
            transport: The transport used to reach the runtime.
            registry: The registry holding the session record.
            handle_id: The owning session handle.
            data: The session data from the registry record.

        Raises:
            SessionSetupError: If the recorded ownership metadata is malformed or names a
                socket other than the one in the session root, or the recorded stop timeout is
                invalid.
            TransportError: If the process can't be probed or killed, or the directory can't be
                removed.
        """
        root = recorded_session_root(data, handle_id)
        socket = cls.session_paths(root, keep_log=False).socket
        process = cls._recorded_runtime(data)
        if process.locator != socket:
            msg = (
                f"Recorded dtach socket {process.locator!r} is not {socket!r}, the path "
                f"derived from the session root of {handle_id!r}"
            )
            raise SessionSetupError(msg)
        await super().release(transport, registry, handle_id, data)
        # A planned process means creation stopped before it made the dtach directory.
        if process.state is not ResourceState.PLANNED:
            await transport.run(cls._remove_root_command(root))

    @classmethod
    async def probe(cls, connection: Transport, locator: str) -> RuntimeStatus:
        """Inspect the dtach process and its shell through bounded positive sentinels.

        Args:
            connection: The transport reaching the destination host.
            locator: The path to the dtach socket.

        Returns:
            `RuntimeStatus.PRESENT` if the dtach process runs and its shell hasn't ended;
            `RuntimeStatus.ABSENT` otherwise.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        ended = shlex.quote(str(PurePosixPath(locator).with_name(_ENDED_MARK)))
        return await cls._inspect(connection, locator, f"[ ! -e {ended} ]")

    @classmethod
    async def needs_kill(cls, connection: Transport, locator: str) -> bool:
        """Return whether the dtach process runs, which can outlive its shell.

        Args:
            connection: The transport reaching the destination host.
            locator: The path to the dtach socket.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        return await cls._inspect(connection, locator) is RuntimeStatus.PRESENT

    @classmethod
    async def root_in_use(cls, transport: Transport, root: PurePosixPath) -> PurePosixPath | None:
        """Return the path by which a dtach process knows a session root.

        `probe` and `kill` find the process by the exact path that it was started with. That path
        can lead to the root through a symlink, so that a search finds the root by another one.

        Args:
            transport: The transport reaching the destination host.
            root: The session root, by any path.

        Returns:
            The path, or `None` if no dtach process of this user names a root of this handle.

        Raises:
            TransportError: If the processes can't be listed.
        """
        used = rf"/(.*/)?{re.escape(root.name)}"
        socket = f"/{DTACH_DIRECTORY}/socket"
        processes = cls.own_processes_command(cls._socket_pattern(used + socket))
        output = await transport.run(
            f"{timeout_fallback(cls.timeout_executable)}"
            f"dtach_pids=$( {processes} ); dtach_rc=$?; "
            'if [ "$dtach_rc" -gt 1 ]; then exit "$dtach_rc"; fi; '
            'for dtach_pid in $dtach_pids; do ps -ww -o args= -p "$dtach_pid" || true; done'
        )
        found = re.search(rf" -n ({used}){socket}(\s|$)", output)
        return PurePosixPath(found[1]) if found is not None else None

    @classmethod
    async def _inspect(
        cls, connection: Transport, locator: str, condition: str | None = None
    ) -> RuntimeStatus:
        """Look for the dtach process, if a condition holds.

        Args:
            connection: The transport reaching the destination host.
            locator: The path to the dtach socket.
            condition: A shell condition that fails with 1, or `None`.

        Returns:
            `RuntimeStatus.PRESENT` if the condition holds and the process runs;
            `RuntimeStatus.ABSENT` otherwise.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        present_command = cls._present_command(locator)
        if condition is not None:
            present_command = f"{condition} && {present_command}"
        present = cls._print_status(RuntimeStatus.PRESENT)
        absent = cls._print_status(RuntimeStatus.ABSENT)
        command = (
            f"if {present_command}; then {present}; else dtach_status=$?; "
            f'if [ "$dtach_status" -eq 1 ]; then {absent}; '
            'else exit "$dtach_status"; fi; fi'
        )
        return cls._read_status(await connection.run(command), locator)

    @classmethod
    def _remove_root_command(cls, root: PurePosixPath) -> str:
        """Build a command that removes the session's directory and the files Diavlos made.

        The command removes only the socket, FIFO, log, and the mark of an ended shell, then the
        directory with `rmdir`. It never descends into a mount made below the directory, because
        `rmdir` fails instead. The session root is left for the session to remove. A root that is
        absent, or that isn't a directory of this user, is left alone, because nothing of
        this session is in it. Another user can own the root if they re-created the name
        after an earlier release.

        Args:
            root: The session root.

        Returns:
            The shell command, which succeeds when nothing of the session is left.
        """
        directory = cls.session_directory(root)
        quoted_directory = shlex.quote(str(directory))
        files = " ".join(
            shlex.quote(str(directory / name)) for name in ("socket", "fifo", "log", _ENDED_MARK)
        )
        return owned_root_command(
            root,
            f"rm -f -- {files} && "
            f"{{ [ ! -d {quoted_directory} ] || rmdir -- {quoted_directory}; }}",
        )

    @classmethod
    def _kill_command(cls, socket_path: str, stop_timeout: int = STOP_TIMEOUT_SECONDS) -> str:
        """Build a command that kills the dtach process for a socket and waits for it to exit.

        `timeout_executable` bounds every probe. The command sends `SIGTERM`, then
        probes the process every `_stop_poll_seconds`. It sends `SIGKILL` once `stop_timeout`
        seconds have elapsed, and fails if the process is still running `_stop_polls` waits
        later. A signal that matches no process isn't an error, because the process may
        exit on its own. A signal or probe that fails is an error.

        Args:
            socket_path: The path to the dtach socket.
            stop_timeout: The number of seconds the process has to exit on `SIGTERM` before
                `SIGKILL`.

        Returns:
            The shell command, which succeeds only once no process matches.
        """
        pattern = cls._process_pattern(socket_path)
        survived = shlex.quote(f"dtach process for {socket_path} survived SIGKILL")
        report = f'printf "%s\\n" {survived} >&2'
        grace: list[str] = []
        if stop_timeout:
            wait = "; ".join(
                [
                    "while :; do " + cls._present_command(socket_path),
                    'dtach_rc=$?; if [ "$dtach_rc" -eq 1 ]; then exit 0; fi',
                    # Keep a probe's timeout distinct from the grace deadline's status.
                    f'case "$dtach_rc" in {TIMED_OUT_PATTERN} exit 125;; esac',
                    'if [ "$dtach_rc" -ne 0 ]; then exit "$dtach_rc"; fi',
                    f"sleep {cls._stop_poll_seconds}; done",
                ]
            )
            grace = [
                (
                    f"{timeout_fallback(cls.timeout_executable)}"
                    f"{shlex.quote(cls.timeout_executable)} {stop_timeout} "
                    f"sh -c {shlex.quote(wait)}"
                ),
                'dtach_rc=$?; if [ "$dtach_rc" -eq 0 ]; then exit 0; fi',
                f'case "$dtach_rc" in {TIMED_OUT_PATTERN} ;; (*) exit "$dtach_rc";; esac',
            ]
        return "; ".join(
            [
                cls.signal_command(pattern, "TERM"),
                *grace,
                cls.signal_command(pattern, "KILL"),
                "dtach_polls=0; while :; do " + cls._present_command(socket_path),
                'dtach_rc=$?; if [ "$dtach_rc" -eq 1 ]; then exit 0; fi',
                'if [ "$dtach_rc" -ne 0 ]; then exit "$dtach_rc"; fi',
                f'if [ "$dtach_polls" -ge {cls._stop_polls} ]; then {report}; exit 1; fi',
                f"dtach_polls=$((dtach_polls + 1)); sleep {cls._stop_poll_seconds}; done",
            ]
        )

    @classmethod
    def _present_command(cls, socket_path: str) -> str:
        """Build a bounded probe for the dtach process serving a socket.

        Args:
            socket_path: The path to the dtach socket.

        Returns:
            A command that exits 0 if the process runs, 1 if it doesn't, and any other status if the
            probe failed.
        """
        pattern = cls._process_pattern(socket_path)
        return f"{cls.own_processes_command(pattern)} >/dev/null 2>&1"

    @classmethod
    def _process_pattern(cls, socket_path: str) -> str:
        """Build the pattern matching the dtach process that owns one socket.

        The pattern follows the configured executable's name, so pointing the runtime at
        `/opt/bin/dtach` still finds the process it started. Its first character is
        bracketed, which keeps the pattern from matching the `pgrep` carrying it.

        Args:
            socket_path: The path to the dtach socket.

        Returns:
            The extended regular expression matching that process.
        """
        return cls._socket_pattern(re.escape(socket_path))

    @classmethod
    def _socket_pattern(cls, socket: str) -> str:
        """Build what `_process_pattern` describes, from a pattern for the path of the socket."""
        name = PurePosixPath(cls.executable).name
        bracketed = f"[{re.escape(name[:1])}]{re.escape(name[1:])}"
        return rf"(^|/){bracketed} -n {socket}([[:space:]]|$)"
