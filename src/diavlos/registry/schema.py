# SPDX-License-Identifier: Apache-2.0
"""Registry entry shape: lifecycle states, per-type schemas, and validation."""

import re
from enum import StrEnum
from types import UnionType
from typing import (
    Any,
    NamedTuple,
    NotRequired,
    Required,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

from diavlos.exceptions import RegistryDataError, SessionStateError
from diavlos.session_type import session_type_name

SCHEMA_VERSION = 2
ENTRY_KEYS = frozenset({"schema_version", "type", "state", "data", "user_data"})

MAX_HANDLE_ID_LENGTH = 40
"""Longest handle ID the registry stores.

A generated handle is a 36-character UUID. Forward control sockets are named after the
handle, and a socket path is limited to 104 or 108 bytes, so the cap bounds that name. It
doesn't guarantee a fit: the control directory's own length varies by host.
"""

HANDLE_ID_PATTERN = re.compile(rf"[A-Za-z0-9][A-Za-z0-9_.-]{{0,{MAX_HANDLE_ID_LENGTH - 1}}}")
"""A handle ID. The leading alphanumeric excludes `.`, `..`, and option-like names."""


class SessionRecordState(StrEnum):
    """Lifecycle state for a session registry record."""

    CREATING = "creating"
    ACTIVE = "active"
    CLEANUP_PENDING = "cleanup_pending"


LEGAL_STATE_TRANSITIONS: dict[SessionRecordState, set[SessionRecordState]] = {
    SessionRecordState.CREATING: {
        SessionRecordState.ACTIVE,
        SessionRecordState.CLEANUP_PENDING,
    },
    SessionRecordState.ACTIVE: {SessionRecordState.CLEANUP_PENDING},
    SessionRecordState.CLEANUP_PENDING: set(),
}


class _Schema(NamedTuple):
    """Precomputed session-data schema."""

    fields: dict[str, tuple[type, ...]]
    required: frozenset[str]
    stages_mounts: bool


_SCHEMAS: dict[str, _Schema] = {}


def register_schema(session_type: str, schema: type, *, stages_mounts: bool) -> None:
    """Register the session-data schema for a session type.

    Args:
        session_type: The name of the session type the schema applies to.
        schema: The TypedDict with the required fields `handle_id: str` and `host: str | None`.
            `Diavlos` refuses a record of another host by its `host`. Every field must be a class, a
            parameterized generic such as `list[str]`, or a union of either (`X | None` or
            `Optional[X]`), optionally wrapped in `Required` or `NotRequired`. A parameterized
            generic is validated by its origin type.
        stages_mounts: `True` if sessions of this type stage their mounts in the session root;
            `False` otherwise. Must match the `stages_mounts` of their runtime.

    Raises:
        TypeError: If `handle_id` or `host` is missing or a field annotation is unsupported.
        ValueError: If the session type isn't a valid name.
    """
    type_name = session_type_name(session_type)
    fields: dict[str, tuple[type, ...]] = {}
    required: set[str] = set(getattr(schema, "__required_keys__", ()))
    for name, hint in get_type_hints(schema, include_extras=True).items():
        annotation = hint
        if get_origin(hint) is Required:
            required.add(name)
            annotation = get_args(hint)[0]
        elif get_origin(hint) is NotRequired:
            required.discard(name)
            annotation = get_args(hint)[0]
        is_union = get_origin(annotation) in {Union, UnionType}
        members = get_args(annotation) if is_union else (annotation,)
        # A parameterized generic such as list[str] is checked by its origin, since
        # isinstance() rejects the subscripted form.
        allowed = tuple(get_origin(member) or member for member in members)
        if not all(isinstance(t, type) and t is not Any for t in allowed):
            msg = f"{schema.__name__}.{name} must be a class or a union of classes"
            raise TypeError(msg)
        fields[name] = allowed
    if fields.get("handle_id") != (str,) or "handle_id" not in required:
        msg = f"{schema.__name__} must declare a required handle_id: str"
        raise TypeError(msg)
    if set(fields.get("host", ())) != {str, type(None)} or "host" not in required:
        msg = f"{schema.__name__} must declare a required host: str | None"
        raise TypeError(msg)
    _SCHEMAS[type_name] = _Schema(fields, frozenset(required), stages_mounts)


def stages_mounts(session_type: str) -> bool:
    """Return whether sessions of a registered type stage their mounts in the session root.

    Args:
        session_type: The session type of a stored record.

    Returns:
        The value the type was registered with.

    Raises:
        RegistryDataError: If the session type isn't registered.
    """
    schema = _SCHEMAS.get(session_type)
    if schema is None:
        msg = f"unknown session type {session_type!r}"
        raise RegistryDataError(msg)
    return schema.stages_mounts


def registered_schemas() -> dict[str, _Schema]:
    """Return the schema table itself, for tests that save and restore it.

    Returns:
        The live mapping of session type to precomputed schema.
    """
    return _SCHEMAS


def validate_registry_data(data: object) -> None:
    """Check that `data` is valid registry contents.

    Args:
        data: The candidate registry contents, typically deserialized by the caller.

    Raises:
        RegistryDataError: If the structure or any session entry is invalid.
    """
    if not isinstance(data, dict):
        msg = f"registry data must be a dict, got {type(data).__name__}"
        raise RegistryDataError(msg)
    data = cast("dict[str, object]", data)
    sessions: object = data.get("sessions")
    if not isinstance(sessions, dict):
        msg = "registry data must contain a 'sessions' dict"
        raise RegistryDataError(msg)
    for handle_id, entry in cast("dict[object, object]", sessions).items():
        validate_entry(handle_id, entry)


def validate_handle_id(handle_id: object) -> str:
    """Check that a handle ID is safe to build host paths from.

    Session roots and forward control sockets are named after the handle and later removed,
    so a handle such as `x/../..` would point those removals elsewhere.

    Args:
        handle_id: The candidate handle ID.

    Returns:
        The handle ID, narrowed to `str`.

    Raises:
        RegistryDataError: If the handle isn't a string matching `HANDLE_ID_PATTERN`.
    """
    if not isinstance(handle_id, str):
        msg = f"session handle {handle_id!r} must be a str"
        raise RegistryDataError(msg)
    if not HANDLE_ID_PATTERN.fullmatch(handle_id):
        msg = (
            f"session handle {handle_id!r} must be 1 to {MAX_HANDLE_ID_LENGTH} letters, "
            "digits, '_', '.', or '-', starting with a letter or digit"
        )
        raise RegistryDataError(msg)
    return handle_id


def validate_stop_timeout(stop_timeout: object) -> int:
    """Return a stop timeout after checking that it is a non-negative integer.

    Args:
        stop_timeout: The value to validate. Booleans are refused.

    Returns:
        The validated timeout in seconds.

    Raises:
        ValueError: If the value isn't a non-negative integer.
    """
    if isinstance(stop_timeout, bool) or not isinstance(stop_timeout, int) or stop_timeout < 0:
        msg = f"stop_timeout must be a whole number of seconds, zero or more: {stop_timeout!r}"
        raise ValueError(msg)
    return stop_timeout


def validate_entry(handle_id: object, entry: object) -> None:
    """Check one registry entry's envelope and its session data.

    Args:
        handle_id: The registry key for the session.
        entry: The entry stored under that key.

    Raises:
        RegistryDataError: If the entry is malformed or its data fails its schema.
    """
    if not isinstance(handle_id, str):
        msg = f"session handle {handle_id!r} must be a str"
        raise RegistryDataError(msg)
    if not isinstance(entry, dict) or entry.keys() != ENTRY_KEYS:
        msg = (
            f"session {handle_id!r} must have exactly 'schema_version', 'type', 'state', "
            "'data', and 'user_data'"
        )
        raise RegistryDataError(msg)
    entry = cast("dict[str, object]", entry)
    if entry["schema_version"] != SCHEMA_VERSION:
        msg = f"session {handle_id!r} has unsupported schema_version"
        raise RegistryDataError(msg)
    # The type first, because a list or a mapping can't be looked up in a set.
    if not isinstance(entry["state"], str) or entry["state"] not in set(SessionRecordState):
        msg = f"session {handle_id!r} has unknown state {entry['state']!r}"
        raise RegistryDataError(msg)
    validate_session_data(handle_id, entry["type"], entry["data"])


def validate_session_data(handle_id: str, session_type: object, session_data: object) -> None:
    """Check one session's data against the schema for its type.

    Args:
        handle_id: The registry key for the session.
        session_type: The session type value.
        session_data: The session data to check.

    Raises:
        RegistryDataError: If the handle is unsafe, the type is unknown, or the data doesn't match
            its schema.
    """
    validate_handle_id(handle_id)
    schema = _SCHEMAS.get(session_type) if isinstance(session_type, str) else None
    if schema is None:
        msg = f"session {handle_id!r} has unknown type {session_type!r}"
        raise RegistryDataError(msg)
    if not isinstance(session_data, dict):
        msg = f"session {handle_id!r} data must be a dict"
        raise RegistryDataError(msg)
    session_data = cast("dict[str, object]", session_data)

    if missing := sorted(schema.required - session_data.keys()):
        msg = f"session {handle_id!r} data is missing fields: {', '.join(missing)}"
        raise RegistryDataError(msg)
    if unknown := sorted(map(str, session_data.keys() - schema.fields.keys())):
        msg = f"session {handle_id!r} data has unknown fields: {', '.join(unknown)}"
        raise RegistryDataError(msg)
    for name, allowed in schema.fields.items():
        if name in session_data and not isinstance(session_data[name], allowed):
            msg = (
                f"session {handle_id!r} field {name!r} must be "
                f"{' | '.join(t.__name__ for t in allowed)}"
            )
            raise RegistryDataError(msg)
    if "stop_timeout" in session_data:
        try:
            validate_stop_timeout(session_data["stop_timeout"])
        except ValueError as exc:
            msg = f"session {handle_id!r}: {exc}"
            raise RegistryDataError(msg) from exc
    if session_data["handle_id"] != handle_id:
        msg = f"session {handle_id!r} data has mismatched handle_id"
        raise RegistryDataError(msg)


def validate_state_transition(
    handle_id: str,
    current_state: SessionRecordState,
    state: SessionRecordState,
) -> None:
    """Raise when a requested lifecycle transition isn't legal.

    Args:
        handle_id: The unique handle identifier for the session.
        current_state: The record's current lifecycle state.
        state: The requested lifecycle state.

    Raises:
        SessionStateError: If the transition isn't legal.
    """
    if state not in LEGAL_STATE_TRANSITIONS[current_state]:
        message = (
            f"Session {handle_id!r} cannot transition from "
            f"{current_state.value!r} to {state.value!r}"
        )
        raise SessionStateError(message)
