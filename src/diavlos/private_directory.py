# SPDX-License-Identifier: Apache-2.0
"""Creating a private working directory under a fixed root in a shared directory.

Sessions keep their working files under a fixed root in `/tmp` on the destination, named
after the session handle. Any local user can create such a name first, and could then read,
rename, or redirect what the session writes there. A root is therefore used only if it is a
real directory, owned by the destination user, with no group or other permissions.
"""

import shlex
from pathlib import PurePosixPath


def private_root_command(root: PurePosixPath, *, create: bool = True) -> str:
    """Render a POSIX command that creates `root` if absent and verifies it is private.

    The command sets `umask 077` for the rest of the shell, so a caller may append writes
    that must stay private. It creates `root` with mode 0700 if absent, then fails unless it
    is a directory, not a symlink, owned by the current user, with mode exactly 0700.

    Args:
        root: The fixed root, directly inside a shared directory such as `/tmp`.
        create: If `True`, creates `root` if it is absent. If `False`, an absent root fails the
            check.

    Returns:
        A shell command that exits non-zero, with a message on standard error, if the root isn't
        private.
    """
    quoted_root = shlex.quote(str(root))
    message = shlex.quote(f"diavlos: {root} is not a private directory of this user")
    make = (
        f"[ -e {quoted_root} ] || [ -L {quoted_root} ] || mkdir -m 0700 -- {quoted_root}; "
        if create
        else ""
    )
    return (
        f"umask 077; {make}"
        f'if [ -n "$(find {quoted_root} -prune -type d -user "$(id -u)" -perm 700 2>/dev/null)" ]; '
        f"then :; else printf '%s\\n' {message} >&2; false; fi"
    )


def owned_root_command(root: PurePosixPath, body: str) -> str:
    """Render a POSIX command that runs `body` only while `root` is a directory of this user.

    A root that is absent, a symlink, or owned by someone else, as when another user
    re-created the name, holds nothing of the session, so removal leaves it alone.

    Args:
        root: The fixed root `body` acts in.
        body: The shell command to run, typically removing what Diavlos made in the root.

    Returns:
        The guarded shell command, which succeeds without running `body` for any other root.
    """
    quoted_root = shlex.quote(str(root))
    return (
        f"if [ -d {quoted_root} ] && [ ! -L {quoted_root} ] && [ -O {quoted_root} ]; "
        f"then {body}; fi"
    )


def private_directory_command(
    directory: PurePosixPath, *, root: PurePosixPath | None = None
) -> str:
    """Render a POSIX command that creates `directory` inside a verified private root.

    The root is created and verified as `private_root_command` describes. Directories
    between the root and `directory` are created if absent; nobody else can have made them,
    since only the user can create entries in the root. `directory` is created with mode
    0700 and must not already exist.

    Args:
        directory: The directory to create.
        root: The fixed root `directory` lives in; its parent if `None`.

    Returns:
        A shell command that exits non-zero, with a message on standard error, if the root isn't
        private or `directory` can't be created.

    Raises:
        ValueError: If `root` isn't a proper ancestor of `directory`.
    """
    parent = directory.parent
    root = parent if root is None else root
    if not directory.is_relative_to(root) or directory == root:
        msg = f"{directory} is not inside {root}"
        raise ValueError(msg)
    create = f"mkdir -m 0700 -- {shlex.quote(str(directory))}"
    if parent != root:
        create = f"mkdir -p -- {shlex.quote(str(parent))} && {create}"
    return f"{private_root_command(root)} && {create}"
