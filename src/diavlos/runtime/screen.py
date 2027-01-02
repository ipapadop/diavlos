# SPDX-License-Identifier: Apache-2.0
"""The GNU Screen runtime: one detached screen session per Diavlos session.

Screen resolves `-S` names by prefix, so a command aimed at one session can reach another with a
longer name. Each session therefore runs in its own private `SCREENDIR` below the session root, so
the only socket in that directory belongs to this session.
"""

import os
import posixpath
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from diavlos.command import Command, enter_directory
from diavlos.exceptions import SessionNameError, SessionSetupError
from diavlos.mount.models import ResolvedMount
from diavlos.private_directory import owned_root_command, private_directory_command
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.registry.schema import validate_handle_id
from diavlos.session_root import SCREEN_DIRECTORY, session_root_path
from diavlos.session_type import SessionType
from diavlos.tools import Feature, ToolStatus
from diavlos.transport import Transport

from .named_runtime import NamedRuntime
from .process_sessions import with_session_variable
from .runtime import RuntimeStatus, seconds_for_each

# Screen `stuff` interprets backslash escapes and expands `^` control sequences and `$`. Escape
# them so the shell receives the text verbatim.
_STUFF_ESCAPE = str.maketrans({"\\": r"\\", "$": r"\$", "^": r"\^"})

STUFF_CHUNK = 720
"""The most bytes of escaped text that one `stuff` types.

Screen has a buffer of 768 bytes for the command, and types nothing if it doesn't fit. Screen types
one `stuff` at once, so a line that fits can't mix with a line from another process. The lines of
`exec_cmd()` and of jobs fit, also with the longest handle.
"""

_NOT_FOUND = 3
"""Exit status of a lookup that doesn't find the screen process."""

# The socket is `<SCREENDIR>/<pid>.<name>`, and a socket address holds 107 bytes on Linux. A
# SCREENDIR below `/tmp` takes 64 and a process ID up to 7. Screen truncates or fails on a longer
# path, and can leave a process that no command reaches, while `screen -dm` still exits 0.
MAX_SESSION_NAME_BYTES = 34


def escape_stuff(text: str) -> str:
    """Escape text for a screen `stuff` command.

    Args:
        text: The literal text to send.

    Returns:
        The escaped text, safe to pass to `stuff`.
    """
    return text.translate(_STUFF_ESCAPE)


def stuff_chunks(text: str, size: int = STUFF_CHUNK) -> list[str]:
    """Escape text for `stuff`, and split it into chunks that screen accepts.

    Args:
        text: The literal text to send.
        size: The most bytes of a chunk.

    Returns:
        The escaped chunks, in order. No character or escape sequence is split.
    """
    chunks: list[str] = []
    chunk = ""
    used = 0
    for character in text:
        escaped = escape_stuff(character)
        length = len(os.fsencode(escaped))
        if used + length > size:
            chunks.append(chunk)
            chunk = ""
            used = 0
        chunk += escaped
        used += length
    return [*chunks, chunk]


def screen_command(
    screen_dir: str, session_name: str, *args: str, executable: str = "screen"
) -> str:
    """Render a screen command scoped to one private SCREENDIR and session name.

    Args:
        screen_dir: The private SCREENDIR holding the session's socket.
        session_name: The screen session name.
        *args: The screen arguments after the session selector.
        executable: The screen program.

    Returns:
        The shell command string.
    """
    return " ".join(
        [
            f"SCREENDIR={shlex.quote(screen_dir)}",
            shlex.quote(executable),
            "-S",
            shlex.quote(session_name),
            *map(shlex.quote, args),
        ]
    )


def _shell_file(screen_dir: str) -> str:
    """Return the quoted path of the file in which the session's shell records itself.

    The file holds the process ID of the shell, the number of its window, and the process ID of
    screen.

    Args:
        screen_dir: The private SCREENDIR of the session.
    """
    return shlex.quote(f"{screen_dir}/shell")


def _read_shell_command(screen_dir: str) -> str:
    """Render setting `screen_shell`, `screen_window`, and `screen_pid` from `_shell_file`.

    Without the file, the IDs are empty and the window is 0.

    Args:
        screen_dir: The private SCREENDIR of the session.
    """
    recorded = _shell_file(screen_dir)
    return (
        "screen_shell=; screen_window=0; screen_pid=; "
        f"[ ! -s {recorded} ] || read -r screen_shell screen_window screen_pid < {recorded}"
    )


