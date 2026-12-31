# SPDX-License-Identifier: Apache-2.0
"""Collecting command results from a session that only accepts a line of shell.

tmux and dtach hand a line of text to a shell that is already running. Neither gives the
caller an exit code or a place to read output from, so both backends run a command in the
same way:

1. Diavlos writes the command text to a script file in a spool directory of its own.
2. The session shell sources that script with its output redirected into the directory, and with
   an empty input. A second script does the sourcing, and first notes that it runs: an exit code
   without that note belongs to something else, such as text that already waited at the prompt.
3. A command on the host waits for the exit-code file, which the wrapper line writes last, and
   prints the result. The caller repeats it while the command runs.

Sourcing rather than executing the script keeps the command in the session's own shell, so
a `cd` or an export it performs outlives it, exactly as it would for a typed command. A
command given a directory or environment of its own runs in a subshell of that shell instead.

The input is empty because the shell reads its next line from the same terminal: a command that
asks for input would otherwise take the next command as its answer.
"""

import asyncio
import base64
import re
import shlex
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from pathlib import PurePosixPath

from diavlos.command import PARTIAL_OUTPUT_BYTES, CommandResult, partial_text
from diavlos.concurrency import settled, within
from diavlos.exceptions import SessionExecutionError, SessionTimeoutError, TransportError
from diavlos.private_directory import private_directory_command
from diavlos.session_root import SPOOL_DIRECTORY
from diavlos.transport import Transport

LIVENESS_CHECK_INTERVAL_SECONDS = 5.0
"""Seconds between checks that the session a wait depends on still exists.

Module scope because the tests patch it to drive the liveness path without waiting.
"""

INTERRUPTED = "interrupted"
"""What stands in place of the exit code of a command that an interrupt dropped."""

_NOT_RUN = "not-run"
"""What follows the exit code if the command never started."""

MINIMUM_CALL_SECONDS = 5.0
"""Time that a call to the host gets, even if less of the caller's timeout is left.

A wait ends with one last look at the result, which needs time for a round trip.
"""


_SHORTEST_PAUSE_SECONDS = 0.05
_LONGEST_PAUSE_SECONDS = 0.5
"""Limits of the pause between two looks at the exit-code file, on the host."""

_LONGEST_POLL_SECONDS = 1.0
"""Longest pause between two calls that don't wait on the host."""


def call_limit(deadline: float | None) -> float | None:
    """Return how long one call to the host may take.

    Args:
        deadline: The `time.monotonic()` value at which the wait ends, or `None` if it has no end.

    Returns:
        The number of seconds, or `None` for no limit.
    """
    return None if deadline is None else max(deadline - time.monotonic(), MINIMUM_CALL_SECONDS)


@dataclass(frozen=True, slots=True)
class SpoolPaths:
    """The files one spooled command writes and the poller reads back.

    A job has the same files, and those that `JobPaths` adds.

    Attributes:
        directory: The directory this command owns.
        root: The session root, or the jobs root of a Docker session. It must be private before
            `directory` is made.
    """

    directory: PurePosixPath
    root: PurePosixPath

    @property
    def script(self) -> str:
        """The file holding the command text.

        Returns:
            The script path.
        """
        return str(self.directory / "cmd")

    @property
    def scope(self) -> str:
        """The file holding what sources the script, in a subshell if the command has a scope.

        Returns:
            The scope path.
        """
        return str(self.directory / "scope")

    @property
    def started(self) -> str:
        """The file that is empty until the command starts.

        Returns:
            The path of the file.
        """
        return str(self.directory / "started")

    @property
    def stdout(self) -> str:
        """The file the command's standard output is redirected to.

        Returns:
            The stdout path.
        """
        return str(self.directory / "out")

    @property
    def stderr(self) -> str:
        """The file the command's standard error is redirected to.

        Returns:
            The stderr path.
        """
        return str(self.directory / "err")

    @property
    def exit_code(self) -> str:
        """The file the wrapper writes the exit code to, last and atomically.

        Returns:
            The exit-code path.
        """
        return str(self.directory / "rc")

    @property
    def partial_exit_code(self) -> str:
        """The file the exit code is written to before being moved into place.

        Returns:
            The partial exit-code path.
        """
        return str(self.directory / "rc.part")


