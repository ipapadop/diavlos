# SPDX-License-Identifier: Apache-2.0
"""Decoding of mount ownership collections from registry data."""

from diavlos.exceptions import MountConfigurationError
from diavlos.mount.models import ResolvedMount
from diavlos.registry.resources import parse_records


def parse_mounts(raw: object) -> list[ResolvedMount]:
    """Return the mounts in a serialized ownership collection.

    Args:
        raw: The serialized collection, or `None` for an unrecorded collection.

    Returns:
        The recorded mounts in their original order.

    Raises:
        MountConfigurationError: If the collection or a member is malformed.
    """
    return parse_records(raw, ResolvedMount.from_dict, "mount", MountConfigurationError)
