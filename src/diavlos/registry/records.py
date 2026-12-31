# SPDX-License-Identifier: Apache-2.0
"""Shared ownership fields for backend session-data schemas."""

from typing import Any, Required, TypedDict


class SessionResourceData(TypedDict, total=False):
    """Ownership fields shared by all session registry schemas; only `session_root` is required."""

    forwards: list[dict[str, Any]]
    mounts: list[dict[str, Any]]
    mount_handle_directory: dict[str, Any]
    mount_late_directory: dict[str, Any]
    mount_config: dict[str, Any]
    process_sessions: dict[str, Any] | None
    reverse_forwards: list[dict[str, Any]]
    runtime: dict[str, Any]
    session_root: Required[dict[str, Any]]
    terminal: dict[str, Any]
