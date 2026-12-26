# SPDX-License-Identifier: Apache-2.0
"""Fakes shared by the port-forward tests."""

from diavlos.registry import SessionRegistry
from diavlos.session_type import SessionType


def tmux_registry(handle_id: str = "h") -> SessionRegistry:
    registry = SessionRegistry()
    registry.set_session(
        handle_id,
        {
            "handle_id": handle_id,
            "host": "user@host",
            "session_name": "diavlos-h",
            "workspace": "/w",
            "session_root": {"path": f"/tmp/diavlos-session-{handle_id}", "state": "planned"},
        },
        SessionType.TMUX,
    )
    return registry