def select_session_command(screen_dir: str, session_name: str) -> str:
    """Render setting `screen_session` to what selects the session, also after a rename.

    The socket is `<process ID of screen>.<name>`, and screen takes the start of it. A user can
    change only the name.

    Args:
        screen_dir: The private SCREENDIR of the session.
        session_name: The recorded name, for a session that hasn't recorded its process ID.

    Returns:
        The shell command, which also sets what `_read_shell_command` sets.
    """
    return (
        f"{_read_shell_command(screen_dir)}; screen_session=${{screen_pid:+$screen_pid.}}; "
        f'[ -n "$screen_session" ] || screen_session={shlex.quote(session_name)}'
    )


@dataclass(frozen=True, slots=True)
class ScreenStartCommand(Command):
    """Command to start a detached screen session in a private SCREENDIR.

    The shell first records its process ID, its window, and the process ID of screen. Screen 4
    doesn't support 24-bit colors, and reads them as other attributes. The session therefore doesn't
    inherit `COLORTERM`, which tells programs to send them.

    Attributes:
        screen_dir: The private SCREENDIR.
        session_name: The screen session name.
        workspace: The working directory the shell starts in.
        shell: The shell to run.
        executable: The screen program.
        owner: The handle that the environment of the session names, or `None` for none.
    """

    screen_dir: str
    session_name: str
    workspace: str
    shell: str = "/bin/bash"
    executable: str = "screen"
    owner: str | None = None

    def render(self) -> str:
        """Render the start command.

        Returns:
            The shell command string.
        """
        start = screen_command(
            self.screen_dir,
            self.session_name,
            "-dm",
            self.shell,
            "-c",
            f'echo "$$ ${{WINDOW:-0}} $PPID" > {_shell_file(self.screen_dir)}; '
            f"exec {shlex.quote(self.shell)}",
            executable=self.executable,
        )
        start = with_session_variable(start, self.owner)
        return f"{enter_directory(self.workspace)} && unset COLORTERM && {start}"


@dataclass(frozen=True, slots=True)
class ScreenConnection:
    """The transport and identity of one screen session.

    Attributes:
        transport: The transport reaching the destination host.
        owner: The handle the record belongs to.
        screen_dir: The private SCREENDIR for the session.
    """

    transport: Transport
    owner: str
    screen_dir: str


