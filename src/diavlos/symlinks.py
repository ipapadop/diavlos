# SPDX-License-Identifier: Apache-2.0
"""Checks that keep a copy from following a symlink out of what it copies.

The copies of the transports follow symlinks. Whoever wrote the tree chooses where its links lead,
so a link could otherwise add any file that the user of the transport can read.
"""

import os
import shlex
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from diavlos.exceptions import TransportError

_SHOWN_LINKS = 3
"""The most links that an error names."""

_PRINT_LINKS_OUT = (
    'base=$1; shift; for link do target=$(readlink -f "$link") || target=; '
    'case $target in "$base"|"$base"/*) ;; *) printf "%s\\n" "$link";; esac; done'
)
"""Script that prints each given link that leads out of the directory given first.

A link that can't be resolved, as on a host without `readlink`, counts as one that leads out."""


def refuse_links_out(source: str | os.PathLike[str]) -> None:
    """Check that no symlink in a local directory leads out of it.

    A source that is itself a symlink is what the caller named, so it is followed. A file has
    nothing to check.

    Args:
        source: The file or directory to copy.

    Raises:
        TransportError: If a symlink in the directory leads out of it.
    """
    if not Path(source).is_dir():
        return
    # Not `Path.resolve`, which raises a `RuntimeError` for a symlink loop.
    root = Path(os.path.realpath(source))
    # The walk follows no link: what a link in the tree leads to is walked in its own place.
    links = [
        path
        for directory, directories, files in os.walk(root)
        for name in (*directories, *files)
        if (path := Path(directory, name)).is_symlink()
        and not Path(os.path.realpath(path)).is_relative_to(root)
    ]
    if links:
        raise links_out_error(os.fspath(source), [str(link.relative_to(root)) for link in links])


def links_out_command(directory: PurePosixPath) -> str:
    """Render printing each symlink below a directory of a host that leads out of it.

    Args:
        directory: The directory.

    Returns:
        A command that prints one path a line, and fails if it can't check every link.
    """
    quoted = shlex.quote(str(directory))
    # Resolved, as the targets are: `/tmp` is itself a symlink on macOS.
    return (
        f"base=$(cd -P -- {quoted} && pwd -P) && "
        f'find {quoted} -type l -exec sh -c {shlex.quote(_PRINT_LINKS_OUT)} sh "$base" {{}} +'
    )


def links_out_error(source: str, links: Sequence[str]) -> TransportError:
    """Build the error for symlinks that lead out of what is copied.

    Args:
        source: The path that the caller asked to copy.
        links: The symlinks.

    Returns:
        The error.
    """
    # As `repr`, because whoever made a link also chose its name.
    shown = ", ".join(repr(link) for link in sorted(links)[:_SHOWN_LINKS])
    more = f" and {len(links) - _SHOWN_LINKS} more" if len(links) > _SHOWN_LINKS else ""
    return TransportError(
        f"Refused to copy {source!r}, because symlinks lead out of it or can't be resolved: "
        f"{shown}{more}"
    )
