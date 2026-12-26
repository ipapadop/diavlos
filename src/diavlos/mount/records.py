# SPDX-License-Identifier: Apache-2.0
"""Decoding of mount ownership collections from registry data."""

from collections.abc import Mapping
from typing import cast

from diavlos.exceptions import MountConfigurationError
from diavlos.mount.models import ResolvedMount


def parse_mounts(raw: object) -> list[ResolvedMount]:
    """Return the mounts in a serialized ownership collection.

    Args:
        raw: The serialized collection, or `None` for an unrecorded collection.

    Returns:
        The recorded mounts in their original order.

    Raises:
        MountConfigurationError: If the collection or a member is malformed.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        msg = "Mounted registry data requires a list of serialized mounts"
        raise MountConfigurationError(msg)
    mounts: list[ResolvedMount] = []
    for item in cast("list[object]", raw):
        if not isinstance(item, Mapping):
            msg = "Each recorded mount must be a serialized resolved mount"
            raise MountConfigurationError(msg)
        mounts.append(ResolvedMount.from_dict(cast("Mapping[str, object]", item)))
    return mounts