def _wrapper_line(paths: SpoolPaths) -> str:
    """Render the line that sources the command and records its exit code.

    The exit code is written to a temporary name and moved into place, so a poller
    that reads the file never sees a half-written code. The redirections use `>|`
    because the spool files already exist, and a shell with `noclobber` set refuses
    `>` onto an existing file. The line starts with a space, which keeps it out of the history of
    a shell that ignores such lines, as bash does with `HISTCONTROL=ignorespace`. The `:` at its end
    takes words that a terminal could not clear after the cursor as its arguments.

    Args:
        paths: The spool files of the command.

    Returns:
        The shell line.
    """
    return (
        f" . {shlex.quote(paths.scope)} < /dev/null "
        f">| {shlex.quote(paths.stdout)} 2>| {shlex.quote(paths.stderr)}; "
        f"printf '%s' $? >| {shlex.quote(paths.partial_exit_code)}; "
        f"mv -- {shlex.quote(paths.partial_exit_code)} {shlex.quote(paths.exit_code)}; : "
    )


async def run_spooled(
    transport: Transport,
    send: Callable[[str], Awaitable[None]],
    *,
    session_root: PurePosixPath,
    command: str,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    is_alive: Callable[[], Awaitable[bool]] | None = None,
    setup_guard: AbstractAsyncContextManager[object] | None = None,
    line_command: Callable[[str], str | None] = lambda _line: None,
) -> CommandResult:
    """Run one command in a line-oriented session and wait for its result.

    The session's own shell sources the command, so what it changes, such as the working
    directory or an exported variable, is still in effect for the next command. For the same
    reason, a command ending in `exit` ends the session, exactly as typing it would. With
    `cwd` or `env`, a subshell runs the command, and neither is true.

    Args:
        transport: The transport reaching the destination host.
        send: A callback handing one line of shell to the session's shell.
        session_root: The session root, which holds the spool.
        command: The command to run.
        cwd: The absolute path of the directory to run the command in.
        env: The environment variables to set for the command, with valid names.
        timeout: The number of seconds to wait for the command to finish, or `None` to wait
            indefinitely. A host that doesn't answer can take `MINIMUM_CALL_SECONDS` more.
        is_alive: An optional check for whether the session can still answer. A wait with no timeout
            is otherwise unbounded when the command ends the session's shell.
        setup_guard: An optional context held only while the spool is created, which also creates
            the session root if it is absent. An error it raises on entry stops the command before
            anything is created.
        line_command: A function that renders the host command handing over a line, for a
            session that takes a line at once. The spool is then written and the line handed over
            in one call, while the guard is held. `send` is used if it returns `None`.

    Returns:
        The command's exit code and captured output.

    Raises:
        SessionTimeoutError: If the command doesn't finish, or the host doesn't answer, before
            `timeout` elapses. It keeps running, unless the session didn't take it in that time,
            and its spool directory is left for `terminate()` to sweep.
        SessionExecutionError: If the session ends before reporting, runs something else in place of
            the command, or records an exit code that can't be read as an integer.
        TransportError: If the spool can't be written, or the result can't be read in full. Output
            that wasn't read is left in the spool directory.
    """
    token = uuid.uuid4().hex
    paths = SpoolPaths(session_root / SPOOL_DIRECTORY / token, session_root)
    sentinel = f"__DIAVLOS_EXEC_{token}__"

    source = scope_script(paths.script, cwd, env) or f". {shlex.quote(paths.script)}"
    scope = f"printf 1 >| {shlex.quote(paths.started)}\n{source}"

    # Started before the guard, because waiting to enter it counts against the timeout.
    deadline = None if timeout is None else time.monotonic() + timeout
    line = _wrapper_line(paths)
    setup = _write_script_command(paths, command, scope, token)
    hand_over = line_command(line)
    if hand_over is not None:
        # In a subshell, because the first part changes the umask.
        setup = f"(\n{setup}) && {{ {hand_over}; }}"
    async with setup_guard if setup_guard is not None else nullcontext():
        # Ended before a cancellation frees the guard: a release could otherwise remove
        # the session root before this command makes the directory in it again.
        try:
            await settled(within(transport.run(setup), call_limit(deadline)))
        except TimeoutError:
            outcome = (
                "so the command was not started"
                if hand_over is None
                else "so the command may or may not run"
            )
            msg = f"The session host did not answer within {timeout} seconds, {outcome}: {command}"
            raise SessionTimeoutError(msg) from None
    if hand_over is None:
        # Outside the guard, because a write to a dtach FIFO can block.
        await send_in_time(
            send(line), f"the command: {command}", is_alive, timeout=timeout, deadline=deadline
        )
    try:
        return await _wait_for_result(
            transport, paths, sentinel, command, deadline=deadline, is_alive=is_alive
        )
    except TimeoutError:
        stdout, stderr = await _partial_output(transport, paths, sentinel)
        msg = f"Command did not finish within {timeout} seconds: {command}"
        raise SessionTimeoutError(msg, stdout=stdout, stderr=stderr) from None


