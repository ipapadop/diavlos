# SPDX-License-Identifier: Apache-2.0
"""Shell commands, their scope, and their results."""

import os
import posixpath
import shlex
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass

from diavlos.exceptions import SessionExecutionError

PARTIAL_OUTPUT_BYTES = 64 * 1024
"""Longest end of each output stream that a timed-out command reports."""

_UTF8_LEAD_MASK = 0xC0
_UTF8_CONTINUATION = 0x80


def validate_command_scope(cwd: str | None, env: Mapping[str, str] | None) -> None:
    """Check the directory and environment of one command, before anything runs.

    Args:
        cwd: The directory to run the command in, or `None` for the session's own.
        env: The environment variables to set for the command, or `None` for none.

    Raises:
        ValueError: If `cwd` isn't absolute, or if a name in `env` isn't one that a shell can
            assign.
    """
    if cwd is not None and not posixpath.isabs(cwd):
        msg = f"cwd must be an absolute path: {cwd!r}"
        raise ValueError(msg)
    for name in env or ():
        if not (name.isascii() and name.isidentifier()):
            msg = f"env has an invalid variable name: {name!r}"
            raise ValueError(msg)


def exact_directory(path: str) -> str:
    """Return a directory in a form that `cd` takes as it is.

    For `-`, `cd` enters the previous directory. It looks for any other relative path in `CDPATH`,
    unless the path starts with `./`.

    Args:
        path: The directory.

    Returns:
        The path, which starts with `./` if it is relative.
    """
    return path if path.startswith(("/", "./")) else f"./{path}"


def enter_directory(path: str) -> str:
    """Render the `cd` that enters exactly this directory.

    Args:
        path: The directory. A relative path is below the directory in which the command runs.

    Returns:
        The shell command, which fails if the directory can't be entered. It is valid UTF-8 whatever
        the path is, because the `timeout` of uutils refuses another argument.
    """
    directory = exact_directory(path)
    try:
        directory.encode()
    except UnicodeEncodeError:
        # Python holds each byte that isn't UTF-8 as a surrogate. The slash keeps a newline at the
        # end of the name, which `$(...)` would remove.
        escaped = "".join(f"\\{byte:03o}" for byte in os.fsencode(f"{directory}/"))
        return f"cd -- \"$(printf '{escaped}')\""
    return f"cd -- {shlex.quote(directory)}"


def validate_output_limit(limit: int | None, name: str) -> None:
    """Check a limit on the output that a call returns, before anything runs.

    Args:
        limit: The number of bytes, or `None` for no limit.
        name: The name of the argument, for the error.

    Raises:
        ValueError: If the limit is negative.
    """
    if limit is not None and limit < 0:
        msg = f"{name} must not be negative: {limit}"
        raise ValueError(msg)


def partial_limit(limit: int | None) -> int:
    """Return how much of each stream a command without a result reports.

    Args:
        limit: The most bytes that the caller wants, or `None` for no limit.

    Returns:
        The number of bytes.
    """
    return PARTIAL_OUTPUT_BYTES if limit is None else min(limit, PARTIAL_OUTPUT_BYTES)


def skip_cut_character(output: bytes | bytearray) -> int:
    """Return how many bytes at the start of an output belong to a character that was cut.

    Args:
        output: The output, which starts at any byte of a longer one.

    Returns:
        The number of bytes, at most 3.
    """
    start = 0
    while start < min(3, len(output)) and output[start] & _UTF8_LEAD_MASK == _UTF8_CONTINUATION:
        start += 1
    return start


def partial_text(output: bytes | bytearray, limit: int = PARTIAL_OUTPUT_BYTES) -> str:
    """Return the text of the end of an output, without the rest of a character that was cut.

    Args:
        output: The output, or at least its last `limit` bytes.
        limit: The most bytes to return.

    Returns:
        The text. Other bytes that aren't UTF-8 are replaced.
    """
    # One step, because after a timeout a thread can still change the buffer.
    end = output[-limit:] if limit else b""
    if len(end) == limit:
        end = end[skip_cut_character(end) :]
    return end.decode(errors="replace")


