# SPDX-License-Identifier: Apache-2.0
"""Abstract interfaces for destination-host mount providers."""

from abc import ABC, abstractmethod

from diavlos.mount.models import MountHealth, ResolvedMount


class MountProvider(ABC):
    """Common operations required to manage a destination-host mount."""

    @abstractmethod
    async def check_capabilities(self) -> None:
        """Verify that the destination supports this provider.

        Raises:
            MountSetupError: If the destination lacks a capability or can't be inspected.
        """

    @abstractmethod
    async def health(self, mount_path: str, tag: str | None = None) -> MountHealth:
        """Classify a destination mount path's current health.

        Args:
            mount_path: The destination path to inspect.
            tag: The source name the mount was made with, or `None` to accept any mount at the path.

        Returns:
            The observed mount health; `MountHealth.FOREIGN` if `tag` is given and the
            path holds a mount with another source name.

        Raises:
            MountRecoveryError: If the mount can't be inspected.
        """

    @abstractmethod
    async def mount(self, mount: ResolvedMount) -> None:
        """Create the resolved mount on its destination host path, named by its tag.

        Args:
            mount: The resolved mount to create.

        Raises:
            MountConfigurationError: If the provider's configuration can't make the mount.
            MountSetupError: If the mount can't be made.
        """

    @abstractmethod
    async def stop_unfinished(self, tag: str) -> None:
        """End what still tries to make a mount, so that the mount can't appear later.

        Giving up a `mount()` call ends the local side of the transport, but not always the
        program it started on the destination. Not for a mount that was made: ending its
        program can detach it from the processes that use it.

        Args:
            tag: The source name of the mount.

        Raises:
            MountCleanupError: If a program still tries to make the mount.
        """

    @abstractmethod
    async def unmount(self, mount_path: str, tag: str) -> None:
        """Unmount the destination path without forcing or detaching it.

        Args:
            mount_path: The destination path to unmount.
            tag: The source name the mount was made with; the path is unmounted only if its mount
                still has that name.

        Raises:
            MountCleanupError: If the path holds no mount named `tag`, or it can't be unmounted.
        """
