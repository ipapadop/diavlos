# SPDX-License-Identifier: Apache-2.0
"""Decoding of forward ownership collections from registry data."""

from diavlos.exceptions import ForwardConfigurationError
from diavlos.forward.models import ResolvedForward, ResolvedReverseForward
from diavlos.registry.resources import parse_records


def parse_forwards(raw: object) -> list[ResolvedForward]:
    """Return the forwards in a serialized ownership collection.

    Args:
        raw: The serialized collection, or `None` for an unrecorded collection.

    Returns:
        The recorded forwards in their original order.

    Raises:
        ForwardConfigurationError: If the collection or a member is malformed.
    """
    return parse_records(raw, ResolvedForward.from_dict, "forward", ForwardConfigurationError)


def parse_reverse_forwards(raw: object) -> list[ResolvedReverseForward]:
    """Return the reverse forwards in a serialized ownership collection.

    Args:
        raw: The serialized collection, or `None` for an unrecorded collection.

    Returns:
        The recorded reverse forwards in their original order.

    Raises:
        ForwardConfigurationError: If the collection or a member is malformed.
    """
    return parse_records(
        raw, ResolvedReverseForward.from_dict, "reverse forward", ForwardConfigurationError
    )
