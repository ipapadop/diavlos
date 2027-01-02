# SPDX-License-Identifier: Apache-2.0
"""What a caller asks of a session whose type Diavlos picks.

This module imports only models, because the session base class needs it.
"""

from dataclasses import dataclass
from typing import Any

from diavlos.forward.models import ForwardSpec, ReverseForwardSpec
from diavlos.mount.models import MountSpec, SSHFSConfig
from diavlos.tools import Feature


@dataclass(frozen=True, slots=True)
class AutomaticRequest:
    """The arguments of an automatic creation, which each type maps to its own.

    Attributes:
        workspace: The directory the session starts in. It is on the host, or in the container if
            `required_features` has `Feature.ISOLATION`. A relative path on the host starts with
            `./`.
        required_features: The features that the session must have.
        image: The container image, or `None`. Given only with `Feature.ISOLATION`.
        mounts: The caller directories the session mounts.
        mount_config: The SSHFS configuration of the mounts, or `None`.
        forwards: The ports of the session to make reachable on the caller's machine.
        reverse_forwards: The ports of the caller's machine to make reachable from the session.
        session_root_parent: The normalized absolute directory on the host that holds the
            session root, or `None` for `/tmp`.
        name: The name that the user sees in the tool, or `None` for a generated one. A type
            whose sessions have no name ignores it.
    """

    workspace: str
    required_features: frozenset[Feature]
    image: str | None
    mounts: tuple[MountSpec, ...]
    mount_config: SSHFSConfig | None
    forwards: tuple[ForwardSpec, ...]
    reverse_forwards: tuple[ReverseForwardSpec, ...]
    session_root_parent: str | None
    name: str | None = None

    def resource_options(self) -> dict[str, Any]:
        """Return the arguments that every built-in type takes under the same name.

        Returns:
            The mounts, their configuration, the forwards, and the reverse forwards.
        """
        return {
            "mounts": self.mounts,
            "mount_config": self.mount_config,
            "forwards": self.forwards,
            "reverse_forwards": self.reverse_forwards,
        }
