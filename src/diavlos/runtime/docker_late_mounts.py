# SPDX-License-Identifier: Apache-2.0
"""The directory of a container that takes mounts added while it runs."""

import posixpath
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from docker.types import Mount

from diavlos.exceptions import MountConfigurationError
from diavlos.mount.models import MountSpec, ResolvedMount


@dataclass(frozen=True)
class LateMountRoot:
    """Where in a container late mounts appear, and which mounts those are.

    A host directory is bound at the root with `rslave` propagation when the container
    starts. A mount made under that directory later then appears in the container too.

    The bind is read-only, because the host mounts at paths in that directory. A container
    that could write there could replace a mount point with a symbolic link, and so have the
    mount made anywhere on the host. Only the directory itself is read-only, so each mount
    keeps an access mode of its own, also when the container restarts.

    Attributes:
        path: The directory in the container, or `None` if the session takes no late mounts.
    """

    path: str | None

    def validate(self, mounts: Sequence[MountSpec]) -> None:
        """Check that the root is a specific absolute path clear of declared mounts.

        Args:
            mounts: The mounts declared at creation.

        Raises:
            MountConfigurationError: If the root isn't normalized and absolute, is `/`, or overlaps
                a declared mount's target.
        """
        root = self.path
        if root is None:
            return
        path = PurePosixPath(root)
        if not path.is_absolute() or posixpath.normpath(root) != root or root == "/":
            msg = f"late_mount_root must be a specific, normalized absolute path: {root!r}"
            raise MountConfigurationError(msg)
        for spec in mounts:
            target = PurePosixPath(posixpath.normpath(spec.target_path))
            if target.is_relative_to(path) or path.is_relative_to(target):
                msg = f"late_mount_root {root!r} overlaps declared mount {spec.target_path!r}"
                raise MountConfigurationError(msg)

    def binds(self, host_directory: str | None) -> list[Mount]:
        """Return the bind that makes later mounts appear in the container.

        Args:
            host_directory: The directory on the Docker host, or `None` if none was made.

        Returns:
            The Docker SDK `mounts` entries; empty if the session takes no late mounts.
        """
        if self.path is None or host_directory is None:
            return []
        bind = Mount(self.path, host_directory, type="bind", read_only=True, propagation="rslave")
        # The SDK has no argument for this option, and `volumes` can't express it.
        bind["BindOptions"]["ReadOnlyNonRecursive"] = True
        return [bind]

    def contains(self, target_path: str) -> bool:
        """Whether a mount target is a direct child of the root.

        Args:
            target_path: The declared target of a mount.

        Returns:
            `True` if a mount there is made under the late-mount directory; `False` otherwise.
        """
        parent = str(PurePosixPath(posixpath.normpath(target_path)).parent)
        return self.path is not None and parent == self.path

    def resolve(
        self, specs: Sequence[MountSpec], host_path: Callable[[MountSpec], str]
    ) -> list[ResolvedMount]:
        """Resolve mounts added to a running container to their paths on its host.

        Args:
            specs: The mounts to add, each targeting a direct child of the root.
            host_path: A function that returns where on the Docker host a late mount is made.

        Returns:
            The mounts, each made under the host directory bound at the root.

        Raises:
            MountConfigurationError: If the session takes no late mounts, or a target isn't a direct
                child of the root.
        """
        if self.path is None:
            msg = "A Docker session takes late mounts only if created with late_mount_root"
            raise MountConfigurationError(msg)
        for spec in specs:
            if not self.contains(spec.target_path):
                msg = (
                    f"A late mount target must be directly under {self.path!r}: "
                    f"{spec.target_path!r}"
                )
                raise MountConfigurationError(msg)
        return [ResolvedMount(spec, host_path(spec)) for spec in specs]

    def require_removable(self, target_path: str) -> None:
        """Reject removing a mount bound into the container when it started.

        Args:
            target_path: The declared target of the mount to remove.

        Raises:
            MountConfigurationError: If the mount isn't under the root; the container holds its bind
                until it stops.
        """
        if not self.contains(target_path):
            msg = (
                f"Mount at {target_path!r} is bound into the container and is released "
                "only with the session"
            )
            raise MountConfigurationError(msg)
