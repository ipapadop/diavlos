# SPDX-License-Identifier: Apache-2.0
"""Implementations of different session types."""

from typing import TYPE_CHECKING

from .docker_data import DockerSessionData
from .dtach_session import DtachSession, DtachSessionData
from .ended_session import EndedSession
from .job import Job, JobHost, JobOutput, JobStatus
from .lifecycle import SessionLifecycle, create_session
from .screen_session import ScreenSession, ScreenSessionData
from .session import Session
from .session_factory import SessionFactory, register_session_type
from .spooled_session import SpooledSession
from .terminating import terminating
from .tmux_session import TmuxSession, TmuxSessionData

if TYPE_CHECKING:
    # Typed for checkers only; at runtime `__getattr__` imports it on first use.
    from .docker_session import DockerSession

__all__: list[str] = [
    "DockerSession",
    "DockerSessionData",
    "DtachSession",
    "DtachSessionData",
    "EndedSession",
    "Job",
    "JobHost",
    "JobOutput",
    "JobStatus",
    "ScreenSession",
    "ScreenSessionData",
    "Session",
    "SessionFactory",
    "SessionLifecycle",
    "SpooledSession",
    "TmuxSession",
    "TmuxSessionData",
    "create_session",
    "register_session_type",
    "terminating",
]


if not TYPE_CHECKING:
    # Hidden from checkers, for which it would make every name exist.
    def __getattr__(name: str) -> object:
        """Import `DockerSession` on first use, so importing the package skips the Docker SDK.

        Args:
            name: The attribute looked up on the package.

        Returns:
            The Docker session class.

        Raises:
            AttributeError: For any other name.
        """
        if name == "DockerSession":
            from .docker_session import DockerSession

            return DockerSession
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
