# SPDX-License-Identifier: Apache-2.0
"""The GNU Screen runtime: one detached screen session per Diavlos session.

Screen resolves `-S` names by prefix, so a command aimed at one session can reach another with a
longer name. Each session therefore runs in its own private `SCREENDIR` below the session root, so
the only socket in that directory belongs to this session.
"""

import os
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from diavlos.command import Command, enter_directory
from diavlos.exceptions import SessionSetupError
from diavlos.mount.models import ResolvedMount
from diavlos.private_directory import owned_root_command, private_directory_command
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import OwnedResource, ResourceState
from diavlos.registry.schema import validate_handle_id
from diavlos.session_root import SCREEN_DIRECTORY, session_root_path
from diavlos.session_type import SessionType
from diavlos.tools import Feature, ToolStatus
from diavlos.transport import Transport

from .process_sessions import with_session_variable
from .runtime import Runtime, RuntimeStatus, seconds_for_each

STOP_TIMEOUT_SECONDS = 2
"""Default seconds a screen process has to exit on `SIGTERM` before it is sent `SIGKILL`."""

# Screen `stuff` interprets backslash escapes and expands `^` control sequences and `$`. Escape
# them so the shell receives the text verbatim.
_STUFF_ESCAPE = str.maketrans({"\\": r"\\", "$": r"\$", "^": r"\^"})

# Conservative chunk size for `stuff`: long lines are lost silently by screen (about 3000 chars
# failed in testing, about 600 worked; the exact limit is unknown).
STUFF_CHUNK = 200

_SHELL_FILE = "shell"
"""The file, beside the socket, with the process ID and the window number of the session's shell."""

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


def chunk_stuff(text: str, size: int = STUFF_CHUNK) -> list[str]:
    """Split text into screen-safe `stuff` chunks.

    Args:
        text: The escaped or unescaped text to split.
        size: The maximum chunk size.

    Returns:
        The chunks, in order. An empty input yields one empty chunk.
    """
    if not text:
        return [""]
    return [text[index : index + size] for index in range(0, len(text), size)]


@dataclass(frozen=True, slots=True)
class ScreenCommand(Command):
    """A `screen` command that runs against one session in its private SCREENDIR.

    Attributes:
        screen_dir: The private SCREENDIR holding the session's socket.
        session_name: The screen session name.
        args: The screen arguments, such as `("-X", "quit")`.
        executable: The screen program.
    """

    screen_dir: str
    session_name: str
    args: tuple[str, ...]
    executable: str = "screen"

    def render(self) -> str:
        """Render the command.

        Returns:
            The shell command string.
        """
        return screen_command(
            self.screen_dir, self.session_name, *self.args, executable=self.executable
        )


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


def own_window_command(
    screen_dir: str, session_name: str, *args: str, executable: str = "screen"
) -> str:
    """Render a screen command for the window of the session's shell.

    Put `read_shell_command` before it in the same shell.

    Args:
        screen_dir: The private SCREENDIR holding the session's socket.
        session_name: The screen session name.
        *args: The screen arguments after the window selector.
        executable: The screen program.

    Returns:
        The shell command string.
    """
    session = screen_command(screen_dir, session_name, executable=executable)
    return f'{session} -p "${{screen_window:-0}}" {shlex.join(args)}'


def read_shell_command(screen_dir: str) -> str:
    """Render reading what the session's shell recorded about itself.

    It sets `screen_shell` to the process ID of the shell and `screen_window` to the number of its
    window. Both stay empty if the file is missing, which doesn't show that the shell has ended.

    Args:
        screen_dir: The private SCREENDIR of the session.

    Returns:
        The shell command.
    """
    recorded = shlex.quote(f"{screen_dir}/{_SHELL_FILE}")
    return (
        "screen_shell=; screen_window=; "
        f"[ ! -s {recorded} ] || read -r screen_shell screen_window < {recorded}"
    )