async def _partial_output(
    transport: Transport, paths: SpoolPaths, sentinel: str
) -> tuple[str, str]:
    """Return the end of what an unfinished command has written so far.

    Args:
        transport: The transport reaching the destination host.
        paths: The spool files of the command.
        sentinel: The per-command marker separating the two streams.

    Returns:
        The standard output and the standard error; empty if they can't be read, because the
        timeout is what the caller has to know.
    """
    read = (
        f"tail -c {PARTIAL_OUTPUT_BYTES} -- {shlex.quote(paths.stdout)} | base64 && "
        f"printf '%s' {shlex.quote(sentinel)} && "
        f"tail -c {PARTIAL_OUTPUT_BYTES} -- {shlex.quote(paths.stderr)} | base64"
    )
    try:
        output = await within(transport.run(read), MINIMUM_CALL_SECONDS)
        stdout, found, stderr = output.partition(sentinel)
        if not found:
            return "", ""
        return partial_text(base64.b64decode(stdout)), partial_text(base64.b64decode(stderr))
    except (TimeoutError, TransportError, ValueError):
        return "", ""


async def unreported_commands(transport: Transport, session_root: PurePosixPath) -> list[str]:
    """Return the spool directories of the commands without a result.

    Args:
        transport: The transport reaching the session host.
        session_root: The session root, which holds the spool.

    Returns:
        The name of each directory.

    Raises:
        TransportError: If the session host can't be reached.
    """
    script = (
        f"cd {shlex.quote(str(session_root / SPOOL_DIRECTORY))} 2>/dev/null || exit 0\n"
        'for spool in *; do [ ! -d "$spool" ] || [ -f "$spool/rc" ] || echo "$spool"; done'
    )
    names = (await transport.run(posix_command(script))).split()
    return [name for name in names if is_token(name)]  # The session can make other directories.


async def drop_commands(
    transport: Transport, session_root: PurePosixPath, tokens: Sequence[str]
) -> None:
    """End the waits for commands that an interrupt dropped.

    A command that reported in the meantime keeps its result.

    Args:
        transport: The transport reaching the session host.
        session_root: The session root, which holds the spool.
        tokens: The names of the spool directories of the commands.

    Raises:
        TransportError: If the session host can't be reached.
    """
    if not tokens:
        return
    script = (
        f"cd {shlex.quote(str(session_root / SPOOL_DIRECTORY))} 2>/dev/null || exit 0\n"
        f"for spool in {shlex.join(tokens)}; do\n"
        '  [ -d "$spool" ] && [ ! -f "$spool/rc" ] || continue\n'
        f'  printf {INTERRUPTED} >"$spool/rc.drop" && '
        'mv -- "$spool/rc.drop" "$spool/rc"\n'
        "done"
    )
    await transport.run(posix_command(script))


