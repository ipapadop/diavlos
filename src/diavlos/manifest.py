# SPDX-License-Identifier: Apache-2.0
"""Loading and resolving batch file-sync mappings from JSON manifests."""

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple, cast


class SyncMapping(NamedTuple):
    """One resolved file transfer from a manifest."""

    src: str
    dest: str


_BRACES = re.compile(r"\{\{|\}\}|\{([^{}]*)\}")
"""A doubled brace, which stands for a literal one, or a `{name}` placeholder."""


def resolve_manifest(
    path: str | os.PathLike[str],
    base_path: str | os.PathLike[str] | None,
    variables: Mapping[str, str],
) -> list[SyncMapping]:
    """Load a JSON manifest and return its resolved source-to-destination mappings.

    In `src` and `dest`, environment variables such as `$NAME` are expanded from the caller's
    environment, then `{name}` placeholders are filled from `variables`. Unset variables and
    unknown placeholders stay as they are. `{{` and `}}` stand for literal braces.

    Args:
        path: The path to the JSON manifest file.
        base_path: The base directory for relative sources. Defaults to the manifest directory.
        variables: The values substituted into `{name}` placeholders.

    Returns:
        The resolved mappings.

    Raises:
        ValueError: If the manifest can't be read or is malformed.
    """
    manifest_path = Path(path)
    base = Path(base_path) if base_path is not None else manifest_path.resolve().parent

    try:
        data: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    except OSError as e:
        msg = f"Could not read manifest file: {e}"
        raise ValueError(msg) from e
    except json.JSONDecodeError as e:
        msg = f"Invalid JSON in manifest file: {e}"
        raise ValueError(msg) from e

    if not isinstance(data, list):
        msg = "Manifest file must contain a list of mappings"
        raise ValueError(msg)

    resolved: list[SyncMapping] = []
    for i, entry in enumerate(cast("list[object]", data)):
        if not isinstance(entry, dict) or not {"src", "dest"} <= entry.keys():
            msg = f"Mapping at index {i} must be a dictionary with 'src' and 'dest' keys"
            raise ValueError(msg)

        mapping = cast("dict[str, object]", entry)
        raw_src, raw_dest = mapping["src"], mapping["dest"]
        if not isinstance(raw_src, str) or not isinstance(raw_dest, str):
            msg = f"Mapping at index {i} must have string 'src' and 'dest' values"
            raise ValueError(msg)

        src = _substitute(os.path.expandvars(raw_src), variables)
        dest = _substitute(os.path.expandvars(raw_dest), variables)

        if not src:
            # Joined to the base, it would name the whole base directory.
            msg = f"Mapping at index {i} has an empty 'src': {raw_src!r}"
            raise ValueError(msg)
        if not Path(src).is_absolute():
            src = str(base / src)

        resolved.append(SyncMapping(src, dest))

    return resolved


def _substitute(value: str, variables: Mapping[str, str]) -> str:
    """Fill `{name}` placeholders, leaving unknown and malformed ones untouched.

    Args:
        value: The manifest value to substitute into.
        variables: The values substituted into `{name}` placeholders.

    Returns:
        The substituted value, with each doubled brace replaced by a single one.
    """
    # Group 1 is `None` only for a doubled brace.
    return _BRACES.sub(
        lambda match: match[0][0] if match[1] is None else variables.get(match[1], match[0]), value
    )