class ScreenRuntime(NamedRuntime):
    """Runtime that starts, inspects, and kills one Diavlos session's GNU Screen session.

    Screen matches `-S` names by prefix. To ensure commands act only on the session this record
    owns, every session uses a private SCREENDIR inside the session root. The directory is created
    with mode 0700 and removed on release.
    """

    session_type = SessionType.SCREEN
    label = "screen runtime"
    features = frozenset({Feature.ATTACH, Feature.CAPTURE, Feature.JOBS})
    executable = "screen"
    # Screen 4.0+ provides detached sessions, `stuff`, `hardcopy -h`, and `-X quit`.
    minimum_version = (4, 0)
    _present_sentinel = "__DIAVLOS_SCREEN_PRESENT__"
    _absent_sentinel = "__DIAVLOS_SCREEN_ABSENT__"
    _start_polls = 50
    """Waits of `_start_poll_seconds` that a new session gets until its socket answers."""
    _start_poll_seconds = 0.1
    _invalid_session_name = re.compile(r"[\s\x00-\x1f\x7f/\\]")

    def __init__(
        self,
        transport: Transport,
        registry: SessionRegistry,
        *,
        session_name: str,
        workspace: str,
        host: str | None = None,
        shell: str = "/bin/bash",
    ) -> None:
        """Initialize the screen runtime for one session.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            session_name: The name the screen session uses.
            workspace: The working directory the screen session starts in.
            host: The host string, such as `user@address`, or `None` for the local machine.
            shell: The shell the screen session runs.

        Raises:
            SessionNameError: If the name isn't safe for screen.
        """
        super().__init__(
            transport, registry, session_name=session_name, workspace=workspace, host=host
        )
        self.validate_session_name(session_name)
        self.shell = shell

    @classmethod
    def validate_session_name(cls, session_name: str) -> None:
        """Reject a name that is empty, too long, or unsafe in a screen command or socket listing.

        Args:
            session_name: The screen session name.

        Raises:
            SessionNameError: If the name isn't valid.
        """
        if not session_name or cls._invalid_session_name.search(session_name):
            msg = f"Invalid screen session name {session_name!r}"
            raise SessionNameError(msg)
        if len(os.fsencode(session_name)) > MAX_SESSION_NAME_BYTES:
            msg = (
                f"Screen session name {session_name!r} is longer than "
                f"{MAX_SESSION_NAME_BYTES} bytes"
            )
            raise SessionNameError(msg)

    @classmethod
    def session_directory(cls, handle_id: str) -> PurePosixPath:
        """Return the private SCREENDIR for a session.

        Args:
            handle_id: The unique handle identifier for the session.

        Returns:
            `<session root>/screen`.

        Raises:
            RegistryDataError: If the handle isn't a safe path component.
        """
        return session_root_path(handle_id) / SCREEN_DIRECTORY

    @classmethod
    def check_command(cls) -> str:
        """Return the shell snippet that checks screen and its helpers on a host.

        Returns:
            The snippet.
        """
        # Sessions of this backend call `timeout` without a replacement, so it has to be installed.
        return cls._tool_snippet("--version", "/bin/bash", cls.timeout_executable)

    @classmethod
    def read_check(cls, output: str) -> ToolStatus:
        """Read the output of the snippet from `check_command`.

        Args:
            output: The output of the snippet.

        Returns:
            The status of screen.
        """
        return cls._tool_status(output, cls.minimum_version)

    async def preflight(self) -> None:
        """Reject a screen that is too old to provide the commands this backend uses.

        A version that names no `<major>.<minor>` is accepted.

        Raises:
            SessionSetupError: If screen is older than `minimum_version`, or its version
                can't be read.
        """
        try:
            version = await self.transport.run(f"{shlex.quote(self.executable)} --version 2>&1")
        except Exception as exc:
            msg = "Failed to inspect the screen version before creation"
            raise SessionSetupError(msg) from exc
        self._require_minimum_version(version)

    def _require_minimum_version(self, version: str) -> None:
        """Reject a screen version older than this backend supports.

        Args:
            version: The version text from `screen --version`.

        Raises:
            SessionSetupError: If the version is present and too old.
        """
        match, needed = self._read_version(version, self.minimum_version)
        if match is not None and needed is not None:
            msg = f"screen {needed} or newer is required, found {int(match[1])}.{int(match[2])}"
            raise SessionSetupError(msg)

    async def acquire(
        self,
        handle_id: str,
        mounts: Sequence[ResolvedMount],
    ) -> str:
        """Create the private SCREENDIR and start the detached screen session.

        `screen -dm` exits with 0 before the detached process has made its socket, also if that
        process then fails. The start therefore waits on the host until the session answers.

        Args:
            handle_id: The owning session handle, already recorded as creating.
            mounts: The mounts already prepared for this session.

        Returns:
            The screen session name.

        Raises:
            SessionSetupError: If the session doesn't appear.
            TransportError: If a command fails.
        """
        screen_dir = str(self.session_directory(handle_id))
        await self.transport.run(private_directory_command(self.session_directory(handle_id)))
        start = ScreenStartCommand(
            screen_dir,
            self.session_name,
            self.workspace,
            shell=self.shell,
            executable=self.executable,
            owner=handle_id,
        )
        connection = ScreenConnection(self.transport, handle_id, screen_dir)
        # Less than the limit of the transport, so that a session that never starts is told apart
        # from a host that doesn't answer.
        seconds = seconds_for_each(self.transport, most=self._runtime_timeout_seconds)
        polls = min(self._start_polls, int(seconds / self._start_poll_seconds))
        wait = self._wait_present_command(connection, self.session_name, polls)
        output = await self.transport.run(f"{start.render()} && {{ {wait}; }}")
        if self._present_sentinel not in output.splitlines():
            msg = f"The screen session {self.session_name!r} did not start"
            raise SessionSetupError(msg)
        windows = self._windows_command(screen_dir)
        await self._see_terminal(windows, handle_id)
        return self.session_name

    @classmethod
    async def connect(cls, data: dict[str, Any], transport: Transport) -> ScreenConnection:
        """Return the connection for a recorded screen session.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Returns:
            The connection carrying the private SCREENDIR.

        Raises:
            RegistryDataError: If the recorded handle isn't a safe path component.
        """
        handle_id = validate_handle_id(data["handle_id"])
        return ScreenConnection(
            transport=transport,
            owner=handle_id,
            screen_dir=str(cls.session_directory(handle_id)),
        )

    @classmethod
    async def probe(cls, connection: ScreenConnection, locator: str) -> RuntimeStatus:
        """Inspect screen and the shell of the session through a bounded positive-sentinel command.

        The check runs inside the session's private SCREENDIR, so it can't match another
        session's socket.

        Args:
            connection: The transport and session identity.
            locator: The name of the screen session.

        Returns:
            `RuntimeStatus.PRESENT` if the screen session exists and its shell hasn't ended;
            `RuntimeStatus.ABSENT` otherwise.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        condition = cls.shell_condition(connection.screen_dir)
        return await cls._inspect(connection, locator, condition)

    @classmethod
    async def needs_kill(cls, connection: ScreenConnection, locator: str) -> bool:
        """Return whether the screen session exists, which can outlive the shell.

        Args:
            connection: The transport and session identity.
            locator: The name of the screen session.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        return await cls._inspect(connection, locator) is RuntimeStatus.PRESENT

    @classmethod
    def shell_condition(cls, screen_dir: str) -> str:
        """Render a condition that holds unless the shell of the session has ended.

        Only a child of the screen process counts, because another process can have its ID by now.
        Without a recorded shell, or without `pgrep` on the host, the condition holds.

        Args:
            screen_dir: The private SCREENDIR of the session.

        Returns:
            The shell condition. It exits the shell with an error if the lookup fails.
        """
        return (
            f"{{ {_read_shell_command(screen_dir)}; "
            '[ -z "$screen_shell" ] || '
            f"! command -v {shlex.quote(cls.pgrep_executable)} >/dev/null || {{ "
            f"screen_shells=$( {cls._windows_command(screen_dir, not_found=_NOT_FOUND)} ); "
            "screen_status=$?; "
            # Nothing shows that the shell has ended, so `screen -ls` decides.
            f'[ "$screen_status" -eq {_NOT_FOUND} ] || {{ '
            '[ "$screen_status" -eq 0 ] || exit "$screen_status"; '
            'case "\n$screen_shells\n" in *"\n$screen_shell\n"*) ;; *) false;; esac; }; }; }'
        )

    @classmethod
    def window_command(cls, screen_dir: str, session_name: str, *commands: Sequence[str]) -> str:
        """Render screen commands for the window of the session's shell.

        Args:
            screen_dir: The private SCREENDIR of the session.
            session_name: The recorded name of the screen session.
            *commands: The commands, such as `("stuff", "text")`.

        Returns:
            The shell command, which stops at the first command that fails.
        """
        session = f"SCREENDIR={shlex.quote(screen_dir)} {shlex.quote(cls.executable)}"
        calls = [
            f'{session} -S "$screen_session" -p "$screen_window" -X {shlex.join(command)}'
            for command in commands
        ]
        return f"{select_session_command(screen_dir, session_name)}; {' && '.join(calls)}"

    @classmethod
    def attach_command(cls, screen_dir: str, session_name: str) -> str:
        """Render attaching a terminal to the session, which other terminals can share.

        Args:
            screen_dir: The private SCREENDIR of the session.
            session_name: The recorded name of the screen session.

        Returns:
            The shell command, in which screen takes the place of the shell.
        """
        # Not `exec SCREENDIR=...`, which takes the assignment for the name of the program.
        return (
            f"{select_session_command(screen_dir, session_name)}; "
            f"export SCREENDIR={shlex.quote(screen_dir)}; "
            f'exec {shlex.quote(cls.executable)} -S "$screen_session" -x'
        )

    @classmethod
    async def _inspect(
        cls, connection: ScreenConnection, locator: str, condition: str | None = None
    ) -> RuntimeStatus:
        """Look for the screen session, if a condition holds.

        Args:
            connection: The transport and session identity.
            locator: The name of the screen session.
            condition: A shell condition, or `None`.

        Returns:
            `RuntimeStatus.PRESENT` if the condition holds and the screen session exists;
            `RuntimeStatus.ABSENT` otherwise.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        command = cls._probe_command(connection, locator)
        if condition is not None:
            command = f"if {condition}; then {command}; else printf {cls._absent_sentinel}; fi"
        return cls._read_status(await connection.transport.run(command), locator)

    @classmethod
    def _probe_command(cls, connection: ScreenConnection, locator: str) -> str:
        """Render the command that looks for the screen session, and prints a sentinel.

        Args:
            connection: The session identity.
            locator: The screen session name.

        Returns:
            The shell command. It exits the shell with an error if screen can't be asked.
        """
        present = cls._print_status(RuntimeStatus.PRESENT)
        absent = cls._print_status(RuntimeStatus.ABSENT)
        listed = cls._list_command(connection)
        # `screen -ls` exits 0 when a session matches and 1 when none match. A session whose
        # process was killed shows as `Dead ???` and still exits 0, so the listing is read too:
        # a dead socket is absent.
        return (
            f"{select_session_command(connection.screen_dir, locator)}; "
            f"screen_listing=$({listed} 2>&1); screen_status=$?; "
            f'if [ "$screen_status" -eq 1 ]; then {absent}; '
            'elif [ "$screen_status" -ne 0 ]; then exit "$screen_status"; '
            'else case "$screen_listing" in '
            f"*'(Dead'*) {absent};; *) {present};; esac; fi"
        )

    @classmethod
    async def kill(
        cls, connection: ScreenConnection, locator: str, *, stop_timeout: int | None = None
    ) -> None:
        """Quit the screen session and wait until it is gone.

        Args:
            connection: The transport and session identity.
            locator: The name of the screen session.
            stop_timeout: Ignored; screen exits when asked to quit.

        Raises:
            TransportError: If the session can't be stopped.
        """
        del stop_timeout
        await connection.transport.run(cls._quit_command(connection, locator))

    @classmethod
    def _shells_command(cls, connection: ScreenConnection, locator: str) -> str:
        """Render the command that prints the process ID of the shell in each window.

        The private SCREENDIR leads to the screen process, so the session name isn't needed.

        Args:
            connection: The session identity.
            locator: The screen session name.

        Returns:
            The shell command.
        """
        return cls._windows_command(connection.screen_dir)

    @classmethod
    def _windows_command(cls, screen_dir: str, *, not_found: int = 0) -> str:
        """Render what `_shells_command` returns, from the private SCREENDIR alone.

        A release kills what this prints. The process is therefore one of this user whose command
        line is that of `ScreenStartCommand` with this SCREENDIR. The name of a socket proves
        nothing: any program in the session can make a file there, such as `1.name`, and the ID of a
        screen that was killed can belong to another process by now.

        Args:
            screen_dir: The private SCREENDIR of the session.
            not_found: The exit status if the screen process isn't found.

        Returns:
            The shell command, which prints nothing if no window or shell is left.
        """
        children = f'{cls._bounded(cls.pgrep_executable, "-P")} "$screen_pid"'
        return (
            f"screen_pids=$( {cls.own_processes_command(cls._process_pattern(screen_dir))} ); "
            'screen_status=$?; [ "$screen_status" -ne 1 ] || '
            f"exit {not_found}; "
            '[ "$screen_status" -eq 0 ] || exit "$screen_status"; '
            "printf '%s\\n' \"$screen_pids\" | while read -r screen_pid; do "
            f'[ "$screen_pid" -gt 1 ] || exit 125; {children} || [ "$?" -eq 1 ] || exit 125; done'
        )

    @classmethod
    def _process_pattern(cls, screen_dir: str) -> str:
        """Build the pattern for the command line of the screen process that Diavlos started.

        Screen changes its own name there to `SCREEN`. The bracket keeps the pattern from matching
        the `pgrep` and the shell that carry it.

        Args:
            screen_dir: The private SCREENDIR of the session.

        Returns:
            The extended regular expression.
        """
        parent, name = posixpath.split(screen_dir)
        path = f"{re.escape(parent)}/[{name[0]}]{re.escape(name[1:])}/shell"
        return rf"^(/.*/)?[^ /]+ -S [^ ]+ -dm .*{path}"

    @classmethod
    def _wait_present_command(cls, connection: ScreenConnection, locator: str, polls: int) -> str:
        """Render a command that waits until the session answers and its shell runs, or time is up.

        Args:
            connection: The session identity.
            locator: The screen session name.
            polls: The number of waits of `_start_poll_seconds`.

        Returns:
            The shell command, which prints the last sentinel of `_probe_command`, or the one for an
            absent session while the shell hasn't recorded itself.
        """
        return (
            f"screen_polls=0; while :; do screen_state={cls._absent_sentinel}; "
            f"if [ -s {_shell_file(connection.screen_dir)} ]; then "
            f"screen_state=$( {cls._probe_command(connection, locator)} ) || exit $?; fi; "
            f'if [ "$screen_state" = {cls._present_sentinel} ] || '
            f'[ "$screen_polls" -ge {polls} ]; then break; fi; '
            f"sleep {cls._start_poll_seconds}; screen_polls=$((screen_polls + 1)); done; "
            "printf '%s\\n' \"$screen_state\""
        )

    @classmethod
    def _list_command(cls, connection: ScreenConnection) -> str:
        """Render `screen -ls` for the selected session, within the time limit of a probe.

        Put `select_session_command` before it in the same shell.

        Args:
            connection: The session identity.

        Returns:
            The shell command.
        """
        return (
            f"SCREENDIR={shlex.quote(connection.screen_dir)} "
            f'{cls._bounded(cls.executable, "-ls")} "$screen_session"'
        )

    @classmethod
    def _quit_command(cls, connection: ScreenConnection, locator: str) -> str:
        """Render a command that quits the screen session and waits until it is gone.

        Args:
            connection: The session identity.
            locator: The screen session name.

        Returns:
            The shell command, which also succeeds if the session is absent.
        """
        quit_command = (
            f"SCREENDIR={shlex.quote(connection.screen_dir)} "
            f'{cls._bounded(cls.executable, "-S")} "$screen_session" -X quit'
        )
        # Quit may fail if the session is already gone, or run out of time if it hangs; the wait
        # confirms the end state.
        return (
            f"{select_session_command(connection.screen_dir, locator)}; "
            f"{quit_command} >/dev/null 2>&1 || true; "
            f"{cls._wait_absent_command(connection, locator)}"
        )

    @classmethod
    def _wait_absent_command(cls, connection: ScreenConnection, locator: str) -> str:
        """Render a command that waits until the selected screen session is absent.

        Put `select_session_command` before it in the same shell.

        Args:
            connection: The session identity.
            locator: The screen session name.

        Returns:
            The shell command, which exits the shell with an error if the session stays, or if
            screen can't be asked.
        """
        listed = cls._list_command(connection)
        stays = shlex.quote(f"screen session did not exit: {locator}")
        return (
            "screen_polls=0; "
            # A status of 1 means that no session matches. Any other one, such as that of a time
            # limit, proves nothing.
            f"while screen_listing=$({listed} 2>&1) || {{ screen_status=$?; "
            '[ "$screen_status" -eq 1 ] || exit "$screen_status"; false; }; do '
            "case \"$screen_listing\" in *'(Dead'*) break;; esac; "
            'if [ "$screen_polls" -ge 20 ]; then '
            f"printf '%s\\n' {stays} >&2; exit 1; fi; "
            "sleep 0.1; screen_polls=$((screen_polls + 1)); done"
        )

    @classmethod
    async def release(
        cls,
        transport: Transport,
        registry: SessionRegistry,
        handle_id: str,
        data: dict[str, Any],
    ) -> None:
        """Quit the screen session, then remove its private SCREENDIR.

        Args:
            transport: The transport used to reach the runtime.
            registry: The registry holding the session record.
            handle_id: The owning session handle.
            data: The session data from the registry record.

        Raises:
            SessionSetupError: If the recorded ownership metadata is malformed.
            TransportError: If the process can't be probed or killed, or the directory can't be
                removed.
        """
        process = cls._recorded_runtime(data)
        await super().release(transport, registry, handle_id, data)
        if process.state is not ResourceState.PLANNED:
            connection = await cls.connect(data, transport)
            await transport.run(cls._remove_root_command(connection, process.locator))

    @classmethod
    def _remove_root_command(cls, connection: ScreenConnection, locator: str) -> str:
        """Build a command that ends a session that appeared late, then removes its SCREENDIR.

        A detached process can make its socket after the session was seen to be absent. Without the
        socket, no command would reach that process. The command therefore removes only the files
        that were there before it made sure that no session runs. A later socket makes `rmdir` fail,
        so that a retry finds the session. Without the directory, a process that comes even later
        can't make a socket, and exits.

        Args:
            connection: The session identity.
            locator: The screen session name.

        Returns:
            The shell command.
        """
        directory = shlex.quote(connection.screen_dir)
        # A session that appeared late can record its shell after the files were listed.
        recorded = _shell_file(connection.screen_dir)
        return owned_root_command(
            session_root_path(connection.owner),
            f"if [ -d {directory} ]; then "
            f"screen_files=$(find {directory} -mindepth 1 -maxdepth 1); "
            f"{cls._quit_command(connection, locator)}; "
            "printf '%s\\n' \"$screen_files\" | while IFS= read -r screen_file; do "
            '[ -z "$screen_file" ] || rm -f -- "$screen_file"; done; '
            f"rm -f -- {recorded}; rmdir -- {directory}; fi",
        )