def posix_command(script: str) -> str:
    """Render a script for `sh`, because a login shell such as zsh doesn't split variables.

    Args:
        script: The script.

    Returns:
        The shell command.
    """
    return f"sh -c {shlex.quote(script)}"


def is_token(name: str) -> bool:
    """Return whether a name is that of a spooled command or a job: 32 lowercase hex digits.

    Args:
        name: The name to check.

    Returns:
        `True` if it is one; `False` otherwise.
    """
    return re.fullmatch("[0-9a-f]{32}", name) is not None


async def _wait_for_result(
    transport: Transport,
    paths: SpoolPaths,
    sentinel: str,
    command: str,
    *,
    deadline: float | None,
    is_alive: Callable[[], Awaitable[bool]] | None,
) -> CommandResult:
    """Wait for the result of a command that the session has taken.

    The host does most of the waiting, so that a long command costs few calls.

    Args:
        transport: The transport reaching the destination host.
        paths: The spool files of the command.
        sentinel: The per-command marker separating the three fields.
        command: The command being waited on.
        deadline: The `time.monotonic()` value to wait until, or `None` to wait indefinitely.
        is_alive: An optional check for whether the session can still answer.

    Returns:
        The command's exit code and captured output.

    Raises:
        TimeoutError: If there is no result by `deadline`.
        SessionExecutionError: If the session ends before reporting, or if the recorded exit code
            can't be read as an integer.
        TransportError: If the result can't be read in full.
    """
    started = time.monotonic()
    next_liveness_check = started + LIVENESS_CHECK_INTERVAL_SECONDS

    async def collect(wait: float = 0) -> CommandResult | None:
        waiting = _wait_command(paths.exit_code, time.monotonic() - started, wait)
        limit = call_limit(deadline)
        if limit is not None:  # The answer needs its time after the wait.
            limit = max(limit, wait + MINIMUM_CALL_SECONDS)
        async with transport.wait_slots if waiting else nullcontext():
            return await within(_collect(transport, paths, sentinel, command, waiting), limit)

    while True:
        now = time.monotonic()
        wait = next_liveness_check - now
        if deadline is not None:
            wait = min(wait, deadline - now)
        if (limit := transport.call_time_limit()) is not None:
            wait = min(wait, limit / 2)  # The rest is for the connection and the output.
        if transport.wait_slots.locked():
            wait = 0
        result = await collect(wait)
        if result is not None:
            return result

        if time.monotonic() >= next_liveness_check:
            if is_alive is not None and not await within(is_alive(), call_limit(deadline)):
                # The command may have reported just as the session ended, so look once
                # more before calling its outcome unknown.
                result = await collect()
                if result is not None:
                    return result
                msg = (
                    "Session ended before reporting the outcome of the command; whether "
                    f"it completed is unknown: {command}"
                )
                stdout, stderr = await _partial_output(transport, paths, sentinel)
                raise SessionExecutionError(msg, stdout=stdout, stderr=stderr)
            next_liveness_check = time.monotonic() + LIVENESS_CHECK_INTERVAL_SECONDS

        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise TimeoutError
        pause = _SHORTEST_PAUSE_SECONDS
        if wait < pause or time.monotonic() - now < wait / 2:
            # The host didn't wait, so this call does, longer each time. Some hosts have a `sleep`
            # that takes only whole seconds.
            pause = min(max(time.monotonic() - started, pause), _LONGEST_POLL_SECONDS)
        await asyncio.sleep(pause if remaining is None else min(pause, remaining))


