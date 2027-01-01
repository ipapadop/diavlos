# SPDX-License-Identifier: Apache-2.0
"""The tmux runtime: one detached tmux session per Diavlos session."""

import os
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from diavlos.command import Command, enter_directory
from diavlos.exceptions import SessionSetupError, TransportError
from diavlos.host_fallbacks import has_program, timeout_fallback
from diavlos.mount.models import ResolvedMount
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import OwnedResource, ResourceState
from diavlos.registry.schema import validate_handle_id
from diavlos.session_type import SessionType
from diavlos.tools import Feature, ToolStatus
from diavlos.transport import Transport

from .process_sessions import Terminal
from .runtime import (
    TIMED_OUT_PATTERN,
    TIMED_OUT_STATUSES,
    MarkedRuntime,
    Runtime,
    RuntimeStatus,
    seconds_for_each,
)

OWNER_OPTION = "@diavlos-handle"
"""tmux user option that tags a session with the handle of the record owning it."""

PANE_OPTION = "@diavlos-pane"
"""tmux user option of a session that holds the ID of its first pane, where Diavlos works."""

MAX_SESSION_ROOT_PARENT_BYTES = 64
"""Longest parent, as a quoted shell word, that keeps each line Diavlos types below 1024 bytes.
While a command runs, the terminal of macOS drops what is longer, and that of Linux at 4096."""


@dataclass(frozen=True, slots=True)
class TmuxNewSessionCommand(Command):
    """Command to create a new detached tmux session, tagged with its owner.

    Attributes:
        session_name: The name the tmux session will use.
        workspace: The working directory the tmux session starts in.
        executable: The tmux program, taken from `TmuxRuntime` when not given.
        owner: The handle the session is tagged with; keyword-only.
    """

    session_name: str
    workspace: str
    executable: str = field(default_factory=lambda: TmuxRuntime.executable)
    owner: str = field(kw_only=True)

    def render(self) -> str:
        """Render the tmux new-session command.

        The tag is set in the same tmux command list, which the server runs without
        interleaving another client's commands, so the session is never seen untagged.

        The session starts in the directory of the tmux client. The `-c` option would expand
        the workspace as a format, in which `#(...)` runs a command, and would start the session in
        the home directory if the workspace doesn't exist. This command then fails instead.

        The ID of the first pane is known only once the session exists, so a second command
        records it.

        Returns:
            The tmux shell command string.
        """
        new_session = shlex.join(
            [
                *(self.executable, "new-session", "-d", "-P", "-F", "#{pane_id}"),
                *("-s", self.session_name, ";"),
                *("set-option", "-t", f"={self.session_name}:"),
                *(OWNER_OPTION, self.owner),
            ]
        )
        set_pane = shlex.join(
            [self.executable, "set-option", "-t", f"={self.session_name}:", PANE_OPTION]
        )
        return (
            f"{enter_directory(self.workspace)} && diavlos_tmux_pane=$({new_session}) "
            f'&& {set_pane} "$diavlos_tmux_pane"'
        )


@dataclass(frozen=True, slots=True)
class TmuxConnection:
    """The transport and owner tag that reach the tmux session a record owns.

    Attributes:
        transport: The transport reaching the destination host.
        owner: The handle the session must be tagged with.
    """

    transport: Transport
    owner: str


