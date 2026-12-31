# SPDX-License-Identifier: Apache-2.0
"""What a session records about the processes that can outlive its runtime.

Only the running runtime leads to these processes, so their POSIX session IDs are recorded
before it is released, and a release that was interrupted can still kill them later. By then
the host may have given an ID to another process. The record therefore also says when the IDs
were seen: a POSIX session is still the recorded one if a process in it is older than that,
because an ID isn't given away while a process of its session runs.
"""

import logging
import re
import shlex
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple, cast

from diavlos.exceptions import SessionSetupError
from diavlos.host_fallbacks import (
    HAS_PROC,
    IS_MACOS,
    has_program,
    seen_now_command,
    still_running_command,
)
from diavlos.transport import Transport

logger = logging.getLogger(__name__)

PROCESS_SESSIONS_FIELD = "process_sessions"

TERMINAL_FIELD = "terminal"

SESSION_VARIABLE = "DIAVLOS_SESSION"
"""The environment variable that holds the handle in a session whose runtime sets no other mark."""

_VARIABLE = re.compile(r"[A-Z_]+")
_VALUE_END = re.compile(r"[A-Za-z0-9_.,-]+")

_BOOT_ID = "/proc/sys/kernel/random/boot_id"


def processes_to_kill() -> dict[str, Any]:
    """Return session data saying that processes are to be killed that aren't known yet."""
    return {PROCESS_SESSIONS_FIELD: ProcessSessions().to_dict()}


def _stat_fields(pid: str) -> str:
    """Render printing the fields of `/proc/<pid>/stat` from the third, the state, on.

    The second can hold spaces and parentheses, so fields are counted from after its end. The 20th
    of those left is when the process started, in clock ticks since the host booted.

    Args:
        pid: A shell expression for the process ID.
    """
    return f"sed 's/.*) //' \"/proc/{pid}/stat\" 2>/dev/null"


def _start_ticks(pid: str) -> str:
    """Render reading when a process started, in clock ticks since the host booted.

    Args:
        pid: A shell expression for the process ID.
    """
    return f"{_stat_fields(pid)} | cut -d ' ' -f 20"


