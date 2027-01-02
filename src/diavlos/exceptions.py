# SPDX-License-Identifier: Apache-2.0
"""The exceptions that Diavlos raises."""

from dataclasses import dataclass
from typing import Literal

from diavlos.manifest import SyncMapping

SetupStep = Literal["preflight", "session_root", "mounts", "runtime", "forwards"]
"""The step of a session creation that failed."""


@dataclass(frozen=True, slots=True)
class SyncFailure:
    """One file transfer that failed during a batch sync."""

    mapping: SyncMapping
    error: Exception


@dataclass(frozen=True, slots=True)
class CleanupFailure:
    """One resource that a cleanup couldn't release.

    Attributes:
        phase: The cleanup phase that failed.
        resource_type: The type of the resource.
        locator: The identifier of the resource.
        error: The failure.
    """

    phase: str
    resource_type: str
    locator: str
    error: Exception


class DiavlosError(Exception):
    """Base exception for all errors raised by Diavlos."""


class MountConfigurationError(DiavlosError):
    """Raised when typed mount or SSHFS configuration is invalid."""


class MountSetupError(DiavlosError):
    """Raised when a mount can't be created or made available."""

    def __init__(
        self,
        message: str,
        *,
        cleanup_error: "MountCleanupError | None" = None,
    ) -> None:
        """Initialize a setup error with optional rollback failure context.

        Args:
            message: The description of the mount setup failure.
            cleanup_error: The aggregate failure raised while rolling back setup.
        """
        super().__init__(message)
        self.cleanup_error = cleanup_error


class MountCleanupError(DiavlosError):
    """Raised when a mount can't be released completely."""

    def __init__(self, message: str, failures: list[CleanupFailure]) -> None:
        """Initialize an aggregate mount cleanup error.

        Args:
            message: The description of the incomplete cleanup.
            failures: The descriptions of individual release failures.
        """
        super().__init__(message)
        self.failures = failures

    def __reduce__(self) -> tuple[object, ...]:
        """Pickle both arguments, because `Exception` keeps only the message."""
        return type(self), (str(self), self.failures), self.__dict__


class MountRecoveryError(DiavlosError):
    """Raised when a mount can't be safely reconciled during recovery."""


class ContainerConfigurationError(DiavlosError):
    """Raised when the options of a Docker session's container are invalid."""


class ForwardConfigurationError(DiavlosError):
    """Raised when typed port-forward configuration is invalid."""


class ForwardSetupError(DiavlosError):
    """Raised when a port forward can't be established."""


class ForwardCleanupError(DiavlosError):
    """Raised when a port forward can't be released completely."""

    def __init__(self, message: str, failures: list[CleanupFailure]) -> None:
        """Initialize an aggregate forward cleanup error.

        Args:
            message: The description of the incomplete cleanup.
            failures: The descriptions of individual release failures.
        """
        super().__init__(message)
        self.failures = failures

    def __reduce__(self) -> tuple[object, ...]:
        """Pickle both arguments, because `Exception` keeps only the message."""
        return type(self), (str(self), self.failures), self.__dict__


class SessionCleanupError(DiavlosError):
    """Raised when cleanup leaves one or more session-owned resources behind."""

    def __init__(self, handle_id: str, failures: list[CleanupFailure]) -> None:
        """Initialize the error with the session handle and cleanup failures.

        Args:
            handle_id: The identifier of the session whose cleanup failed.
            failures: The descriptions of each failed cleanup operation.
        """
        super().__init__(f"Cleanup failed for session {handle_id!r}")
        self.handle_id = handle_id
        self.failures = failures

    def __reduce__(self) -> tuple[object, ...]:
        """Pickle both arguments, because `Exception` keeps only the message."""
        return type(self), (self.handle_id, self.failures), self.__dict__


class SessionStateError(DiavlosError):
    """Raised when an operation is incompatible with a session lifecycle state."""


class SessionBusyError(SessionStateError):
    """Raised when another process or task holds the session of a registry file."""


class SessionHostError(DiavlosError):
    """Raised when a session is on a host that the `Diavlos` it is asked of doesn't reach."""


