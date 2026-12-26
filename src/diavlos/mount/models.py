# SPDX-License-Identifier: Apache-2.0
"""Typed provider-independent mount and SSHFS configuration models."""

import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from typing import ClassVar, cast

from diavlos.exceptions import MountConfigurationError
from diavlos.registry.resources import ResourceState, require_fields
from diavlos.transport.ssh_transport import validate_host


def _is_absolute(value: object) -> bool:
    """Return whether a value is a string that holds an absolute POSIX path."""
    return isinstance(value, str) and PurePosixPath(value).is_absolute()


class MountAccess(StrEnum):
    """Access modes exposed for session-owned mounts."""

    READ_ONLY = "ro"
    READ_WRITE = "rw"


class MountHealth(StrEnum):
    """Observed health states for a mounted destination path.

    `STALE` means the path holds a mount that fails a health probe or doesn't answer it in
    time. `FOREIGN` means the path holds a mount without the recorded tag. Diavlos didn't
    make that mount, so it neither unmounts it nor mounts over it.
    """

    HEALTHY = "healthy"
    ABSENT = "absent"
    STALE = "stale"
    FOREIGN = "foreign"


@dataclass(frozen=True, slots=True)
class MountSpec:
    """Provider-independent public configuration for one mount.

    Attributes:
        source_path: The absolute path of the directory on the source host.
        target_path: The absolute path at which the session sees the directory.
        access: The access mode of the mount.
    """

    source_path: str
    target_path: str
    access: MountAccess = MountAccess.READ_ONLY

    def __post_init__(self) -> None:
        """Validate absolute source and target paths and normalize access.

        Raises:
            MountConfigurationError: If a path isn't a string, isn't absolute, or starts with `//`.
            ValueError: If `access` isn't a `MountAccess` value.
        """
        object.__setattr__(self, "access", MountAccess(self.access))
        for name, value in (("source_path", self.source_path), ("target_path", self.target_path)):
            # POSIX keeps `//` apart from `/`, so `//w` and `/w` would look like two targets.
            if not _is_absolute(value) or value.startswith("//"):
                msg = f"{name} must be an absolute POSIX path: {value!r}"
                raise MountConfigurationError(msg)

    def to_dict(self) -> dict[str, str]:
        """Return the JSON-compatible public mount representation.

        Returns:
            The mount specification as source path, target path, and access mode.
        """
        return {
            "source_path": self.source_path,
            "target_path": self.target_path,
            "access": self.access.value,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "MountSpec":
        """Restore a mount specification from its serialized representation.

        Args:
            data: The serialized mount specification.

        Returns:
            The restored mount specification.

        Raises:
            MountConfigurationError: If a field is missing or invalid.
        """
        try:
            return cls(
                source_path=str(data["source_path"]),
                target_path=str(data["target_path"]),
                access=MountAccess(str(data["access"])),
            )
        except (KeyError, ValueError) as exc:
            msg = f"Invalid serialized mount specification: {exc}"
            raise MountConfigurationError(msg) from exc


@dataclass(frozen=True, slots=True)
class SSHFSConfig:
    """Non-secret SSHFS connection configuration for a mount provider.

    Attributes:
        source_host: The SSH host that the destination connects to for the mount sources.
        port: The SSH port of `source_host`.
        identity_file: The absolute path, on the destination, of the private key. If `None`, ssh on
            the destination selects the key.
        known_hosts_file: The absolute path, on the destination, of the only known-hosts file to
            read. If `None`, ssh on the destination reads its configured files.
        options: The SSHFS options, each a `name` or `name=value`. The provider rejects an option it
            doesn't support when it mounts.
    """

    _OPTION_PATTERN: ClassVar[re.Pattern[str]] = re.compile(
        r"[A-Za-z][A-Za-z0-9_.-]*(?:=[A-Za-z0-9_./:@+-]+)?"
    )
    # Each of these characters could add another option or value. FUSE splits an `-o` value
    # on commas and uses backslash as the escape. SSH splits a config value on whitespace and
    # quotes, and before OpenSSH 8.7 also on `=`.
    _UNSAFE_PATH_PATTERN: ClassVar[re.Pattern[str]] = re.compile(r"[,=\\\"'\s\x00-\x1f\x7f-\x9f]")

    source_host: str
    port: int = 22
    identity_file: str | None = None
    known_hosts_file: str | None = None
    options: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Validate the SSH endpoint, credential paths, and structured SSHFS options.

        Raises:
            MountConfigurationError: If any field is invalid.
        """
        if isinstance(self.options, str):
            msg = "options must be a tuple of SSHFS option values"
            raise MountConfigurationError(msg)
        object.__setattr__(self, "options", tuple(self.options))
        try:
            validate_host(self.source_host)
        except ValueError as exc:
            msg = f"source_host is not a usable SSH host: {exc}"
            raise MountConfigurationError(msg) from exc
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)  # pyright: ignore[reportUnnecessaryIsInstance]
            or not 1 <= self.port <= 65535
        ):
            msg = f"port must be between 1 and 65535: {self.port!r}"
            raise MountConfigurationError(msg)
        for name, value in (
            ("identity_file", self.identity_file),
            ("known_hosts_file", self.known_hosts_file),
        ):
            if value is None:
                continue
            if not _is_absolute(value):
                msg = f"{name} must be an absolute POSIX path: {value!r}"
                raise MountConfigurationError(msg)
            if self._UNSAFE_PATH_PATTERN.search(value):
                msg = (
                    f"{name} must not contain commas, equals signs, backslashes, quotes, "
                    f"whitespace, or control characters: {value!r}"
                )
                raise MountConfigurationError(msg)
        for option in self.options:
            is_string = isinstance(option, str)  # pyright: ignore[reportUnnecessaryIsInstance]
            if not is_string or not self._OPTION_PATTERN.fullmatch(option):
                msg = f"option must be a single name or name=value value: {option!r}"
                raise MountConfigurationError(msg)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible non-secret SSHFS configuration.

        Returns:
            The SSHFS configuration; it holds no secrets, only file locations.
        """
        return {
            "source_host": self.source_host,
            "port": self.port,
            "identity_file": self.identity_file,
            "known_hosts_file": self.known_hosts_file,
            "options": list(self.options),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "SSHFSConfig":
        """Restore SSHFS configuration from its serialized representation.

        Args:
            data: The serialized SSHFS configuration.

        Returns:
            The restored SSHFS configuration.

        Raises:
            MountConfigurationError: If a field is missing or invalid.
        """
        fields = ("source_host", "port", "identity_file", "known_hosts_file", "options")
        require_fields(data, fields, "SSHFSConfig", MountConfigurationError)
        source_host = data["source_host"]
        port = data["port"]
        identity_file = data["identity_file"]
        known_hosts_file = data["known_hosts_file"]
        options = data["options"]

        if not isinstance(source_host, str):
            msg = "source_host must be a string"
            raise MountConfigurationError(msg)
        if isinstance(port, bool) or not isinstance(port, int):
            msg = "port must be an integer"
            raise MountConfigurationError(msg)
        if identity_file is not None and not isinstance(identity_file, str):
            msg = "identity_file must be a string or null"
            raise MountConfigurationError(msg)
        if known_hosts_file is not None and not isinstance(known_hosts_file, str):
            msg = "known_hosts_file must be a string or null"
            raise MountConfigurationError(msg)
        if not isinstance(options, list) or not all(
            isinstance(option, str) for option in cast("list[object]", options)
        ):
            msg = "options must be a list of strings"
            raise MountConfigurationError(msg)

        return cls(
            source_host=source_host,
            port=port,
            identity_file=identity_file,
            known_hosts_file=known_hosts_file,
            options=tuple(cast("list[str]", options)),
        )


@dataclass(frozen=True, slots=True)
class ResolvedMount:
    """A public mount specification resolved to a destination-host resource.

    Attributes:
        spec: The public mount declaration.
        host_path: The path where the mount is made on the destination host.
        provider_type: The provider that makes the mount.
        state: The ownership state of the mount.
        directory_created: `True` if Diavlos created the directory at `host_path`; `False`
            otherwise.
        tag: The source name of the mount in the destination's mount table. It lets a later process
            tell this mount from another one at the same path. Each mount attempt uses a new tag,
            except that the only attempt at a mount staged at a point named by its tag keeps that
            tag.
    """

    TAG_PATTERN: ClassVar[re.Pattern[str]] = re.compile(r"diavlos-[0-9a-f]{32}")

    # Defined ahead of the fields so `tag` can name it as its default factory.
    @staticmethod
    def new_tag() -> str:
        """Return a random tag matching `TAG_PATTERN`, for a mount about to be made.

        Returns:
            The tag.
        """
        return f"diavlos-{secrets.token_hex(16)}"

    spec: MountSpec
    host_path: str
    provider_type: str = "sshfs"
    state: ResourceState = ResourceState.PLANNED
    directory_created: bool = False
    tag: str = field(default_factory=new_tag)

    def __post_init__(self) -> None:
        """Validate resolved resource metadata and normalize the lifecycle state.

        Raises:
            MountConfigurationError: If the host path, provider type, or tag is invalid.
            ValueError: If `state` isn't a `ResourceState` value.
        """
        if not PurePosixPath(self.host_path).is_absolute():
            msg = f"host_path must be an absolute POSIX path: {self.host_path!r}"
            raise MountConfigurationError(msg)
        if not self.provider_type.strip():
            msg = "provider_type must be non-empty"
            raise MountConfigurationError(msg)
        if (
            not isinstance(self.tag, str)  # pyright: ignore[reportUnnecessaryIsInstance]
            or not self.TAG_PATTERN.fullmatch(self.tag)
        ):
            msg = f"tag must be 'diavlos-' and 32 lowercase hex digits: {self.tag!r}"
            raise MountConfigurationError(msg)
        object.__setattr__(self, "state", ResourceState(self.state))

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible resolved mount representation.

        Returns:
            The resolved mount, including its host path and ownership state.
        """
        return {
            "spec": self.spec.to_dict(),
            "host_path": self.host_path,
            "provider_type": self.provider_type,
            "state": self.state.value,
            "directory_created": self.directory_created,
            "tag": self.tag,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "ResolvedMount":
        """Restore a resolved mount from its serialized representation.

        Args:
            data: The serialized resolved mount.

        Returns:
            The restored resolved mount.

        Raises:
            MountConfigurationError: If a field is missing or invalid.
        """
        fields = ("spec", "host_path", "provider_type", "state", "directory_created", "tag")
        require_fields(data, fields, "resolved mount", MountConfigurationError)
        spec_data = data["spec"]
        host_path = data["host_path"]
        provider_type = data["provider_type"]
        state = data["state"]
        directory_created = data["directory_created"]
        tag = data["tag"]

        if not isinstance(spec_data, Mapping):
            msg = "spec must be a serialized mount specification"
            raise MountConfigurationError(msg)
        if not isinstance(host_path, str):
            msg = "host_path must be a string"
            raise MountConfigurationError(msg)
        if not isinstance(provider_type, str):
            msg = "provider_type must be a string"
            raise MountConfigurationError(msg)
        if not isinstance(state, str):
            msg = "state must be a string"
            raise MountConfigurationError(msg)
        if not isinstance(directory_created, bool):
            msg = "directory_created must be a boolean"
            raise MountConfigurationError(msg)
        if not isinstance(tag, str):
            msg = "tag must be a string"
            raise MountConfigurationError(msg)

        try:
            resource_state = ResourceState(state)
        except ValueError as exc:
            msg = f"state must be a valid resource state: {state!r}"
            raise MountConfigurationError(msg) from exc

        return cls(
            spec=MountSpec.from_dict(cast("Mapping[str, object]", spec_data)),
            host_path=host_path,
            provider_type=provider_type,
            state=resource_state,
            directory_created=directory_created,
            tag=tag,
        )
