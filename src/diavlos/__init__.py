# SPDX-License-Identifier: Apache-2.0
"""Diavlos manages local and remote shell-like sessions."""

import logging
from typing import TYPE_CHECKING

from .automatic_request import AutomaticRequest
from .command import Command, CommandResult
from .container_options import ContainerOptions
from .diavlos import Diavlos, ReconcileReport, SessionStatus
from .exceptions import (
    BatchSyncError,
    CleanupFailure,
    ContainerConfigurationError,
    DiavlosError,
    ForwardCleanupError,
    ForwardConfigurationError,
    ForwardSetupError,
    MountCleanupError,
    MountConfigurationError,
    MountRecoveryError,
    MountSetupError,
    NoUsableToolError,
    RegistryConflictError,
    RegistryDataError,
    RegistryLockError,
    SessionBusyError,
    SessionCleanupError,
    SessionExecutionError,
    SessionHostError,
    SessionNameError,
    SessionSetupError,
    SessionStateError,
    SessionTimeoutError,
    SyncFailure,
    TransportError,
)
from .forward import ForwardSpec, ResolvedForward, ResolvedReverseForward, ReverseForwardSpec
from .manifest import SyncMapping, resolve_manifest
from .mount import MountAccess, MountSpec, ResolvedMount, SSHFSConfig
from .registry import FileSessionRegistry, SessionRegistry, UnreadableRecord
from .registry.resources import ResourceState
from .runtime import RuntimeStatus
from .session import (
    DtachSession,
    EndedSession,
    Job,
    JobOutput,
    JobStatus,
    ScreenSession,
    Session,
    SessionFactory,
    TmuxSession,
    register_session,
    terminating,
)
from .session_type import SessionType
from .tools import Feature, ToolStatus
from .transport import LocalTransport, SSHTransport, Transport
from .unrecorded import UnrecordedReport, UnrecordedSession

if TYPE_CHECKING:
    # Typed for checkers only; at runtime `__getattr__` imports it on first use.
    from .session.docker_session import DockerSession

# The application decides what happens to the records. Without a handler here, Python would print
# warnings to stderr in an application that configures no logging.
logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__: list[str] = [
    "AutomaticRequest",
    "BatchSyncError",
    "CleanupFailure",
    "Command",
    "CommandResult",
    "ContainerConfigurationError",
    "ContainerOptions",
    "Diavlos",
    "DiavlosError",
    "DockerSession",
    "DtachSession",
    "EndedSession",
    "Feature",
    "FileSessionRegistry",
    "ForwardCleanupError",
    "ForwardConfigurationError",
    "ForwardSetupError",
    "ForwardSpec",
    "Job",
    "JobOutput",
    "JobStatus",
    "LocalTransport",
    "MountAccess",
    "MountCleanupError",
    "MountConfigurationError",
    "MountRecoveryError",
    "MountSetupError",
    "MountSpec",
    "NoUsableToolError",
    "ReconcileReport",
    "RegistryConflictError",
    "RegistryDataError",
    "RegistryLockError",
    "ResolvedForward",
    "ResolvedMount",
    "ResolvedReverseForward",
    "ResourceState",
    "ReverseForwardSpec",
    "RuntimeStatus",
    "SSHFSConfig",
    "SSHTransport",
    "ScreenSession",
    "Session",
    "SessionBusyError",
    "SessionCleanupError",
    "SessionExecutionError",
    "SessionFactory",
    "SessionHostError",
    "SessionNameError",
    "SessionRegistry",
    "SessionSetupError",
    "SessionStateError",
    "SessionStatus",
    "SessionTimeoutError",
    "SessionType",
    "SyncFailure",
    "SyncMapping",
    "TmuxSession",
    "ToolStatus",
    "Transport",
    "TransportError",
    "UnreadableRecord",
    "UnrecordedReport",
    "UnrecordedSession",
    "register_session",
    "resolve_manifest",
    "terminating",
]


if not TYPE_CHECKING:
    # Hidden from checkers, for which it would make every name exist.
    def __getattr__(name: str) -> object:
        """Import `DockerSession` on first use, so importing Diavlos skips the Docker SDK.

        Args:
            name: The attribute looked up on the package.

        Returns:
            The Docker session class.

        Raises:
            AttributeError: For any other name.
        """
        if name == "DockerSession":
            from .session.docker_session import DockerSession

            return DockerSession
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