class SessionSetupError(DiavlosError):
    """Raised when a session fails to initialize or connect.

    Attributes:
        handle_id: The handle of the session being created, or `None` if there is none.
        cleanup_error: The failure of the rollback, or `None`.
        failed_step: The step of the creation that failed, or `None` if it is none of them or
            the error isn't from a creation.
    """

    def __init__(
        self,
        message: str,
        *,
        handle_id: str | None = None,
        cleanup_error: SessionCleanupError | None = None,
        failed_step: SetupStep | None = None,
    ) -> None:
        """Initialize a setup error with optional lifecycle recovery context.

        Args:
            message: The description of the setup failure.
            handle_id: The provisional session identifier available for cleanup.
            cleanup_error: The cleanup failure raised while rolling back setup.
            failed_step: The step of the creation that failed.
        """
        super().__init__(message)
        self.handle_id = handle_id
        self.cleanup_error = cleanup_error
        self.failed_step = failed_step


class SessionNameError(SessionSetupError):
    """Raised when the name of a new session is taken, or not valid for its type."""


class NoUsableToolError(SessionSetupError):
    """Raised when no tool on the host can start an automatic session.

    Nothing is left of the attempts.

    Attributes:
        tools: The name of each session type and why it was passed over, the preferred type first.
            A reason can hold the text of an error.
    """

    def __init__(self, tools: list[tuple[str, str]]) -> None:
        """Initialize the error with the reason for each type.

        Args:
            tools: The name of each session type and why it was passed over.
        """
        reasons = "; ".join(f"{session_type}: {reason}" for session_type, reason in tools)
        super().__init__(f"No tool can start the session: {reasons or 'no type takes part'}")
        self.tools = tools

    def __reduce__(self) -> tuple[object, ...]:
        """Pickle the argument, because `Exception` keeps only the message."""
        return type(self), (self.tools,), self.__dict__


class RegistryDataError(DiavlosError):
    """Raised when session registry data has an invalid structure."""


class RegistryConflictError(DiavlosError):
    """Raised when another process changed a session that a registry file is asked to change."""


class RegistryLockError(DiavlosError):
    """Raised when another process holds the lock of a registry file for too long."""


class TransportError(DiavlosError):
    """Raised when transport or command execution fails.

    Attributes:
        exit_code: The nonzero exit code of the command, or `None` if none is known, for example
            because the connection failed. An exit code of 255 over SSH counts as unknown, because
            ssh also exits with it for its own failures. A failed copy has none.
    """

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        """Initialize the error with the exit code of a failed command, if there is one.

        Args:
            message: The description of the failure.
            exit_code: The nonzero exit code of the command, or `None` if none is known.
        """
        super().__init__(message)
        self.exit_code = exit_code


class SessionExecutionError(DiavlosError):
    """Raised when a command fails in a session, or its result or output can't be read.

    Attributes:
        exit_code: The nonzero exit code of the command, or `None` if the error isn't about one.
        stdout: The end of what an `exec_cmd()` command had written to its standard output when the
            session ended, or an empty string. The message never holds it.
        stderr: The same for its standard error.
    """

    def __init__(
        self, message: str, *, exit_code: int | None = None, stdout: str = "", stderr: str = ""
    ) -> None:
        """Initialize the error with what is known about a failed command.

        Args:
            message: The description of the failure.
            exit_code: The nonzero exit code of the command, or `None` if the error isn't about one.
            stdout: The end of the standard output of a command that the session ended with.
            stderr: The end of its standard error.
        """
        super().__init__(message)
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class SessionTimeoutError(DiavlosError):
    """Raised when a command doesn't finish inside a session before its timeout.

    The command keeps running, because sessions outlive the caller by design. A timeout
    means that Diavlos stopped waiting, not that the command stopped.

    Attributes:
        stdout: The end of what an `exec_cmd()` command had written to its standard output, or an
            empty string if that isn't known. The message never holds it.
        stderr: The same for its standard error.
    """

    def __init__(self, message: str, *, stdout: str = "", stderr: str = "") -> None:
        """Initialize the error with what the command had written, if that is known.

        Args:
            message: The description of the timeout.
            stdout: The end of the standard output so far.
            stderr: The end of the standard error so far.
        """
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


class BatchSyncError(DiavlosError):
    """Raised when one or more transfers fail during a batch sync operation."""

    def __init__(self, message: str, errors: list[SyncFailure]) -> None:
        """Initialize the batch sync error with individual transfer failures.

        Args:
            message: The summary error message.
            errors: The details of each failed transfer.
        """
        super().__init__(message)
        self.errors = errors

    def __reduce__(self) -> tuple[object, ...]:
        """Pickle both arguments, because `Exception` keeps only the message."""
        return type(self), (str(self), self.errors), self.__dict__