def end_text(output: bytes | bytearray, size: int, limit: int | None) -> str:
    """Return the text of an output within a limit.

    Args:
        output: The output, or at least its last `limit` bytes.
        size: The number of bytes of the whole output.
        limit: The most bytes to return, or `None` for all.

    Returns:
        The text; see `partial_text()` if the limit cuts it.
    """
    if limit is None or size <= limit:
        return output.decode(errors="replace")
    return partial_text(output, limit)


class OutputEnd:
    """The end of an output stream that arrives in parts, so that the rest takes no memory.

    Attributes:
        size: The number of bytes that arrived.
        data: The last of them: at least as many as the limit, if that many arrived.
    """

    def __init__(self, limit: int | None) -> None:
        """Start with no output.

        Args:
            limit: The most bytes to keep, or `None` to keep all.
        """
        self.size = 0
        self.data = bytearray()
        self._limit = limit

    def extend(self, part: bytes) -> None:
        """Add the next part of the output.

        Args:
            part: The bytes.
        """
        self.size += len(part)
        self.data.extend(part)
        # Only now and then, because each removal moves the bytes that stay.
        if self._limit is not None and len(self.data) > 2 * self._limit + PARTIAL_OUTPUT_BYTES:
            del self.data[: len(self.data) - self._limit]

    def text(self) -> str:
        """Return the text within the limit; see `end_text()`."""
        return end_text(self.data, self.size, self._limit)


class Command(ABC):
    """Base class for abstract shell commands."""

    @abstractmethod
    def render(self) -> str:
        """Render the command to its final shell string.

        Returns:
            The complete shell command string ready for execution via a transport.
        """


@dataclass(frozen=True, slots=True)
class CommandResult:
    """The outcome of one command run to completion inside a session.

    Attributes:
        command: The command that was run.
        exit_code: The exit status the command returned.
        stdout: What the command wrote to standard output: all of it, or its end if the caller
            limited the output.
        stderr: What the command wrote to standard error, in the same way.
        stdout_size: The number of bytes that the command wrote to standard output, or `None` if
            the caller didn't limit the output.
        stderr_size: The same number for standard error.
        truncated: Whether the limit cut the start of `stdout` or `stderr`.
    """

    command: str
    exit_code: int
    stdout: str
    stderr: str
    stdout_size: int | None = None
    stderr_size: int | None = None
    truncated: bool = False

    @property
    def ok(self) -> bool:
        """Whether the command exited successfully.

        Returns:
            `True` if the exit code was zero; `False` otherwise.
        """
        return self.exit_code == 0

    def check(self) -> "CommandResult":
        """Return this result, raising if the command failed.

        Returns:
            This result, if the command exited with zero.

        Raises:
            SessionExecutionError: If the command exited non-zero.
        """
        if not self.ok:
            detail = self.stderr.strip() or self.stdout.strip()
            msg = f"Command failed with exit code {self.exit_code}: {detail}"
            raise SessionExecutionError(msg, exit_code=self.exit_code)
        return self


def limited_result(
    command: str,
    exit_code: int,
    stdout: str,
    stderr: str,
    *,
    sizes: tuple[int, int],
    limit: int | None,
) -> CommandResult:
    """Return the result of a command whose output the caller may have limited.

    Args:
        command: The command that was run.
        exit_code: The exit status the command returned.
        stdout: The standard output within the limit.
        stderr: The standard error within the limit.
        sizes: The numbers of bytes of the whole standard output and standard error.
        limit: The most bytes of each, or `None` if the caller set no limit.

    Returns:
        The result, which has the sizes only if there is a limit.
    """
    if limit is None:
        return CommandResult(command, exit_code, stdout, stderr)
    return CommandResult(command, exit_code, stdout, stderr, *sizes, max(sizes) > limit)
