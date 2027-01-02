# SPDX-License-Identifier: Apache-2.0
"""Base class for the backend runtimes that sessions start, inspect, and release.

A `Runtime` operates on registry records, never on a live session object, so an interrupted
creation can be cleaned up without rebuilding the session that started it.
"""

import logging
import re
import shlex
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, ClassVar, NamedTuple

from diavlos.concurrency import SETTLE_SECONDS
from diavlos.exceptions import SessionSetupError
from diavlos.forward.models import ResolvedForward, ResolvedReverseForward
from diavlos.host_fallbacks import (
    HAS_PROC,
    IS_MACOS,
    PERL,
    has_program,
    kill_sessions_command,
    proc_now_command,
    proc_or,
    timeout_fallback,
)
from diavlos.mount.models import ResolvedMount
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import OwnedResource, ResourceState, parse_owned_resource
from diavlos.registry.schema import validate_stop_timeout
from diavlos.session_root import session_root_path, validate_session_root_parent
from diavlos.tools import Feature, ToolStatus
from diavlos.transport import Transport

from .process_sessions import SESSION_VARIABLE, TERMINAL_FIELD, ProcessSessions, Terminal

logger = logging.getLogger(__name__)


def recorded_stop_timeout(data: dict[str, Any]) -> int | None:
    """Return the stop timeout in seconds from session data, or `None` if it has none.

    Args:
        data: The session data from the registry record.

    Returns:
        The recorded timeout in seconds, or `None`.

    Raises:
        SessionSetupError: If the recorded timeout isn't a non-negative integer.
    """
    if "stop_timeout" not in data:
        return None
    try:
        return validate_stop_timeout(data["stop_timeout"])
    except ValueError as exc:
        raise SessionSetupError(str(exc)) from exc


TIMED_OUT_STATUSES = frozenset({124, 143})
"""The statuses with which `timeout` reports that the time ran out: 143 is that of BusyBox."""

TIMED_OUT_PATTERN = f"({'|'.join(map(str, sorted(TIMED_OUT_STATUSES)))})"
"""The same as a pattern of a shell `case`, with both parentheses.

Without the first one, bash 3.2, the `sh` of macOS, can't read the `case` in a `$(...)`.
"""


def seconds_for_each(transport: Transport, waits: int = 1, *, most: int) -> int:
    """Return the limit of each wait in a command, so that all of them fit the limit of the command.

    A wait that runs out then ends with an answer of the host, which says what didn't answer. If
    the transport ends the command first, the host itself seems not to answer.

    Args:
        transport: The transport that runs the command.
        waits: The number of waits, one after the other.
        most: The limit of a wait if there is enough time.

    Returns:
        The whole seconds, at least one.
    """
    limit = transport.call_time_limit()
    if limit is None:
        return most
    return max(1, min(most, int(limit / (waits + 1))))


class RuntimeStatus(StrEnum):
    """Positively observed runtime presence."""

    PRESENT = "present"
    ABSENT = "absent"


class MarkedRuntime(NamedTuple):
    """A runtime that carries the handle of a session.

    Attributes:
        handle_id: The text of the mark, which can be anything.
        name: The name of the runtime, or `None` if it has none.
        data: The session data that the backend needs to release it.
        problem: The reason why it can't be released safely, or `None`.
        status: The status, if the search already tells it; `None` if a probe has to.
    """

    handle_id: str
    name: str | None
    data: dict[str, Any]
    problem: str | None = None
    status: RuntimeStatus | None = None