@dataclass(frozen=True, slots=True)
class ScreenStartCommand(Command):
    """Command to start a detached screen session in a private SCREENDIR.

    The shell first records its process ID and its window. A configuration file of screen can open
    more windows, also before this one.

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
        recorded = shlex.quote(f"{self.screen_dir}/{_SHELL_FILE}")
        start = screen_command(
            self.screen_dir,
            self.session_name,
            "-dm",
            self.shell,
            "-c",
            f'echo "$$ ${{WINDOW:-0}}" > {recorded}; exec {shlex.quote(self.shell)}',
            executable=self.executable,
        )
        start = with_session_variable(start, self.owner)
        return f"{enter_directory(self.workspace)} && {start}"


@dataclass(frozen=True, slots=True)
class ScreenConnection:
    """The transport and identity of one screen session.

    Attributes:
        transport: The transport reaching the destination host.
        owner: The handle the record belongs to.
        screen_dir: The private SCREENDIR for the session.
        session_name: The screen session name.
    """

    transport: Transport
    owner: str
    screen_dir: str
    session_name: str


class ScreenRuntime(Runtime):
    """Runtime that starts, inspects, and kills one Diavlos session's GNU Screen session.

    Screen matches `-S` names by prefix. To ensure commands act only on the session this record
    owns, every session uses a private SCREENDIR inside the session root. The directory is created
    with mode 0700 and removed on release.
    """

    session_type = SessionType.SCREEN
    locator_key = "session_name"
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
            session_name: The name the screen session will use.
            workspace: The working directory the screen session starts in.
            host: The host string, such as `user@address`, or `None` for the local machine.
            shell: The shell the screen session runs.

        Raises:
            SessionSetupError: If the name isn't safe for screen.
        """
        super().__init__(transport, registry)
        self.validate_session_name(session_name)
        self.session_name = session_name
        self.workspace = workspace
        self.host = host
        self.shell = shell
        self._handle_id: str | None = None

    @classmethod
    def validate_session_name(cls, session_name: str) -> None:
        """Reject a name that is empty, too long, or unsafe in a screen command or socket listing.

        Args:
            session_name: The screen session name.

        Raises:
            SessionSetupError: If the name isn't valid.
        """
        if not session_name or cls._invalid_session_name.search(session_name):
            msg = f"Invalid screen session name {session_name!r}"
            raise SessionSetupError(msg)
        if len(os.fsencode(session_name)) > MAX_SESSION_NAME_BYTES:
            msg = (
                f"Screen session name {session_name!r} is longer than "
                f"{MAX_SESSION_NAME_BYTES} bytes"
            )
            raise SessionSetupError(msg)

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
            output: What the snippet printed.

        Returns:
            The status of screen.
        """
        return cls._tool_status(output, cls.minimum_version)

    @property
    def locator(self) -> str:
        """The screen session name this creation intends to own.

        Returns:
            The screen session name.
        """
        return self.session_name

    def plan(self, handle_id: str) -> dict[str, Any]:
        """Return the provisional record for a new screen session.

        Args:
            handle_id: The preallocated session handle.

        Returns:
            The session data naming the screen session this creation will own.
        """
        self._handle_id = handle_id
        return {
            "handle_id": handle_id,
            "host": self.host,
            "session_name": self.session_name,
            "workspace": self.workspace,
            "runtime": OwnedResource(self.session_name, ResourceState.PLANNED).to_dict(
                self.locator_key
            ),
        }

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
        connection = ScreenConnection(self.transport, handle_id, screen_dir, self.session_name)
        # Less than the limit of the transport, so that a session that never starts is told apart
        # from a host that does not answer.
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
            The connection carrying the private SCREENDIR and name.

        Raises:
            RegistryDataError: If the recorded handle isn't a safe path component.
        """
        handle_id = validate_handle_id(data["handle_id"])
        return ScreenConnection(
            transport=transport,
            owner=handle_id,
            screen_dir=str(cls.session_directory(handle_id)),
            session_name=data["session_name"],
        )

    @classmethod
    async def probe(cls, connection: ScreenConnection, locator: str) -> RuntimeStatus:
        """Inspect screen and the shell of the session through a bounded positive-sentinel command.

        The check runs inside the session's private SCREENDIR, so it cannot match another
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
        absent = shlex.quote(f"{cls._absent_sentinel}\\n")
        ended = cls.if_ended_command(connection.screen_dir, f"printf {absent}; exit 0")
        return await cls._inspect(
            connection, locator, f"{ended}; {cls._probe_command(connection, locator)}"
        )

    @classmethod
    async def needs_kill(cls, connection: ScreenConnection, locator: str) -> bool:
        """Return whether the screen session exists, which can outlive the shell.

        Args:
            connection: The transport and session identity.
            locator: The name of the screen session.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        command = cls._probe_command(connection, locator)
        return await cls._inspect(connection, locator, command) is RuntimeStatus.PRESENT

    @classmethod
    def if_ended_command(cls, screen_dir: str, action: str) -> str:
        """Render a command that acts if the shell of the session has ended.

        screen keeps a window for some time while a process still holds its terminal, and the
        session for as long as it has another window. The shell is a child of the screen process, so
        another process that got its ID doesn't count.

        Args:
            screen_dir: The private SCREENDIR of the session.
            action: The shell command to run then.

        Returns:
            The shell command, which sets the variables of `read_shell_command`. It exits the shell
            with an error if the processes can't be looked up.
        """
        return (
            f"{read_shell_command(screen_dir)}; "
            'if [ -n "$screen_shell" ]; then '
            f"screen_shells=$( {cls._windows_command(screen_dir)} ) || exit $?; "
            'case "\n$screen_shells\n" in '
            f'*"\n$screen_shell\n"*) ;; *) {action};; esac; fi'
        )

    @classmethod
    async def _inspect(
        cls, connection: ScreenConnection, locator: str, command: str
    ) -> RuntimeStatus:
        """Run a command that prints a sentinel, and read it.

        Args:
            connection: The transport and session identity.
            locator: The name of the screen session.
            command: The command.

        Returns:
            The status that the sentinel names.

        Raises:
            SessionSetupError: If the command printed something else.
        """
        status = (await connection.transport.run(command)).strip()
        if status == cls._present_sentinel:
            return RuntimeStatus.PRESENT
        if status == cls._absent_sentinel:
            return RuntimeStatus.ABSENT
        msg = f"Unexpected screen runtime inspection result for {locator!r}"
        raise SessionSetupError(msg)

    @classmethod
    def _probe_command(cls, connection: ScreenConnection, locator: str) -> str:
        """Render the command that looks for the screen session, and prints a sentinel.

        Args:
            connection: The session identity.
            locator: The screen session name.

        Returns:
            The shell command. It exits the shell with an error if screen can't be asked.
        """
        present = shlex.quote(f"{cls._present_sentinel}\\n")
        absent = shlex.quote(f"{cls._absent_sentinel}\\n")
        timeout = f"{shlex.quote(cls.timeout_executable)} {cls._runtime_timeout_seconds}"
        listed = (
            f"SCREENDIR={shlex.quote(connection.screen_dir)} "
            f"{timeout} {shlex.quote(cls.executable)} -ls {shlex.quote(locator)}"
        )
        # `screen -ls` exits 0 when a session matches and 1 when none match. A session whose
        # process was killed shows as `Dead ???` and still exits 0, so the listing is read too:
        # a dead socket is absent.
        return (
            f"screen_listing=$({listed} 2>&1); screen_status=$?; "
            f'if [ "$screen_status" -eq 1 ]; then printf {absent}; '
            'elif [ "$screen_status" -ne 0 ]; then exit "$screen_status"; '
            'else case "$screen_listing" in '
            f"*'(Dead'*) printf {absent};; *) printf {present};; esac; fi"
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
    async def _find_process_sessions(cls, data: dict[str, Any], transport: Transport) -> list[int]:
        """Return the ID of the POSIX session of each window's shell.

        screen gives each window a terminal of its own, so the shell in it leads a session whose ID
        is that shell's process ID. The screen process that owns the session is read from the name
        of the one socket in the private SCREENDIR, and the shells are its children. A dead session
        is left out, because another process can have its ID by now.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Returns:
            A session ID for each window; empty if the screen session is absent.

        Raises:
            TransportError: If the host has no `pgrep`, or the lookup fails.
        """
        connection = await cls.connect(data, transport)
        locator = cls.recorded_locator(data)
        # Not `probe`: other windows can outlive the shell.
        if not await cls.needs_kill(connection, locator):
            return []
        # Checked first, because the shells can't be found once screen is gone.
        available = f"command -v {shlex.quote(cls.pgrep_executable)} >/dev/null"
        missing = shlex.quote(
            f"diavlos: {cls.pgrep_executable} is needed to kill child processes; "
            "use kill_children=False to leave them running"
        )
        windows = cls._windows_command(connection.screen_dir)
        output = await transport.run(
            f"if {available}; then {windows}; else printf '%s\n' {missing} >&2; exit 1; fi"
        )
        return [int(pid) for pid in output.split()]

    @classmethod
    def _windows_command(cls, screen_dir: str) -> str:
        """Render the command that prints the process ID of the shell in each window.

        Args:
            screen_dir: The private SCREENDIR of the session.

        Returns:
            The shell command, which prints nothing if no window or shell is left.
        """
        bounded = f"{shlex.quote(cls.timeout_executable)} {cls._runtime_timeout_seconds}"
        return (
            f"screen_pid=; for screen_socket in {shlex.quote(screen_dir)}/*; do "
            "screen_socket=${screen_socket##*/}; "
            'case "$screen_socket" in [0-9]*.*) screen_pid=${screen_socket%%.*}; break;; esac; '
            "done; "
            '[ -n "$screen_pid" ] || exit 0; '
            f'{bounded} {shlex.quote(cls.pgrep_executable)} -P "$screen_pid" || [ "$?" -eq 1 ]'
        )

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
        recorded = shlex.quote(f"{connection.screen_dir}/{_SHELL_FILE}")
        return (
            f"screen_polls=0; while :; do screen_state={cls._absent_sentinel}; "
            f"if [ -s {recorded} ]; then "
            f"screen_state=$( {cls._probe_command(connection, locator)} ) || exit $?; fi; "
            f'if [ "$screen_state" = {cls._present_sentinel} ] || '
            f'[ "$screen_polls" -ge {polls} ]; then break; fi; '
            f"sleep {cls._start_poll_seconds}; screen_polls=$((screen_polls + 1)); done; "
            "printf '%s\\n' \"$screen_state\""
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
            f"{cls._bounded(cls.executable, '-S', locator, '-X', 'quit')}"
        )
        # Quit may fail if the session is already gone, or run out of time if it hangs; the wait
        # confirms the end state.
        return (
            f"{quit_command} >/dev/null 2>&1 || true; "
            f"{cls._wait_absent_command(connection, locator)}"
        )

    @classmethod
    def _wait_absent_command(cls, connection: ScreenConnection, locator: str) -> str:
        """Render a command that waits until the screen session is absent.

        Args:
            connection: The session identity.
            locator: The screen session name.

        Returns:
            The shell command, which exits the shell with an error if the session stays, or if
            screen can't be asked.
        """
        listed = (
            f"SCREENDIR={shlex.quote(connection.screen_dir)} "
            f"{shlex.quote(cls.timeout_executable)} {cls._runtime_timeout_seconds} "
            f"{shlex.quote(cls.executable)} -ls {shlex.quote(locator)}"
        )
        return (
            "screen_polls=0; "
            # A status of 1 means that no session matches. Any other one, such as that of a time
            # limit, proves nothing.
            f"while screen_listing=$({listed} 2>&1) || {{ screen_status=$?; "
            '[ "$screen_status" -eq 1 ] || exit "$screen_status"; false; }; do '
            "case \"$screen_listing\" in *'(Dead'*) break;; esac; "
            'if [ "$screen_polls" -ge 20 ]; then '
            f"echo 'screen session did not exit: {locator}' >&2; exit 1; fi; "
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
        recorded = shlex.quote(f"{connection.screen_dir}/{_SHELL_FILE}")
        return owned_root_command(
            session_root_path(connection.owner),
            f"if [ -d {directory} ]; then "
            f"screen_files=$(find {directory} -mindepth 1 -maxdepth 1); "
            f"{cls._quit_command(connection, locator)}; "
            "printf '%s\\n' \"$screen_files\" | while IFS= read -r screen_file; do "
            '[ -z "$screen_file" ] || rm -f -- "$screen_file"; done; '
            f"rm -f -- {recorded}; rmdir -- {directory}; fi",
        )

    @classmethod
    def recorded_locator(cls, data: dict[str, Any]) -> str:
        """Return the recorded session name.

        Args:
            data: The session data from the registry record.

        Returns:
            The screen session name.
        """
        return data["session_name"]
