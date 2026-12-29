# SPDX-License-Identifier: Apache-2.0
"""Ownership records for the external resources of a session.

A session records each runtime and directory it owns as a locator plus the acquisition state
it reached. Mount and forward records hold the same states. Cleanup reads the records and
releases only what they show as acquiring or owned.
"""

from collections.abc import Callable, Iterable, Mapping
from enum import StrEnum
from typing import NamedTuple, TypeVar, cast

from diavlos.exceptions import DiavlosError, SessionSetupError

_T = TypeVar("_T")


class ResourceState(StrEnum):
    """Acquisition states persisted for a session-owned resource."""

    PLANNED = "planned"
    ACQUIRING = "acquiring"
    RESTORING = "restoring"
    """Owned before, and now being acquired again; only mounts reach it."""
    OWNED = "owned"
    RELEASED = "released"

    @property
    def needs_release(self) -> bool:
        """Whether something external may still exist in this state."""
        return self.unfinished or self is ResourceState.OWNED

    @property
    def unfinished(self) -> bool:
        """Whether an acquisition was begun and isn't known to have ended."""
        return self in {ResourceState.ACQUIRING, ResourceState.RESTORING}


class OwnedResource(NamedTuple):
    """A locator and the acquisition state recorded for it."""

    locator: str
    state: ResourceState

    def to_dict(self, locator_key: str) -> dict[str, str]:
        """Return the JSON-compatible record for this resource.

        Args:
            locator_key: The field name holding the locator, such as `path` or `container_id`.

        Returns:
            The resource record.
        """
        return {locator_key: self.locator, "state": self.state.value}

    def released(self) -> "OwnedResource":
        """Return the same resource marked released.

        Returns:
            A copy in the released state.
        """
        return OwnedResource(self.locator, ResourceState.RELEASED)

    @property
    def needs_release(self) -> bool:
        """Whether something external may still exist in the recorded state.

        Returns:
            `False` if the resource is planned or released; `True` otherwise.
        """
        return self.state.needs_release


def parse_owned_resource(
    raw: object,
    locator_key: str,
    what: str,
    error_type: type[DiavlosError] = SessionSetupError,
) -> OwnedResource:
    """Validate one persisted resource record.

    Args:
        raw: The persisted record.
        locator_key: The field name holding the locator, such as `path` or `container_id`.
        what: A noun naming the resource in error messages, such as `dtach runtime`.
        error_type: The exception raised for an invalid record.

    Returns:
        The recorded locator and state.

    Raises:
        DiavlosError: Of `error_type`, if the record is malformed.
    """
    if not isinstance(raw, Mapping):
        msg = f"Invalid persisted {what} ownership metadata"
        raise error_type(msg)
    record = cast("Mapping[str, object]", raw)
    locator = record.get(locator_key)
    if not isinstance(locator, str) or not locator:
        msg = f"Invalid persisted {what} locator"
        raise error_type(msg)
    state = record.get("state")
    if not isinstance(state, str) or state not in set(ResourceState):
        msg = f"Invalid persisted {what} state {state!r}"
        raise error_type(msg)
    return OwnedResource(locator, ResourceState(state))


def parse_records(
    raw: object,
    decode: Callable[[Mapping[str, object]], _T],
    noun: str,
    error_type: type[DiavlosError],
) -> list[_T]:
    """Decode each member of a serialized ownership collection, in order.

    Args:
        raw: The serialized collection, or `None` for an unrecorded collection.
        decode: A function that restores one member from its serialized mapping.
        noun: The noun for one member in error messages.
        error_type: The exception raised for a malformed collection.

    Returns:
        The decoded members.

    Raises:
        DiavlosError: Of `error_type`, if the collection or a member is malformed.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        msg = f"Registry data requires a list of serialized {noun}s"
        raise error_type(msg)
    members: list[_T] = []
    for item in cast("list[object]", raw):
        if not isinstance(item, Mapping):
            msg = f"Each recorded {noun} must be a serialized resolved {noun}"
            raise error_type(msg)
        members.append(decode(cast("Mapping[str, object]", item)))
    return members


def string_field(data: Mapping[str, object], field: str, error_type: type[DiavlosError]) -> str:
    """Return a field of a serialized value that must hold a string.

    Args:
        data: The serialized value, which has the field.
        field: The name of the field.
        error_type: The exception to raise.

    Returns:
        The string.

    Raises:
        DiavlosError: If the field holds anything else; an instance of `error_type`.
    """
    value = data[field]
    if not isinstance(value, str):
        msg = f"{field} must be a string"
        raise error_type(msg)
    return value


def optional_string_field(
    data: Mapping[str, object], field: str, error_type: type[DiavlosError]
) -> str | None:
    """Return a field of a serialized value that must hold a string or null.

    Args:
        data: The serialized value, which has the field.
        field: The name of the field.
        error_type: The exception to raise.

    Returns:
        The string, or `None` for null.

    Raises:
        DiavlosError: If the field holds anything else; an instance of `error_type`.
    """
    value = data[field]
    if value is not None and not isinstance(value, str):
        msg = f"{field} must be a string or null"
        raise error_type(msg)
    return value


def state_field(data: Mapping[str, object], error_type: type[DiavlosError]) -> ResourceState:
    """Return the acquisition state of a serialized resource, from its field `state`.

    Args:
        data: The serialized resource, which has the field.
        error_type: The exception to raise.

    Returns:
        The state.

    Raises:
        DiavlosError: If the field holds no such state; an instance of `error_type`.
    """
    state = string_field(data, "state", error_type)
    try:
        return ResourceState(state)
    except ValueError as exc:
        msg = f"state must be a valid resource state: {state!r}"
        raise error_type(msg) from exc


def require_fields(
    data: Mapping[str, object],
    fields: Iterable[str],
    noun: str,
    error_type: type[DiavlosError],
) -> None:
    """Refuse a serialized value that lacks a field.

    A default would guess at what the record doesn't say. A resource without its state, for
    example, would look as if it was never made, and a release would leave it behind.

    Args:
        data: The serialized value.
        fields: The fields that it must have.
        noun: The noun for the value in the error message.
        error_type: The exception to raise.

    Raises:
        DiavlosError: If a field is missing; an instance of `error_type`.
    """
    if missing := [field for field in fields if field not in data]:
        msg = f"Serialized {noun} is missing {', '.join(missing)}"
        raise error_type(msg)