def _wait_command(exit_code: str, waited: float, wait: float) -> str:
    """Render waiting on the host until a command has reported, or for a limited time.

    The pauses grow with the time waited, so that the result of a short command arrives soon and a
    long one costs the host little. Each look prints a space, which ends the wait if nothing reads
    it any more: over SSH, a cancelled call leaves its command on the host.

    Args:
        exit_code: The path of the exit-code file.
        waited: The number of seconds that the caller has waited so far.
        wait: The number of seconds to wait at most.

    Returns:
        The shell command and a separator, or an empty string if there is no time to wait.
    """
    pauses: list[str] = []
    while wait >= _SHORTEST_PAUSE_SECONDS:
        pause = min(max(waited / 8, _SHORTEST_PAUSE_SECONDS), _LONGEST_PAUSE_SECONDS, wait)
        pauses.append(f"{pause:.2f}")
        waited += pause
        wait -= pause
    if not pauses:
        return ""
    return (
        f"for spool_pause in {' '.join(pauses)}; do "
        f"if [ -f {shlex.quote(exit_code)} ]; then break; fi; printf ' ' || exit 1; "
        'sleep "$spool_pause"; done; '
    )


async def send_in_time(
    sending: Awaitable[None],
    what: str,
    is_alive: Callable[[], Awaitable[bool]] | None,
    *,
    timeout: float | None = None,
    deadline: float | None = None,
) -> None:
    """Wait until the session has taken a line, but not for one that can't take it any more.

    Opening a dtach FIFO blocks while nothing reads it, as after the session has ended, and a
    write blocks while the FIFO is full.

    Args:
        sending: The call that hands over the line. It is cancelled if this one gives up.
        what: What the line runs, for the error.
        is_alive: An optional check for whether the session can still answer.
        timeout: The number of seconds that `deadline` allowed, for the error.
        deadline: The `time.monotonic()` value to wait until, or `None` to wait for as long as the
            session can answer.

    Raises:
        SessionTimeoutError: If the session doesn't take the line before `deadline`.
        SessionExecutionError: If the session ends before it takes the line.
    """
    task = asyncio.ensure_future(sending)
    try:
        while True:
            pause = LIVENESS_CHECK_INTERVAL_SECONDS
            if deadline is not None:
                pause = min(pause, max(deadline - time.monotonic(), 0))
            await asyncio.wait([task], timeout=pause)
            if task.done():
                task.result()
                return
            alive = True
            late = deadline is not None and time.monotonic() >= deadline
            if not late and is_alive is not None:
                try:
                    alive = await within(is_alive(), call_limit(deadline))
                except TimeoutError:
                    late = True
            if late:
                msg = (
                    f"Session did not take a line within {timeout} seconds, "
                    f"so it may never run {what}"
                )
                raise SessionTimeoutError(msg)
            if not alive and not task.done():
                msg = f"Session ended before it took {what}"
                raise SessionExecutionError(msg)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait([task])


def scope_script(script: str, cwd: str | None, env: Mapping[str, str] | None) -> str | None:
    """Return the script that runs the command in a directory and environment of its own.

    It sources the command from its own file, so the shell reads the command line by line, as it
    does without a scope: an alias or shell option set on one line applies to the next.

    Args:
        script: The file holding the command.
        cwd: The absolute path of the directory to run the command in, or `None`.
        env: The environment variables to set for the command, or `None`.

    Returns:
        A subshell that runs the command once the directory and environment are set, or `None` if
        neither was given.
    """
    if cwd is None and env is None:
        return None
    # The user's shell may alias `cd`, or print from a function or hook that wraps it.
    setup = [] if cwd is None else [f"\\cd {shlex.quote(cwd)} >/dev/null || exit"]
    setup += [f"export {name}={shlex.quote(value)} || exit" for name, value in (env or {}).items()]
    return "\n".join(["(", *setup, f". {shlex.quote(script)}", ")"])


def _write_script_command(paths: SpoolPaths, command: str, scope: str, token: str) -> str:
    """Build the command creating the spool directory and the scripts.

    Args:
        paths: The spool files for this command.
        command: The command text to store.
        scope: The text of the script that sources the command.
        token: The per-command token the heredoc delimiter is derived from.

    Returns:
        The shell command creating the spool directory and scripts.
    """
    scripts = {paths.script: command, paths.scope: scope}
    outputs = (paths.started, paths.stdout, paths.stderr, paths.partial_exit_code)
    return write_files_command(paths.directory, paths.root, outputs, scripts, token)


