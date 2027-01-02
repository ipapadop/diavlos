# SPDX-License-Identifier: Apache-2.0
"""The names of session types."""

import re
from enum import StrEnum

SESSION_TYPE_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
"""The name of a session type, as a registry record stores it."""


class SessionType(StrEnum):
    """The session types that Diavlos provides.

    A session type is a name. `register_session_type` adds one for a custom backend.
    """

    DOCKER = "docker"
    TMUX = "tmux"
    DTACH = "dtach"
    SCREEN = "screen"


def session_type_name(session_type: object) -> str:
    """Return the name of a session type after checking its form.

    Args:
        session_type: A `SessionType` or the name of a custom session type.

    Returns:
        The name as a plain string.

    Raises:
        ValueError: If the name isn't 1 to 32 lowercase letters, digits, `_`, or `-`, starting with
            a letter or digit.
    """
    if not isinstance(session_type, str) or not SESSION_TYPE_PATTERN.fullmatch(session_type):
        msg = (
            f"A session type must be 1 to 32 lowercase letters, digits, '_', or '-', starting "
            f"with a letter or digit: {session_type!r}"
        )
        raise ValueError(msg)
    # A plain string, also for a member of an enum that mixes in `str`.
    return str.__str__(session_type)
