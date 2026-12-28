# SPDX-License-Identifier: Apache-2.0
"""What a session records about the processes that can outlive its runtime.

Only the running runtime leads to these processes, so their POSIX session IDs are recorded
before it is released, and a release that was interrupted can still kill them later. By then
the host may have given an ID to another process. The record therefore also says when the IDs
were seen: a POSIX session is still the recorded one if a process in it is older than that,
because an ID isn't given away while a process of its session runs.
"""

import logging
import shlex
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple, cast

from diavlos.exceptions import SessionSetupError
from diavlos.host_fallbacks import HAS_PROC, seen_now_command, still_running_command
from diavlos.transport import Transport

logger = logging.getLogger(__name__)

PROCESS_SESSIONS_FIELD = "process_sessions"

_BOOT_ID = "/proc/sys/kernel/random/boot_id"


def processes_to_kill() -> dict[str, Any]:
    """Return session data saying that processes are to be killed that aren't known yet."""
    return {PROCESS_SESSIONS_FIELD: ProcessSessions().to_dict()}


def _start_ticks(pid: str) -> str:
    """Render reading when a process started, in clock ticks since the host booted.

    It is the 22nd field of `stat`. The second can hold spaces and parentheses, so fields are
    counted from after its end.

    Args:
        pid: A shell expression for the process ID.
    """
    return f"sed 's/.*) //' \"/proc/{pid}/stat\" 2>/dev/null | cut -d ' ' -f 20"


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
        output = await transport.run(
            f"{{ if ! {HAS_PROC}; then {seen_now_command()}; else "
            f"cat {_BOOT_ID} && seen_at=$({_start_ticks('$$')}) && "
            '[ "$seen_at" -gt 0 ] && printf "%s\\n" "$seen_at"; fi; } || '
            f"{{ printf '%s\\n' {missing} >&2; exit 1; }}"
        )
        boot_id, seen_at = output.split()
        return cls(tuple(ids), boot_id, int(seen_at))

    async def still_running(self, transport: Transport, pgrep: str) -> list[int]:
        """Return the recorded sessions, at least one, that still have a process of their own.

        A session of which only younger processes are left can't be told from another one
        with its ID, so it is left alone and logged.

        Args:
            transport: The transport reaching the host of the processes.
            pgrep: The `pgrep` program.

        Raises:
            TransportError: If the processes can't be looked up.
        """
        ids = " ".join(map(str, self.ids))
        on_macos = still_running_command(self.boot_id, self.seen_at, ids)
        output = await transport.run(
            f"if ! {HAS_PROC}; then {on_macos}; exit $?; fi; "
            f"boot_id=$(cat {_BOOT_ID}) || exit 1; "
            f'[ "$boot_id" = {shlex.quote(self.boot_id)} ] || exit 0; '
            f"for child_sid in {ids}; do "
            f'child_pids=$({shlex.quote(pgrep)} -s "$child_sid"); child_rc=$?; '
            'if [ "$child_rc" -gt 1 ]; then exit "$child_rc"; fi; '
            'if [ "$child_rc" -eq 1 ]; then continue; fi; '
            'printf "%s\\n" "$child_pids" | { child_is=other; while read -r child_pid; do '
            f"started=$({_start_ticks('$child_pid')}); "
            f'if [ -n "$started" ] && [ "$started" -le {self.seen_at} ]; then child_is=same; fi; '
            'done; printf "%s %s\\n" "$child_is" "$child_sid"; }; done'
        )
        found = [line.split() for line in output.splitlines()]
        if others := [sid for state, sid in found if state == "other"]:
            logger.warning(
                "Left the processes in sessions %s running: they may not be the recorded ones",
                ", ".join(others),
            )
        return [int(sid) for state, sid in found if state == "same"]
