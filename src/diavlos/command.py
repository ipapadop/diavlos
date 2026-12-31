# SPDX-License-Identifier: Apache-2.0
"""Shell commands, their scope, and their results."""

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
        The shell command, which fails if the directory can't be entered.
    """
    return f"cd -- {shlex.quote(exact_directory(path))}"


def partial_text(output: bytes | bytearray) -> str:
    """Return the text of the end of an output, without the rest of a character that was cut.

    Args:
        output: The output, or at least its last `PARTIAL_OUTPUT_BYTES`.

    Returns:
        The text. Other bytes that aren't UTF-8 are replaced.
    """
    start = 0
    if len(output) >= PARTIAL_OUTPUT_BYTES:
        output = output[-PARTIAL_OUTPUT_BYTES:]
        while start < min(3, len(output)) and (
            output[start] & _UTF8_LEAD_MASK == _UTF8_CONTINUATION
        ):
            start += 1
    return output[start:].decode(errors="replace")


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
        stdout: Everything the command wrote to standard output.
        stderr: Everything the command wrote to standard error.
    """

    command: str
    exit_code: int
    stdout: str
    stderr: str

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
