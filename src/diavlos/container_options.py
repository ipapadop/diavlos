# SPDX-License-Identifier: Apache-2.0
"""Typed options of the container that a Docker session creates.

This module doesn't import the Docker SDK, so importing Diavlos still skips it.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from .exceptions import ContainerConfigurationError

_SDK_ARGUMENTS = {"cpus": "nano_cpus", "gpus": "device_requests"}
"""The Docker SDK argument that each field with a name of its own sets."""


@dataclass(frozen=True, slots=True)
class ContainerOptions:
    """How to configure the container of a Docker session.

    A field left at `None` isn't sent, so the image or the Docker daemon decides. The options aren't
     recorded in the registry. `environment` and `extra` can hold secrets, so the `repr` leaves
    them out, but `docker inspect` shows them to anyone who can reach the daemon.

    Attributes:
        environment: The environment variables of the container and of every command run in it.
        working_dir: The directory in the container that commands start in.
        user: The user that commands run as: a name or UID, optionally followed by `:` and a group.
        command: The command of the main process. The session runs commands only while this process
            does.
        entrypoint: The program of the main process, which receives `command` as arguments.
        mem_limit: The memory limit in bytes, or with a unit, such as `8g`.
        cpus: The number of CPUs the container can use, such as `1.5`.
        gpus: The number of GPUs to attach, or `all`. The Docker host needs a GPU runtime.
        devices: The host devices to add, each as `host path:container path:permissions`, such as
            `/dev/fuse:/dev/fuse:rwm`.
        network: An existing network to join instead of the default one. Diavlos neither creates nor
            removes it. Without an address of its own, as on `host` or `none`, a container can have
            no forwards.
        extra: Any other keyword arguments of `docker.models.containers.ContainerCollection.run`.
            They aren't checked, and override the fields above. `cpus` and `gpus` aren't Docker SDK
            arguments: override them with `nano_cpus` and `device_requests`.
    """

    RESERVED: ClassVar[frozenset[str]] = frozenset(
        {"auto_remove", "detach", "image", "labels", "name", "ports", "remove", "volumes"}
    )
    """Arguments that `extra` can't set, because Diavlos sets them to own and release what it
    creates."""

    environment: Mapping[str, str] | None = field(default=None, repr=False)
    working_dir: str | None = None
    user: str | None = None
    command: str | Sequence[str] | None = None
    entrypoint: str | Sequence[str] | None = None
    mem_limit: int | str | None = None
    cpus: float | None = None
    gpus: int | Literal["all"] | None = None
    devices: Sequence[str] = ()
    network: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict[str, Any], repr=False)

    def __post_init__(self) -> None:
        """Check what Docker would misread or couldn't report clearly.

        Raises:
            ContainerConfigurationError: If a field is invalid, or `extra` sets a reserved
                argument, `cpus`, or `gpus`.
        """
        if self.cpus is not None and not self.cpus > 0:
            msg = f"cpus must be more than zero: {self.cpus!r}"
            raise ContainerConfigurationError(msg)
        # Docker reads a count of -1 as every GPU, and `True` as one.
        if self.gpus not in {None, "all"} and (
            isinstance(self.gpus, bool) or not isinstance(self.gpus, int) or self.gpus < 1
        ):
            msg = f"gpus must be 'all' or a whole number, one or more: {self.gpus!r}"
            raise ContainerConfigurationError(msg)
        if isinstance(self.devices, str):
            msg = f"devices must be a sequence of devices, not one string: {self.devices!r}"
            raise ContainerConfigurationError(msg)
        for name, argument in _SDK_ARGUMENTS.items():
            if name in self.extra:
                msg = f"extra cannot set {name}: the Docker SDK calls it {argument}"
                raise ContainerConfigurationError(msg)
        if reserved := sorted(self.RESERVED & self.extra.keys()):
            msg = (
                f"extra cannot set {', '.join(reserved)}: Diavlos sets these itself. Use the "
                "arguments of the session for its name, mounts, and forwards"
            )
            raise ContainerConfigurationError(msg)