class ProcessSessions(NamedTuple):
    """POSIX session IDs, and when they were seen to belong to a runtime.

    Attributes:
        ids: The session IDs. Empty if none is known, or all their processes are gone.
        boot_id: The boot of the host during which they were seen.
        seen_at: The time from that boot until they were seen, in the unit in which the host
            reports the start of a process: clock ticks on Linux.
    """

    ids: tuple[int, ...] = ()
    boot_id: str = ""
    seen_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible record."""
        return {"ids": list(self.ids), "boot_id": self.boot_id, "seen_at": self.seen_at}

    @classmethod
    def from_record(cls, raw: object) -> "ProcessSessions":
        """Validate a persisted record.

        Args:
            raw: The persisted record.

        Raises:
            SessionSetupError: If the record is malformed. An ID below 2 is refused: to
                `pkill`, 0 means the session that it runs in itself.
        """
        if isinstance(raw, Mapping):
            record = cast("Mapping[str, object]", raw)
            ids, boot_id, seen_at = (record.get(key) for key in ("ids", "boot_id", "seen_at"))
            if isinstance(ids, list) and isinstance(boot_id, str) and type(seen_at) is int:
                values = cast("list[object]", ids)
                numbers = tuple(value for value in values if type(value) is int and value > 1)
                if len(numbers) == len(values):
                    return cls(numbers, boot_id, seen_at)
        msg = "Invalid persisted process sessions"
        raise SessionSetupError(msg)

    @classmethod
    async def seen_now(cls, transport: Transport, ids: Sequence[int]) -> "ProcessSessions":
        """Return a record of session IDs whose processes are running now.

        Args:
            transport: The transport reaching the host of the processes.
            ids: The session IDs.

        Raises:
            TransportError: If the host doesn't tell its boot or the start of a process.
        """
        missing = shlex.quote(
            "diavlos: Linux /proc or macOS is needed to kill child processes; "
            "use kill_children=False to leave them running"
        )
        with_proc = (
            f"cat {_BOOT_ID} && seen_at=$({_start_ticks('$$')}) && "
            '[ "$seen_at" -gt 0 ] && printf "%s\\n" "$seen_at"'
        )
        output = await transport.run(
            f"{{ {seen_now_command(with_proc=with_proc)}; }} || "
            f"{{ printf '%s\\n' {missing} >&2; exit 1; }}"
        )
        boot_id, seen_at = output.split()
        return cls(tuple(ids), boot_id, int(seen_at))

    async def still_running(self, transport: Transport, pgrep: str, *, mark: str = "") -> list[int]:
        """Return the recorded sessions, at least one, that still have a process of their own.

        A session of which only younger processes are left can't be told from another one
        with its ID, so it is left alone and logged.

        Args:
            transport: The transport reaching the host of the processes.
            pgrep: The `pgrep` program.
            mark: An extended regular expression. A younger process, too, belongs to the recorded
                session if this matches a variable of its environment. Empty for none.

        Raises:
            TransportError: If the processes can't be looked up.
        """
        ids = " ".join(map(str, self.ids))
        marked = (
            "{ tr '\\0' '\\n' <\"/proc/$child_pid/environ\" | "
            f"grep -qE -e {shlex.quote(mark)}; }} 2>/dev/null && child_is=same; "
        )
        with_proc = (
            f"boot_id=$(cat {_BOOT_ID}) || exit 1; "
            f'[ "$boot_id" = {shlex.quote(self.boot_id)} ] || exit 0; '
            f"for child_sid in {ids}; do "
            f'child_pids=$({shlex.quote(pgrep)} -s "$child_sid"); child_rc=$?; '
            'if [ "$child_rc" -gt 1 ]; then exit "$child_rc"; fi; '
            'if [ "$child_rc" -eq 1 ]; then continue; fi; '
            'printf "%s\\n" "$child_pids" | { child_is=; while read -r child_pid; do '
            f"child_stat=$({_stat_fields('$child_pid')}); "
            # A process that has ended but wasn't reaped has no environment to tell it by.
            "case $child_stat in ''|Z*|X*) continue ;; esac; : \"${child_is:=other}\"; "
            "started=$(printf '%s\\n' \"$child_stat\" | cut -d ' ' -f 20); "
            f'if [ "$started" -le {self.seen_at} ]; then child_is=same; fi; '
            f"{marked if mark else ''}"
            'done; [ -z "$child_is" ] || printf "%s %s\\n" "$child_is" "$child_sid"; }; done'
        )
        output = await transport.run(
            still_running_command(self.boot_id, self.seen_at, ids, mark=mark, with_proc=with_proc)
        )
        found = [line.split() for line in output.splitlines()]
        if others := [sid for state, sid in found if state == "other"]:
            logger.warning(
                "Left the processes in sessions %s running: they may not be the recorded ones",
                ", ".join(others),
            )
        return [int(sid) for state, sid in found if state == "same"]


class Terminal(NamedTuple):
    """The POSIX session of a runtime's shell, and what marks the processes in it.

    A process that outlives the shell can be younger than the look at the session. Its environment
    then tells it from a process of a later session with the same ID.

    Attributes:
        seen: The POSIX session, as it was seen after the runtime started.
        variable: The name of an environment variable that every process in it inherits.
        value_end: The end of the value, which no other session of the same boot has.
    """

    seen: ProcessSessions
    variable: str
    value_end: str

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible record."""
        return self.seen.to_dict() | {"variable": self.variable, "value_end": self.value_end}

    @classmethod
    def from_record(cls, raw: object) -> "Terminal":
        """Validate a persisted record.

        Args:
            raw: The persisted record.

        Raises:
            SessionSetupError: If the record is malformed.
        """
        seen = ProcessSessions.from_record(raw)
        record = cast("Mapping[str, object]", raw)
        variable, value_end = record.get("variable"), record.get("value_end")
        if (
            len(seen.ids) == 1
            and isinstance(variable, str)
            and _VARIABLE.fullmatch(variable)
            and isinstance(value_end, str)
            and _VALUE_END.fullmatch(value_end)
        ):
            return cls(seen, variable, value_end)
        msg = "Invalid persisted terminal"
        raise SessionSetupError(msg)

    @classmethod
    async def see(
        cls, transport: Transport, lookup: str, pgrep: str, variable: str = SESSION_VARIABLE
    ) -> "Terminal | None":
        """Look at the terminal of a runtime that has just started.

        Args:
            transport: The transport reaching the host of the runtime.
            lookup: The shell command that prints the ID of the POSIX session and the end of the
                value of the variable.
            pgrep: The `pgrep` program.
            variable: The name of the variable.

        Returns:
            The terminal, or `None` if the shell has already ended, or if the host lacks what a
            release needs to find the processes.

        Raises:
            TransportError: If the host can't be reached.
        """
        with_proc = f"cat {_BOOT_ID} && {_start_ticks('$$')}"
        output = await transport.run(
            f"if {has_program(pgrep)} && {{ {HAS_PROC} || {IS_MACOS}; }}; then "
            f"terminal_found=$( {lookup} ) && "
            f"terminal_seen=$( {seen_now_command(with_proc=with_proc)} ) && "
            'printf "%s\\n" "$terminal_found" "$terminal_seen"; fi 2>/dev/null || :'
        )
        try:
            terminal_id, value_end, boot_id, seen_at = output.split()
            seen = ProcessSessions((int(terminal_id),), boot_id, int(seen_at))
        except ValueError:
            logger.debug("Can't tell the terminal of a new session")
            return None
        return cls(seen, variable, value_end)

    async def still_running(self, transport: Transport, pgrep: str) -> list[int]:
        """Return the POSIX session if a process of the terminal is left in it, as a list.

        Args:
            transport: The transport reaching the host of the processes.
            pgrep: The `pgrep` program.

        Raises:
            TransportError: If the processes can't be looked up.
        """
        value_end = self.value_end.replace(".", "[.]")
        # The value can have a start that isn't recorded, such as the socket in `TMUX`.
        start = "" if self.variable == SESSION_VARIABLE else ".*,"
        return await self.seen.still_running(
            transport, pgrep, mark=f"^{self.variable}={start}{value_end}$"
        )