def write_files_command(
    directory: PurePosixPath,
    root: PurePosixPath,
    outputs: Iterable[str],
    scripts: Mapping[str, str],
    token: str,
) -> str:
    """Build the command creating a private directory with empty output files and scripts.

    Writing a command to a file keeps its text off the line the session shell is handed,
    so Diavlos doesn't have to quote the command for that line. Every file is
    created here with mode 0600, since the session shell that later redirects into them
    runs under the user's own umask, and a redirection keeps an existing file's mode.

    Args:
        directory: The directory to create.
        root: The fixed root that must be private before `directory` is made.
        outputs: The files to create empty.
        scripts: The text of each script, by its path.
        token: The unique token the heredoc delimiter is derived from.

    Returns:
        The shell command creating the directory and its files.
    """
    delimiter = f"DIAVLOS_SCRIPT_{token}"
    return (
        f"{private_directory_command(directory, root=root)}"
        + "".join(f" && : > {shlex.quote(path)}" for path in outputs)
        + "".join(f" && cat > {shlex.quote(path)} <<'{delimiter}'" for path in scripts)
        + "".join(f"\n{text}\n{delimiter}" for text in scripts.values())
        + "\n"
    )


async def _collect(
    transport: Transport, paths: SpoolPaths, sentinel: str, command: str, waiting: str = ""
) -> CommandResult | None:
    """Return the command's result if it has finished, clearing its spool directory.

    Waiting, reading, and removing are one command, so a finished command costs a single
    round trip. The output is read as base64, because a transport decodes what a command prints and
    turns each line ending into a line feed. The directory is removed only once its output was
    read in full, and a failure to remove it is ignored: `terminate()` sweeps it.

    Args:
        transport: The transport reaching the destination host.
        paths: The spool files for this command.
        sentinel: The per-command marker separating the three fields.
        command: The command being waited on.
        waiting: What to run on the host first, from `_wait_command()`.

    Returns:
        The result, or `None` if the command is still running.

    Raises:
        SessionExecutionError: If the command was interrupted or never started, or the recorded exit
            code can't be read as an integer.
        TransportError: If any of the three files can't be read in full; the directory is kept.
    """
    quoted_sentinel = shlex.quote(sentinel)
    collect_command = (
        f"{waiting}if [ -f {shlex.quote(paths.exit_code)} ]; then "
        f"printf '%s' {quoted_sentinel} && cat -- {shlex.quote(paths.exit_code)} && "
        f"{{ [ -s {shlex.quote(paths.started)} ] || printf ' %s' {_NOT_RUN}; }} && "
        f"printf '%s' {quoted_sentinel} && base64 <{shlex.quote(paths.stdout)} && "
        f"printf '%s' {quoted_sentinel} && base64 <{shlex.quote(paths.stderr)} "
        f"&& {{ rm -rf -- {shlex.quote(str(paths.directory))} 2>/dev/null || :; }}; fi"
    )
    output = await transport.run(collect_command)
    if sentinel not in output:
        return None

    _, raw_exit_code, stdout, stderr = output.split(sentinel, 3)
    recorded, not_run, _ = raw_exit_code.partition(_NOT_RUN)
    if recorded.strip() == INTERRUPTED:
        msg = (
            "The session was interrupted before it reported the outcome of the command, "
            f"which may not have run at all: {command}"
        )
        raise SessionExecutionError(msg)
    if not_run:
        msg = (
            "The session ran something else in place of the command, such as text that waited at "
            f"its prompt. The command did not run: {command}"
        )
        raise SessionExecutionError(msg)
    try:
        exit_code = int(raw_exit_code.strip())
    except ValueError as exc:
        msg = f"Session recorded an unreadable exit code {raw_exit_code!r}"
        raise SessionExecutionError(msg) from exc
    return CommandResult(command, exit_code, _decoded(stdout), _decoded(stderr))


def _decoded(output: str) -> str:
    """Return the text that a command printed, from its base64 form."""
    return base64.b64decode(output).decode(errors="replace")
