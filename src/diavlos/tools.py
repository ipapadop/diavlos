# SPDX-License-Identifier: Apache-2.0
"""What a session type can do on a host.

This module imports nothing from the package, so that runtimes can use it.
"""

from dataclasses import dataclass
from enum import StrEnum


class Feature(StrEnum):
    """Something that a session of a type can do."""

    ATTACH = "attach"
    CAPTURE = "capture"
    JOBS = "jobs"
    INTERRUPT = "interrupt"
    ISOLATION = "isolation"


@dataclass(frozen=True, slots=True)
class ToolStatus:
    """Whether the tool of one session type can be used on a host.

    Attributes:
        session_type: The name of the session type.
        version: The version of the tool, or `None` if it is absent or not readable.
        features: What sessions of the type can do.
        reason: Why the tool is not usable, or `None` if it is usable. It is logged, so it must
            not hold the output of a command or a private value.
    """

    session_type: str
    version: str | None
    features: frozenset[Feature]
    reason: str | None

    @property
    def usable(self) -> bool:
        """Whether the tool can start sessions on the host."""
        return self.reason is None