class TmuxRuntime(Runtime):
    """Runtime that starts, inspects, and kills one Diavlos session's tmux session.

    tmux resolves a target name as a session ID, an exact name, a client, a name
    prefix, or a pattern, so a name alone can reach a session Diavlos doesn't own.
    Every command on a recorded session therefore resolves `=name:` and checks that the
    session tmux found has exactly the recorded name. A command that acts on the session
    then targets it by its ID.

    The caller chooses the name, so once a session ends, another with the same name can
    appear. Each session is created with `OWNER_OPTION` set to its handle, and the same
    check also requires that tag. A session that Diavlos didn't create for this record is
    therefore reported absent and never sent keys, captured, or killed.
    """

    session_type = SessionType.TMUX
    locator_key = "session_name"
    label = "tmux runtime"
    features = frozenset({Feature.ATTACH, Feature.CAPTURE, Feature.JOBS, Feature.INTERRUPT})
    executable = "tmux"
    minimum_version = (2, 1)
    _start_timeout_seconds = 30
    """Limit of a start. It is longer than that of a probe, because a new server first runs the
    configuration of the user."""
    _answer_seconds = 2
    """Seconds left for the answer of a start that ran out of time to arrive before the transport
    gives up."""
    _present_sentinel = "__DIAVLOS_TMUX_PRESENT__"
    _absent_sentinel = "__DIAVLOS_TMUX_ABSENT__"
    # tmux rewrites `.` and `:` to `_`, splits a target at `:` and `.`, resolves a `/`
    # name as a client tty and a `$`, `@`, or `%` name as an ID even after `=`, expands
    # `#` formats, escapes `\`, strips a trailing `;` as a command separator, and reads
    # a leading `-` as an option.
    _invalid_session_name = re.compile(r"[\s\x00-\x1f\x7f:./#\\]|^[$@%=-]|;\Z")
    _resolved_variable = "diavlos_tmux_session"
    _pane_variable = "diavlos_tmux_pane"

    def __init__(
        self,
        transport: Transport,
        registry: SessionRegistry,
        *,
        session_name: str,
        workspace: str,
        host: str | None = None,
        session_root_parent: str | None = None,
    ) -> None:
        """Initialize the tmux runtime for one session.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            session_name: The name the tmux session will use.
            workspace: The working directory the tmux session starts in.
            host: The host string, such as `user@address`, or `None` for the local machine.
            session_root_parent: The directory that will hold the session root, or `None` for
                `/tmp`.

        Raises:
            SessionSetupError: If tmux wouldn't keep or resolve `session_name` verbatim.
            ValueError: If `session_root_parent` isn't a usable absolute path, or is too long for
                the lines that Diavlos types.
        """
        super().__init__(transport, registry, session_root_parent=session_root_parent)
        self.validate_parent_length(self.session_root_parent)
        self.validate_session_name(session_name)
        self.session_name = session_name
        self.workspace = workspace
        self.host = host

    @classmethod
    def validate_parent_length(cls, parent: str | None) -> None:
        """Reject a parent directory of the session root that makes the typed lines too long.

        Args:
            parent: The normalized directory, or `None` for `/tmp`.

        Raises:
            ValueError: If it is too long.
        """
        if (
            parent is not None
            and len(os.fsencode(shlex.quote(parent))) > MAX_SESSION_ROOT_PARENT_BYTES
        ):
            msg = (
                "session_root_parent is too long for the terminal of a tmux session, which allows "
                f"{MAX_SESSION_ROOT_PARENT_BYTES} bytes, with shell quotes: {parent!r}"
            )
            raise ValueError(msg)

    @classmethod
    def validate_session_name(cls, session_name: str) -> None:
        """Reject a name tmux would rewrite or resolve as something other than itself.

        A valid name is non-empty; has no whitespace, control character, `:`, `.`, `/`,
        `#`, or backslash; doesn't start with `$`, `@`, `%`, `=`, or `-`; and doesn't
        end with `;`.

        Args:
            session_name: The tmux session name.

        Raises:
            SessionSetupError: If the name isn't valid.
        """
        if not session_name or cls._invalid_session_name.search(session_name):
            msg = f"Invalid tmux session name {session_name!r}"
            raise SessionSetupError(msg)

    @classmethod
    def targeted_command(
        cls,
        session_name: str,
        subcommand: str,
        *args: str,
        owner: str,
        pane: bool = False,
        replace_shell: bool = False,
        leave_mode: bool = False,
    ) -> str:
        """Render a tmux command that runs against exactly one owned session or fails.

        Args:
            session_name: The tmux session name.
            subcommand: The tmux command, such as `send-keys`.
            *args: The arguments following the target.
            owner: The handle the session must be tagged with.
            pane: If `True`, targets the session's original pane, whichever is active, and fails if
                it is closed. If `False`, targets the session.
            replace_shell: If `True`, tmux takes the place of the shell, so that a signal sent to
                the shell reaches it.
            leave_mode: If `True`, first ends a mode of the pane, such as the copy mode in which a
                person scrolls. The mode would take the keys of `send-keys`. Needs `pane`.

        Returns:
            A shell snippet that exits non-zero when no session has exactly that name
            and tag.
        """
        variable = cls._pane_variable if pane else f"{cls._resolved_variable}%% *"
        command = shlex.join([cls.executable, subcommand, "-t"])
        if leave_mode:
            # In one call, so that nothing comes between. `-X` needs tmux 2.4. An older one reads it
            # only in a mode, and then fails as it would without it.
            command = (
                f"{shlex.quote(cls.executable)} if-shell -F "
                f"-t \"${{{variable}}}\" '#{{pane_in_mode}}' "
                f'"send-keys -t ${{{variable}}} -X cancel" \\; {shlex.join([subcommand, "-t"])}'
            )
        if replace_shell:
            command = f"exec {command}"
        rest = f" {shlex.join(args)}" if args else ""
        action = f'{command} "${{{variable}}}"{rest}'
        if pane:
            closed = shlex.quote(
                f"the original pane of session {session_name} is closed or not recorded"
            )
            action = (
                f"{cls._pane_variable}=$({cls._find_pane()}); "
                f'if [ -n "${cls._pane_variable}" ]; then {action}; '
                f"else printf '%s\\n' {closed} >&2; false; fi"
            )
        error = shlex.quote(f"can't find session: {session_name}")
        return (
            f"if {cls._resolve_session(session_name)} "
            f"&& {cls._identity_matches(session_name, owner)}; "
            f"then {action}; "
            f"else printf '%s\\n' {error} >&2; false; fi"
        )

    @classmethod
    def bounded(cls, command: str, seconds: int | None = None) -> str:
        """Limit the time of a command, for a tmux server that doesn't answer.

        Args:
            command: The shell text, such as `targeted_command()` returns.
            seconds: The limit, or `None` for that of a probe.

        Returns:
            Shell text that fails, and says why, if the time runs out.
        """
        no_answer = "printf '%s\\n' 'tmux did not answer' >&2"
        return (
            f"{timeout_fallback(cls.timeout_executable)}"
            f"{cls._bounded('sh', '-c', command, seconds=seconds)} || "
            f'{{ tmux_status=$?; case "$tmux_status" in {TIMED_OUT_PATTERN}) {no_answer};; esac; '
            '(exit "$tmux_status"); }'
        )

    @classmethod
    def check_command(cls) -> str:
        """Return the shell snippet that checks tmux and its helpers on a host.

        Returns:
            The snippet.
        """
        return cls._tool_snippet("-V")

    @classmethod
    def read_check(cls, output: str) -> ToolStatus:
        """Read the output of the snippet from `check_command`.

        Args:
            output: What the snippet printed.

        Returns:
            The status of tmux.
        """
        return cls._tool_status(output, cls.minimum_version)

    @property
    def locator(self) -> str:
        """The tmux session name this creation intends to own.

        Returns:
            The tmux session name.
        """
        return self.session_name

    async def preflight(self) -> None:
        """Reject a tmux too old to tag sessions, and a name that is taken.

        A version that names no `<major>.<minor>`, such as a development build, is
        accepted.

        Raises:
            SessionSetupError: If tmux is older than `minimum_version`, the name is taken,
                inspection fails, or the tmux server doesn't answer in time.
        """
        executable = shlex.quote(self.executable)
        quoted_session_name = shlex.quote(f"={self.session_name}")
        # Less than the limit of the transport, so that the answer tells which one ran out.
        seconds = seconds_for_each(self.transport, most=self._runtime_timeout_seconds)
        bounded = self._bounded(self.executable, seconds=seconds)
        has_session = f"{bounded} has-session -t {quoted_session_name}"
        status_command = (
            f"{timeout_fallback(self.timeout_executable)}{executable} -V 2>/dev/null; "
            f"{has_session} >/dev/null 2>&1; "
            "tmux_status=$?; printf '%s' \"$tmux_status\""
        )
        try:
            version, _, status = (await self.transport.run(status_command)).strip().rpartition("\n")
        except Exception as exc:
            msg = f"Failed to inspect tmux session {self.session_name!r} before creation"
            raise SessionSetupError(msg) from exc
        self._require_minimum_version(version)
        if status == "0":
            msg = f"Tmux session {self.session_name!r} already exists"
            raise SessionSetupError(msg)
        if status in map(str, TIMED_OUT_STATUSES):
            msg = f"The tmux server did not answer within {seconds} seconds"
            raise SessionSetupError(msg)
        if status != "1":
            msg = f"Failed to inspect tmux session {self.session_name!r}: status {status!r}"
            raise SessionSetupError(msg)

    def plan(self, handle_id: str) -> dict[str, Any]:
        """Return the provisional record for a new tmux session.

        Args:
            handle_id: The preallocated session handle.

        Returns:
            The session data naming the tmux session this creation will own.
        """
        return {
            "handle_id": handle_id,
            "host": self.host,
            "session_name": self.session_name,
            "workspace": self.workspace,
            "runtime": OwnedResource(self.session_name, ResourceState.PLANNED).to_dict(
                self.locator_key
            ),
        }

    async def acquire(
        self,
        handle_id: str,
        mounts: Sequence[ResolvedMount],
    ) -> str:
        """Start the detached tmux session, tagged with its handle.

        tmux mounts at the declared targets, so it binds nothing when it starts.

        Args:
            handle_id: The owning session handle, already recorded as creating.
            mounts: The mounts already prepared for this session.

        Returns:
            The tmux session name.
        """
        start = TmuxNewSessionCommand(
            self.session_name, self.workspace, self.executable, owner=handle_id
        )
        seconds = self._start_timeout_seconds
        if (limit := self.transport.call_time_limit()) is not None:
            # Just less, so that a hung tmux is told apart from a host that does not answer.
            seconds = max(1, min(seconds, int(limit) - self._answer_seconds))
        await self.transport.run(self.bounded(start.render(), seconds))
        # tmux sets `TMUX` to `<socket>,<server process>,<session number>` in each pane.
        pane_format = "#{pane_pid} TMUX=*,#{pid},#{session_id}"
        pane = self.targeted_command(
            *(self.session_name, "display-message", "-p", pane_format), owner=handle_id, pane=True
        )
        self._terminal = await Terminal.see(
            self.transport, f"{{ {self.bounded(pane)}; }} | tr -d '$'", self.pgrep_executable
        )
        return self.session_name

    @classmethod
    async def connect(cls, data: dict[str, Any], transport: Transport) -> TmuxConnection:
        """Pair the transport with the owner tag the record's session must carry.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Returns:
            The connection; its owner is the record's handle. Only this method derives the
            owner from a record.

        Raises:
            RegistryDataError: If the recorded handle isn't a safe path component.
        """
        return TmuxConnection(transport, validate_handle_id(data["handle_id"]))

    @classmethod
    async def probe(cls, connection: TmuxConnection, locator: str) -> RuntimeStatus:
        """Inspect tmux and the original pane through a bounded positive-sentinel command.

        A session with the name but another tag, or none, is absent. One without a recorded pane is
        present, because nothing shows that its shell has ended.

        Args:
            connection: The transport and owner tag from `connect`.
            locator: The name of the tmux session.

        Returns:
            `RuntimeStatus.PRESENT` if the tmux session exists and its original pane hasn't ended;
            `RuntimeStatus.ABSENT` otherwise.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        return await cls._inspect(connection, locator, cls._pane_condition())

    @classmethod
    async def find_marked(cls, transport: Transport, host: str | None) -> list[MarkedRuntime]:
        """Find the tmux sessions that have `OWNER_OPTION`.

        Args:
            transport: The transport reaching the destination host.
            host: Not used; the transport reaches the tmux server.

        Returns:
            The sessions; empty if tmux isn't installed or has no server.

        Raises:
            SessionSetupError: If tmux fails or doesn't answer in time.
        """
        fields = f"#{{{OWNER_OPTION}}} #{{session_name}}"
        # tmux exits with 1 if it has no server.
        listing = (
            f"{shlex.join([cls.executable, '-u', 'list-sessions', '-F', fields])} 2>/dev/null "
            '|| [ "$?" -eq 1 ]'
        )
        command = f"if {has_program(cls.executable)}; then {cls.bounded(listing)}; fi"
        try:
            output = await transport.run(command)
        except TransportError as exc:
            msg = "tmux could not list its sessions"
            raise SessionSetupError(msg) from exc
        found: list[MarkedRuntime] = []
        for line in output.splitlines():
            handle_id, _, name = line.partition(" ")
            if not handle_id:
                continue
            problem = None
            try:
                cls.validate_session_name(name)
            except SessionSetupError as exc:
                # No command could target it, so it would look absent, and not be ended.
                problem = str(exc)
            data = {"session_name": name, "workspace": ""}
            found.append(MarkedRuntime(handle_id, name, data, problem))
        return found

    @classmethod
    async def needs_kill(cls, connection: TmuxConnection, locator: str) -> bool:
        """Return whether the tmux session exists, which can outlive its original pane.

        Args:
            connection: The transport and owner tag from `connect`.
            locator: The name of the tmux session.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        return await cls._inspect(connection, locator) is RuntimeStatus.PRESENT

    @classmethod
    async def kill(
        cls,
        connection: TmuxConnection,
        locator: str,
        *,
        stop_timeout: int | None = None,
    ) -> None:
        """Kill one tmux session.

        Args:
            connection: The transport and owner tag from `connect`.
            locator: The name of the tmux session.
            stop_timeout: Not used; tmux kills a session at once.

        Raises:
            TransportError: If no session has exactly that name and tag, or tmux fails.
        """
        command = cls.targeted_command(locator, "kill-session", owner=connection.owner)
        await connection.transport.run(cls.bounded(command))

    @classmethod
    async def _find_process_sessions(cls, data: dict[str, Any], transport: Transport) -> list[int]:
        """Return the ID of the POSIX session of each pane.

        tmux runs each pane's process on a new terminal, so that process leads a session
        whose ID is its process ID. A dead pane is left out, because another process can
        have its ID by now.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Returns:
            A session ID for each live pane; empty if the tmux session is absent.

        Raises:
            TransportError: If the host has no `pgrep` or `pkill`, or tmux fails.
        """
        connection = await cls.connect(data, transport)
        locator = cls.recorded_locator(data)
        # Not `probe`: other panes can outlive the original one.
        if not await cls.needs_kill(connection, locator):
            return []
        # Checked first, because the processes can't be found once tmux is gone.
        needed = (cls.pgrep_executable, cls.pkill_executable)
        available = " && ".join(f"command -v {shlex.quote(name)} >/dev/null" for name in needed)
        missing = shlex.quote(
            f"diavlos: {' and '.join(needed)} are needed to kill child processes; "
            "use kill_children=False to leave them running"
        )
        panes = cls.targeted_command(
            locator, "list-panes", "-s", "-F", "#{?pane_dead,,#{pane_pid}}", owner=connection.owner
        )
        output = await transport.run(
            f"if {available}; then {panes}; else printf '%s\\n' {missing} >&2; exit 1; fi"
        )
        return [int(pid) for pid in output.split()]

    @classmethod
    async def _inspect(
        cls, connection: TmuxConnection, locator: str, condition: str | None = None
    ) -> RuntimeStatus:
        """Look for a session with exactly this name and tag, in one bounded command.

        Args:
            connection: The transport and owner tag from `connect`.
            locator: The name of the tmux session.
            condition: An optional shell test of the resolved session. One that fails it is absent.

        Returns:
            Whether the session is present or absent.

        Raises:
            SessionSetupError: If the inspection result can't be interpreted.
        """
        present = shlex.quote(f"{cls._present_sentinel}\\n")
        absent = shlex.quote(f"{cls._absent_sentinel}\\n")
        timeout = cls._bounded()
        matches = cls._identity_matches(locator, connection.owner)
        if condition is not None:
            matches = f"{matches} && {condition}"
        command = (
            f"{timeout_fallback(cls.timeout_executable)}"
            f"if {cls._resolve_session(locator, prefix=timeout)}; then "
            f"if {matches}; then printf {present}; "
            f"else printf {absent}; fi; "
            "else tmux_status=$?; "
            f'if [ "$tmux_status" -eq 1 ]; then printf {absent}; '
            'else exit "$tmux_status"; fi; fi'
        )
        status = (await connection.transport.run(command)).strip()
        if status == cls._present_sentinel:
            return RuntimeStatus.PRESENT
        if status == cls._absent_sentinel:
            return RuntimeStatus.ABSENT
        msg = f"Unexpected tmux runtime inspection result for {locator!r}"
        raise SessionSetupError(msg)

    @classmethod
    def _require_minimum_version(cls, version: str) -> None:
        """Reject a tmux version older than `minimum_version`.

        Args:
            version: The output of `tmux -V`, such as `tmux 3.4`.

        Raises:
            SessionSetupError: If the version is older than `minimum_version`.
        """
        _, needed = cls._read_version(version, cls.minimum_version)
        if needed is not None:
            msg = f"Diavlos needs tmux {needed} or later to tag its sessions; found {version!r}"
            raise SessionSetupError(msg)

    @classmethod
    def _resolve_session(cls, session_name: str, *, prefix: str = "") -> str:
        """Render a shell assignment storing the ID, name, and tag `=name:` finds.

        Args:
            session_name: The tmux session name.
            prefix: The command words placed before the tmux program, such as a timeout.

        Returns:
            The assignment; it fails if tmux fails, and on success the variable holds
            `<id> <name> <tag>`, with every field empty when no session matched.
        """
        target = shlex.quote(f"={session_name}:")
        # Without `-u`, tmux prints `_` for each byte of a name that the locale can't show.
        program = f"{prefix} {shlex.quote(cls.executable)}".lstrip()
        return (
            f"{cls._resolved_variable}=$({program} -u display-message -p -t {target} "
            f"'#{{session_id}} #{{session_name}} #{{{OWNER_OPTION}}}' 2>/dev/null)"
        )

    @classmethod
    def _find_pane(cls) -> str:
        """Render a command that prints the ID of the original pane of the resolved session.

        Returns:
            The shell command; it prints nothing if the pane is closed or its process has ended.
        """
        fields = shlex.quote(f"#{{{PANE_OPTION}}} #{{pane_id}} #{{pane_dead}}")
        return (
            f"{shlex.quote(cls.executable)} list-panes -s "
            f'-t "${{{cls._resolved_variable}%% *}}" -F {fields} '
            r"| sed -n 's/^\(%[0-9]*\) \1 0$/\1/p'"
        )

    @classmethod
    def _pane_condition(cls) -> str:
        """Render a condition that holds unless the original pane of the resolved session has ended.

        It looks on the whole server, because a user can move the pane to another tmux session.

        Returns:
            The shell condition. It exits the shell with an error if tmux doesn't answer.
        """
        program = f"{cls._bounded()} {shlex.quote(cls.executable)}"
        # As for the session itself, a status of 1 means that it is gone.
        return (
            f'{{ {cls._pane_variable}=$({program} show-options -qv -t "${{{cls._resolved_variable}'
            f'%% *}}" {PANE_OPTION} 2>/dev/null) && {{ [ -z "${cls._pane_variable}" ] || {{ '
            f"tmux_panes=$({program} list-panes -a -F '#{{pane_id}} #{{pane_dead}}' 2>/dev/null) "
            f'&& printf \'%s\\n\' "$tmux_panes" | grep -qx -e "${cls._pane_variable} 0"; }}; }} || '
            '{ tmux_status=$?; [ "$tmux_status" -eq 1 ] || exit "$tmux_status"; false; }; }'
        )

    @classmethod
    def _identity_matches(cls, session_name: str, owner: str) -> str:
        """Render a shell test that the resolved session has exactly this name and tag.

        A missing session resolves to empty fields, and a client name resolves to the
        client's session, so the name tmux reports is compared with the recorded one.
        A name holds no whitespace, so comparing `<name> <tag>` checks both at once.

        Args:
            session_name: The tmux session name.
            owner: The handle the session must be tagged with.

        Returns:
            The shell test.
        """
        expected = f"{session_name} {owner}"
        return f'[ "${{{cls._resolved_variable}#* }}" = {shlex.quote(expected)} ]'
