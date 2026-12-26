# SPDX-License-Identifier: Apache-2.0
"""Decoding of forward ownership collections from registry data."""

from collections.abc import Callable, Mapping
from typing import TypeVar, cast

from diavlos.exceptions import ForwardConfigurationError
from diavlos.forward.models import ResolvedForward, ResolvedReverseForward

_T = TypeVar("_T")


def parse_forwards(raw: object) -> list[ResolvedForward]:
    """Return the forwards in a serialized ownership collection.

    Args:
        raw: The serialized collection, or `None` for an unrecorded collection.

    Returns:
        The recorded forwards in their original order.

    Raises:
        ForwardConfigurationError: If the collection or a member is malformed.
    """
    return _parse_records(raw, ResolvedForward.from_dict, "forward")


def parse_reverse_forwards(raw: object) -> list[ResolvedReverseForward]:
    """Return the reverse forwards in a serialized ownership collection.

    Args:
        raw: The serialized collection, or `None` for an unrecorded collection.

    Returns:
        The recorded reverse forwards in their original order.

    Raises:
        ForwardConfigurationError: If the collection or a member is malformed.
    """
    return _parse_records(raw, ResolvedReverseForward.from_dict, "reverse forward")


def _parse_records(
    raw: object, decode: Callable[[Mapping[str, object]], _T], noun: str
) -> list[_T]:
    """Decode each member of a serialized collection, in order.

    Args:
        raw: The serialized collection, or `None` for an unrecorded collection.
        decode: A function that restores one member from its serialized mapping.
        noun: The noun for one member in error messages.

    Returns:
        The decoded members.

    Raises:
        ForwardConfigurationError: If the collection or a member is malformed.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        msg = f"Registry data requires a list of serialized {noun}s"
        raise ForwardConfigurationError(msg)
    members: list[_T] = []
    for item in cast("list[object]", raw):
        if not isinstance(item, Mapping):
            msg = f"Each recorded {noun} must be a serialized resolved {noun}"
            raise ForwardConfigurationError(msg)
        members.append(decode(cast("Mapping[str, object]", item)))
    return members