class Runtime(ABC):
    """Base class that drives one backend's runtime for a single session.

    Attributes:
        session_type: The name of the session type this runtime backs: a `SessionType`, or the name
            a custom backend registers with `register_session_type`.
        stages_mounts: `True` if the backend has a mount namespace of its own; `False` otherwise. If
            `True`, each mount is made in the session root, and `acquire` binds it at its target.
        acquire_grace: The number of seconds a cancelled creation still waits for `acquire()` to
            end, so that what it started can be found and released, or `None` to wait however long
            it takes, for a start that nothing can stop.
        publishes_ports: `True` if the backend has a network of its own; `False` otherwise. If
            `True`, the runtime makes the port of a forward reachable at a host port, in
            `bind_forwards`.
        locator_key: The field naming the runtime inside its ownership record.
        label: A noun used in error messages, such as `tmux runtime`.
        features: What sessions of this backend can do.
        executable: The program that drives this backend. Sessions of this backend read it too, so
            one override in a subclass, or one assignment on the class, points every command at a
            known path. The session record doesn't hold it, and `probe` and `kill` read it from the
            class. If it changes while sessions exist, `reconcile()` probes their runtimes through a
            program that didn't start them.
        timeout_executable: The program that limits how long an inspection command runs.
        pgrep_executable: The program that finds processes.
        pkill_executable: The program that signals processes.
    """

    session_type: ClassVar[str]
    stages_mounts: ClassVar[bool] = False
    publishes_ports: ClassVar[bool] = False
    acquire_grace: ClassVar[float | None] = SETTLE_SECONDS
    locator_key: ClassVar[str]
    label: ClassVar[str]
    features: ClassVar[frozenset[Feature]] = frozenset()
    executable: ClassVar[str]
    timeout_executable: ClassVar[str] = "timeout"
    pgrep_executable: ClassVar[str] = "pgrep"
    pkill_executable: ClassVar[str] = "pkill"
    _present_sentinel: ClassVar[str]
    _absent_sentinel: ClassVar[str]
    """What an inspection command prints, for a backend that uses `_print_status`."""
    _runtime_timeout_seconds: ClassVar[int] = 5
    _child_stop_seconds: ClassVar[int] = 2
    """Seconds that child processes have to exit on `SIGTERM` if no stop timeout is recorded."""
    _child_poll_seconds: ClassVar[float] = 0.1
    _child_kill_seconds: ClassVar[int] = 2
    """Seconds that child processes get after `SIGKILL` to exit."""

    host: str | None = None
    """Host the runtime lives on, or `None` for the local machine."""

    may_still_start: bool = False
    """`True` once `acquire()` has failed although the runtime can still start later. The creation
    then keeps its record, because a rollback now could miss the runtime."""

    def __init__(
        self,
        transport: Transport,
        registry: SessionRegistry,
        *,
        session_root_parent: str | None = None,
    ) -> None:
        """Initialize the runtime's execution and persistence dependencies.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            session_root_parent: The absolute directory on the destination host that holds the
                session root, or `None` for `/tmp`.

        Raises:
            ValueError: If `session_root_parent` isn't a usable absolute path.
        """
        self.transport = transport
        self.registry = registry
        self._terminal: Terminal | None = None
        self.session_root_parent = (
            None
            if session_root_parent is None
            else validate_session_root_parent(session_root_parent)
        )

    def session_root(self, handle_id: str) -> PurePosixPath:
        """Return the session root of the session that this runtime is created for.

        Args:
            handle_id: The preallocated session handle.

        Returns:
            The path on the destination host.
        """
        return session_root_path(handle_id, self.session_root_parent)

    @classmethod
    def check_command(cls) -> str | None:
        """Return the shell snippet that checks this backend's tool on a host.

        The check runs the snippet with `sh -c` and a time limit, and passes its output to
        `read_check`. A backend uses this method or `check_service`, not both.

        Returns:
            The snippet, or `None` if this backend takes no part in the shell check.
        """
        return None

    @classmethod
    def read_check(cls, output: str) -> ToolStatus:
        """Read the output of the snippet from `check_command`.

        Args:
            output: The output of the snippet, if it exited with 0.

        Returns:
            The status of the tool.

        Raises:
            NotImplementedError: If the backend has no shell check.
        """
        raise NotImplementedError

    @classmethod
    async def check_service(cls, host: str | None) -> ToolStatus | None:
        """Check a tool that no shell command can check, such as a daemon behind an SDK.

        A backend uses this method or `check_command`, not both. The status that this method returns
        replaces the one of the shell check.

        Args:
            host: The host string, such as `user@address`, or `None` for the local machine.

        Returns:
            The status of the tool, or `None` if this backend has no such check.
        """
        return None

    async def preflight(self) -> None:
        """Reject a creation that can't succeed, before anything external changes."""

    async def check_staged_mounts(self) -> None:
        """Reject mounts that the runtime couldn't see, before any is made.

        Called only if the session has mounts, or takes some later. Only a backend with a mount
        namespace of its own, such as Docker, needs it.
        """

    @property
    @abstractmethod
    def locator(self) -> str:
        """The locator this creation intends to own, known before it starts.

        Returns:
            The locator, such as a tmux session name or a dtach socket path.
        """

    def bind_forwards(self, forwards: Sequence[ResolvedForward]) -> list[ResolvedForward]:
        """Take the forwards this session owns, before the runtime is started.

        Only a backend that must publish a port itself, such as Docker, needs these. For
        the others, a tunnel carries the forward and the runtime has no part in it.

        Args:
            forwards: The forwards already resolved to their local ports.

        Returns:
            The forwards, each pointed at where this runtime makes its port reachable.
        """
        return list(forwards)

    async def connect_forwards(self, forwards: Sequence[ResolvedForward]) -> list[ResolvedForward]:
        """Point the forwards at where the started runtime makes their ports reachable.

        Only a backend that learns this as it starts, such as a Docker host choosing the
        ports it publishes, changes them.

        Args:
            forwards: The forwards returned by `bind_forwards`.

        Returns:
            The forwards, ready to establish.
        """
        return list(forwards)

    async def connect_reverse_forwards(
        self, forwards: Sequence[ResolvedReverseForward]
    ) -> list[ResolvedReverseForward]:
        """Point reverse forwards at the address where the started runtime reaches its host.

        Only a backend with a network of its own, such as Docker, changes them. The others
        reach the session host's loopback address, where a tunnel listens.

        Args:
            forwards: The reverse forwards resolved for this session.

        Returns:
            The reverse forwards, ready to establish.
        """
        return list(forwards)

    @classmethod
    async def check_reverse_forward(
        cls, transport: Transport, forward: ResolvedReverseForward
    ) -> None:
        """Confirm the started runtime can reach an opened reverse forward.

        Args:
            transport: The transport reaching the session's host.
            forward: A reverse forward, open on the session's host.
        """

    @property
    def takes_late_mounts(self) -> bool:
        """Whether mounts added once the runtime runs need a directory bound at creation.

        Returns:
            Always `False` in the base class; only a backend with a mount namespace of its own needs
            one.
        """
        return False

    def bind_late_mounts(self, host_directory: str) -> None:
        """Take the host directory that holds mounts added once the runtime runs.

        Only a backend with a mount namespace of its own, such as Docker, needs this
        directory. The others see a mount as soon as it is made on the host.

        Args:
            host_directory: The directory on the destination host, already created.
        """

    def mark_acquiring(self, handle_id: str) -> None:
        """Record that acquiring the runtime is about to start.

        Args:
            handle_id: The owning session handle.
        """
        self.persist(self.registry, handle_id, OwnedResource(self.locator, ResourceState.ACQUIRING))

    def activation_payload(self, locator: str) -> dict[str, Any]:
        """Return the session data recorded when the runtime becomes usable.

        Args:
            locator: The locator returned by `acquire`.

        Returns:
            The session-data fields marking the runtime owned.
        """
        payload = self.activation_data() | {
            "runtime": OwnedResource(locator, ResourceState.OWNED).to_dict(self.locator_key)
        }
        if self._terminal is not None:
            payload[TERMINAL_FIELD] = self._terminal.to_dict()
        return payload

    @abstractmethod
    def plan(self, handle_id: str) -> dict[str, Any]:
        """Return complete provisional session data for a new session.

        The data is recorded before any external resource is touched, so it must name
        everything a later cleanup would need to release.

        Args:
            handle_id: The preallocated session handle.

        Returns:
            The session data matching the backend's registry schema.
        """

    @abstractmethod
    async def acquire(self, handle_id: str, mounts: Sequence[ResolvedMount]) -> str:
        """Start the runtime and return its locator.

        Args:
            handle_id: The owning session handle, already recorded as creating.
            mounts: The mounts already prepared for this session, for runtimes that must bind them
                when they start.

        Returns:
            The locator naming the started runtime.

        Raises:
            SessionSetupError: If the tool refused to start the runtime. After a complete rollback,
                automatic creation then tries the next type. It also does so after a
                `TransportError` with an exit code. Any other exception stops it, because the
                runtime may still start. Don't turn a lost connection into this error. If the
                runtime can start after a rollback has looked for it, set `may_still_start` too.
        """

    def activation_data(self) -> dict[str, Any]:
        """Return backend data learned while acquiring, merged in on activation.

        Returns:
            The session-data fields to record, empty for a runtime that learns nothing.
        """
        return {}

    @classmethod
    async def connect(cls, data: dict[str, Any], transport: Transport) -> Any:
        """Open the connection a record-level operation needs to reach this backend.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Returns:
            The connection passed to `probe` and `kill`; the transport by default.
        """
        return transport

    @classmethod
    async def close(cls, connection: Any) -> None:
        """Release a connection opened by `connect`.

        Args:
            connection: The connection to close.
        """

    @classmethod
    @asynccontextmanager
    async def connection(cls, data: dict[str, Any], transport: Transport) -> AsyncGenerator[Any]:
        """Open a connection for the duration of a record-level operation.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Yields:
            The connection from `connect`, closed when the block exits.
        """
        opened = await cls.connect(data, transport)
        try:
            yield opened
        finally:
            await cls.close(opened)

    @classmethod
    @abstractmethod
    async def probe(cls, connection: Any, locator: str) -> RuntimeStatus:
        """Inspect one runtime without changing it.

        Args:
            connection: The connection from `connect`.
            locator: The locator naming the runtime.

        Returns:
            The observed runtime status.
        """

    @classmethod
    async def needs_kill(cls, connection: Any, locator: str) -> bool:
        """Return whether a release has to stop the runtime.

        Override this method if something of the runtime can still run when `probe` no longer finds
        it, because a release must end that too.

        Args:
            connection: The connection from `connect`.
            locator: The locator naming the runtime.

        Returns:
            `True` if `kill` has to run.
        """
        return await cls.probe(connection, locator) is RuntimeStatus.PRESENT

    @classmethod
    @abstractmethod
    async def kill(cls, connection: Any, locator: str, *, stop_timeout: int | None = None) -> None:
        """Stop one runtime for which `needs_kill` returned `True`.

        The call returns only once nothing that `needs_kill` finds is left, so release can
        then remove what the runtime used. It raises if it can't confirm that.

        Args:
            connection: The connection from `connect`.
            locator: The locator naming the runtime.
            stop_timeout: The recorded number of seconds the runtime has to exit before it is
                forcibly killed; `None` for the backend's default. A backend that kills at once
                ignores it.
        """

    @classmethod
    async def find_marked(cls, transport: Transport, host: str | None) -> list[MarkedRuntime]:
        """Find every runtime on a host that carries the handle of a Diavlos session.

        It changes nothing, and needs no record. The mark doesn't tell which registry holds the
        session, if any. Diavlos calls it only for tmux and Docker, not for a custom backend.

        Args:
            transport: The transport reaching the destination host.
            host: The host string, such as `user@address`, or `None` for the local machine.

        Returns:
            The runtimes; always empty in the base class, for a backend that marks none.

        Raises:
            SessionSetupError: If the backend can't be asked.
        """
        return []

    @classmethod
    def recorded_locator(cls, data: dict[str, Any]) -> str:
        """Return the locator that names the runtime in session data.

        Args:
            data: The session data from the registry record.

        Returns:
            The locator `probe` and `kill` take.
        """
        return str(data[cls.locator_key])

    @classmethod
    async def status(cls, data: dict[str, Any], transport: Transport) -> RuntimeStatus:
        """Inspect the runtime described by registry data.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Returns:
            The observed runtime status.

        Raises:
            SessionSetupError: If the probe raises a `ValueError` or `KeyError`. A caller takes
                those for unusable data, which `Diavlos.reconcile()` releases.
        """
        locator = cls.recorded_locator(data)
        async with cls.connection(data, transport) as connection:
            try:
                return await cls.probe(connection, locator)
            except (ValueError, KeyError) as exc:
                msg = f"Could not inspect {cls.label} {locator!r}"
                raise SessionSetupError(msg) from exc

    @classmethod
    async def release(
        cls,
        transport: Transport,
        registry: SessionRegistry,
        handle_id: str,
        data: dict[str, Any],
    ) -> None:
        """Idempotently release the runtime recorded for a session.

        Only a runtime that the record shows as acquiring or owned is stopped. Data without
        a `runtime` field counts as owned. The registry record, if there is one, is then
        marked released, so a repeated release does nothing.

        Args:
            transport: The transport reaching the destination host.
            registry: The registry holding the session record.
            handle_id: The owning session handle.
            data: The session data from the registry record.

        Raises:
            SessionSetupError: If the recorded ownership metadata or stop timeout is malformed, or
                the runtime can't be inspected.
        """
        runtime = cls._recorded_runtime(data)
        if runtime.state is ResourceState.RELEASED:
            return
        if runtime.needs_release:
            stop_timeout = recorded_stop_timeout(data)
            async with cls.connection(data, transport) as connection:
                if await cls.needs_kill(connection, runtime.locator):
                    logger.debug(
                        "Stopping %s %r of session %r", cls.label, runtime.locator, handle_id
                    )
                    await cls.kill(connection, runtime.locator, stop_timeout=stop_timeout)
                else:
                    logger.debug(
                        "The %s %r of session %r is already gone",
                        cls.label,
                        runtime.locator,
                        handle_id,
                    )
        cls.persist(registry, handle_id, runtime.released())

    @classmethod
    def _recorded_runtime(cls, data: dict[str, Any]) -> OwnedResource:
        """Return the runtime in session data, which counts as owned without a `runtime` field.

        Args:
            data: The session data from the registry record.

        Raises:
            SessionSetupError: If the recorded ownership metadata is malformed.
        """
        raw = data.get("runtime")
        if raw is None:
            return OwnedResource(cls.recorded_locator(data), ResourceState.OWNED)
        return parse_owned_resource(raw, cls.locator_key, cls.label)

    @classmethod
    def _tool_snippet(cls, version_argument: str, *helpers: str) -> str:
        """Render the check of a program and of what its sessions need.

        Args:
            version_argument: The argument with which the program prints its version.
            *helpers: The programs that are needed besides those of every shell backend.

        Returns:
            A snippet that prints `missing <name>` for each absent program, and otherwise the
            version text.
        """
        programs = (cls.executable, "base64", "find", cls.pgrep_executable, cls.pkill_executable)
        tests = [(name, has_program(name)) for name in (*programs, *helpers)]
        tests.append(("process information", f"{{ {HAS_PROC} || [ -x {PERL} ]; }}"))
        checks = "".join(
            f"{test} || {{ printf '%s\\n' {shlex.quote(f'missing {name}')}; absent=1; }}; "
            for name, test in tests
        )
        version = f"{shlex.quote(cls.executable)} {version_argument} 2>&1"
        return f'absent=; {checks}[ -n "$absent" ] || exec {version}'

    @classmethod
    def _read_version(
        cls, text: str, minimum: tuple[int, int] | None
    ) -> tuple[re.Match[str] | None, str | None]:
        """Find the first version in a text, and compare it with the oldest usable one.

        Args:
            text: The output of the program for its version.
            minimum: The oldest usable version, or `None` for any.

        Returns:
            The match, whose first two groups are the major and the minor version, or `None` if the
            text names no `<major>.<minor>`. Then `minimum` as text if the version is older, or
            `None`.
        """
        match = re.search(r"([0-9]+)\.([0-9]+)[^\s,]*", text)
        if match is None or minimum is None or (int(match[1]), int(match[2])) >= minimum:
            return match, None
        return match, ".".join(map(str, minimum))

    @classmethod
    def _tool_status(cls, output: str, minimum: tuple[int, int] | None) -> ToolStatus:
        """Read the output of `_tool_snippet`.

        A version that names no `<major>.<minor>` is accepted.

        Args:
            output: The output of the snippet.
            minimum: The oldest usable version, or `None` for any.

        Returns:
            The status of the tool.
        """
        missing = [
            line.removeprefix("missing ")
            for line in output.splitlines()
            if line.startswith("missing ")
        ]
        match, needed = cls._read_version(output, minimum)
        version = None
        reason = None
        if cls.executable in missing:
            reason = "not installed"
        elif missing:
            reason = f"needs {', '.join(missing)}"
        elif match is not None:
            version = match[0]
            if needed is not None:
                reason = f"needs {needed} or later"
        return ToolStatus(cls.session_type, version, cls.features, reason)

    @classmethod
    def own_processes_command(cls, pattern: str) -> str:
        """Build a bounded command that prints the ID of each matching process of this user.

        Every local user can see a command line in the process list, and start a process whose
        command line matches the same pattern. Such a process must not count, or it would look
        like a runtime that no release can end. The user is read from `/proc`, because the
        `pgrep` of BusyBox can't select by user. macOS has no `/proc`, but its `pgrep` can.

        Args:
            pattern: An extended regular expression for the whole command line. It must not match
                itself, because the shell that runs the command carries it.

        Returns:
            A command that exits 0 if a process matches, 1 if none does, and any other status if the
            lookup failed. It starts with `(`, so put a space after `$(`.
        """
        pgrep = cls._bounded(cls.pgrep_executable)
        matching = f"-f -- {shlex.quote(pattern)}"
        # On Linux without `/proc`, a running process would look absent.
        without_proc = (
            f"{IS_MACOS} || exit 125; "
            # Without `-a`, it leaves out the processes that Diavlos itself runs in.
            f'{pgrep} -a -U "$own_uid" {matching}'
        )
        with_proc = (
            f"own_found=$({pgrep} {matching}) || exit $?; "
            'printf "%s\\n" "$own_found" | { own_rc=1; while read -r own_pid; do '
            'if grep -qs "^Uid:[[:space:]]*${own_uid}[[:space:]]" "/proc/$own_pid/status"; '
            'then echo "$own_pid"; own_rc=0; '
            # A failed check of a process that still runs must not make it look absent.
            'elif [ "$?" -ne 1 ] && [ -e "/proc/$own_pid" ]; then exit 125; fi; done; '
            'exit "$own_rc"; }'
        )
        return (
            f"( {timeout_fallback(cls.timeout_executable)}own_uid=$(id -u) || exit 125; "
            f"{proc_or(with_proc, without_proc)} )"
        )

    @classmethod
    def _print_status(cls, status: RuntimeStatus) -> str:
        """Render printing the sentinel of a status, which `_read_status` reads.

        Args:
            status: The status that the command found.
        """
        present = status is RuntimeStatus.PRESENT
        sentinel = cls._present_sentinel if present else cls._absent_sentinel
        return "printf " + shlex.quote(f"{sentinel}\\n")

    @classmethod
    def _read_status(cls, output: str, locator: str) -> RuntimeStatus:
        """Read the sentinel that an inspection command printed.

        Args:
            output: The output of the command.
            locator: The locator naming the runtime.

        Returns:
            The observed runtime status.

        Raises:
            SessionSetupError: If the output is no sentinel.
        """
        status = output.strip()
        if status == cls._present_sentinel:
            return RuntimeStatus.PRESENT
        if status == cls._absent_sentinel:
            return RuntimeStatus.ABSENT
        msg = f"Unexpected {cls.label} inspection result for {locator!r}"
        raise SessionSetupError(msg)

    @classmethod
    def _bounded(cls, *command: str, seconds: int | None = None) -> str:
        """Render running a program within a time limit.

        Put `timeout_fallback` before it in the same shell.

        Args:
            command: The program and its arguments. More shell text can follow the result.
            seconds: The limit in seconds, or `None` for that of a probe.
        """
        seconds = cls._runtime_timeout_seconds if seconds is None else seconds
        return shlex.join([cls.timeout_executable, str(seconds), *command])

    @classmethod
    def signal_command(cls, pattern: str, name: str) -> str:
        """Build a command that signals each matching process of this user.

        `pkill` isn't used, because as root it would also signal the processes of other users.

        Args:
            pattern: The pattern, as for `own_processes_command`.
            name: The name of the signal, such as `TERM`.

        Returns:
            Shell statements that exit the shell with an error if the lookup or a signal fails. That
            no process matches, or that one has exited meanwhile, isn't an error.
        """
        gone = proc_or('[ ! -e "/proc/$signal_pid" ]', '! ps -p "$signal_pid" >/dev/null')
        return (
            f"signal_pids=$( {cls.own_processes_command(pattern)} ); signal_rc=$?; "
            'if [ "$signal_rc" -gt 1 ]; then exit "$signal_rc"; fi; '
            'printf "%s\\n" "$signal_pids" | while read -r signal_pid; do '
            f'[ -z "$signal_pid" ] || kill -s {name} "$signal_pid" || '
            f"{{ {gone}; }} || exit 1; done || exit $?"
        )

    @classmethod
    async def process_sessions(cls, data: dict[str, Any], transport: Transport) -> list[int]:
        """Return the IDs of the POSIX sessions that the runtime's processes belong to.

        A process keeps its session ID after the runtime ends, so `kill_process_sessions`
        can still find it. The runtime must be running, because only it leads to the IDs.

        Args:
            data: The session data from the registry record.
            transport: The transport reaching the destination host.

        Returns:
            The session IDs; empty if the session doesn't own a running runtime, or if stopping it
            stops every process in it, as removing a container does.

        Raises:
            SessionSetupError: If the recorded ownership metadata is malformed; nothing runs.
            TransportError: If the processes can't be looked up.
        """
        if not cls._recorded_runtime(data).needs_release:
            return []
        return await cls._find_process_sessions(data, transport)

    @classmethod
    async def _find_process_sessions(cls, data: dict[str, Any], transport: Transport) -> list[int]:
        """Look up the session IDs for `process_sessions`; none by default.

        Args:
            data: The session data naming a runtime that the session may own.
            transport: The transport reaching the destination host.

        Returns:
            The session IDs.
        """
        return []

    async def _see_terminal(self, shells: str, handle_id: str) -> None:
        """Remember the terminal of a runtime that was started with `with_session_variable()`.

        Args:
            shells: The shell command that prints the process ID of each shell.
            handle_id: The handle of the session.

        Raises:
            TransportError: If the host can't be reached.
        """
        mark = shlex.quote(f"{SESSION_VARIABLE}={handle_id}")
        lookup = f"terminal_ids=$( {shells} ) && echo $terminal_ids {mark}"
        self._terminal = await Terminal.see(self.transport, lookup, self.pgrep_executable)

    @classmethod
    async def left_process_sessions(
        cls,
        data: dict[str, Any],
        transport: Transport,
        recorded: ProcessSessions,
        known: Sequence[int],
    ) -> list[int]:
        """Return the recorded POSIX sessions in which a process is left.

        It needs no running runtime, unlike `process_sessions`. A session that may be another one
        with the same ID is left alone and logged.

        Args:
            data: The session data from the registry record, which can name the terminal.
            transport: The transport reaching the destination host.
            recorded: The sessions that an earlier release recorded.
            known: The session IDs that were already found.

        Returns:
            The session IDs that aren't in `known`.

        Raises:
            SessionSetupError: If the recorded terminal is malformed.
            TransportError: If the processes can't be looked up.
        """
        looks = [(recorded, "")]
        if (raw := data.get(TERMINAL_FIELD)) is not None:
            terminal = Terminal.from_record(raw)
            looks.append((terminal.seen, terminal.pattern))
        found: list[int] = []
        doubtful: list[int] = []
        for seen, mark in looks:
            ids = tuple(sid for sid in seen.ids if sid not in known and sid not in found)
            if ids:
                same, other = await seen._replace(ids=ids).still_running(
                    transport, cls.pgrep_executable, mark=mark
                )
                found += same
                doubtful += other
        if left := sorted(set(doubtful).difference(found)):
            logger.warning(
                "Left the processes in sessions %s running: they may not be the recorded ones",
                ", ".join(map(str, left)),
            )
        return found

    @classmethod
    async def kill_process_sessions(
        cls, transport: Transport, session_ids: Sequence[int], stop_timeout: int | None = None
    ) -> None:
        """Kill every process left in some POSIX sessions, and wait until all have exited.

        The processes are sent `SIGTERM`, then `SIGKILL` if any still runs `stop_timeout`
        seconds later.

        Args:
            transport: The transport reaching the destination host.
            session_ids: The IDs from `process_sessions`. If empty, nothing runs.
            stop_timeout: The number of seconds the processes have to exit on `SIGTERM`; `None` for
                `_child_stop_seconds`.

        Raises:
            SessionSetupError: If an ID is below 2. To `pkill`, 0 means the session that it runs in
                itself, and 1 is that of the init process.
            TransportError: If a process survives `SIGKILL`, or a signal or probe fails.
        """
        if not session_ids:
            return
        if min(session_ids) <= 1:
            msg = f"Refused to kill the processes of POSIX sessions {list(session_ids)}"
            raise SessionSetupError(msg)
        stop_seconds = cls._child_stop_seconds if stop_timeout is None else stop_timeout
        sessions = " ".join(map(str, session_ids))
        bounded = cls._bounded()
        survived = shlex.quote(f"child processes in sessions {sessions} survived SIGKILL")

        # Elapsed time, not a count of polls, because each poll takes time of its own.
        now = proc_now_command("child_now")

        # A process that has ended but wasn't reaped still counts for `pgrep`. On a host whose
        # init reaps nothing, as in some containers, it stays forever.
        any_running = (
            'printf "%s\\n" "$child_pids" | ( while read -r child_pid; do '
            '{ read -r child_stat <"/proc/$child_pid/stat"; } 2>/dev/null || continue; '
            'case "${child_stat##*\\) }" in Z*|X*) ;; *) exit 0 ;; esac; done; exit 1 )'
        )

        def signal_and_wait(signal: str, seconds: int) -> str:
            """Render sending one signal, then exiting 0 once no process is left in time."""
            return (
                f"for child_sid in {sessions}; do "
                f'{bounded} {shlex.quote(cls.pkill_executable)} -{signal} -s "$child_sid"; '
                'child_rc=$?; if [ "$child_rc" -gt 1 ]; then exit "$child_rc"; fi; done; '
                f"{now}; child_end=$((child_now + {seconds * 100})); while :; do child_left=0; "
                f"for child_sid in {sessions}; do "
                f'child_pids=$({bounded} {shlex.quote(cls.pgrep_executable)} -s "$child_sid"); '
                'child_rc=$?; if [ "$child_rc" -gt 1 ]; then exit "$child_rc"; fi; '
                f'if [ "$child_rc" -eq 0 ] && {{ {any_running}; }}; then child_left=1; fi; done; '
                'if [ "$child_left" -eq 0 ]; then exit 0; fi; '
                f'{now}; if [ "$child_now" -ge "$child_end" ]; then break; fi; '
                f"sleep {cls._child_poll_seconds}; done"
            )

        # One ID for each call: BusyBox rejects a list, with the status that means no match.
        with_proc = (
            f"{signal_and_wait('TERM', stop_seconds)}; "
            f"{signal_and_wait('KILL', cls._child_kill_seconds)}; "
            f"printf '%s\\n' {survived} >&2; exit 1"
        )
        await transport.run(
            kill_sessions_command(
                sessions, stop_seconds, cls._child_kill_seconds, with_proc=with_proc
            )
        )

    async def release_own(self, handle_id: str, data: dict[str, Any]) -> None:
        """Release the runtime this instance was creating, reusing its own connection.

        Args:
            handle_id: The owning session handle.
            data: The session data from the registry record.
        """
        await type(self).release(self.transport, self.registry, handle_id, data)

    @classmethod
    def persist(cls, registry: SessionRegistry, handle_id: str, resource: OwnedResource) -> None:
        """Record the runtime's ownership state, if the session has a registry record.

        Args:
            registry: The registry holding the session record.
            handle_id: The owning session handle.
            resource: The runtime locator and the state it reached.
        """
        if registry.get_record(handle_id) is None:
            return
        registry.update_session_data(handle_id, {"runtime": resource.to_dict(cls.locator_key)})
