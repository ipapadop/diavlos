# SPDX-License-Identifier: Apache-2.0
"""Tests for provider-independent mount configuration models."""

from pathlib import Path
from typing import Any

import pytest

from diavlos.exceptions import MountConfigurationError
from diavlos.mount import MountAccess, MountHealth, MountSpec, ResolvedMount, SSHFSConfig
from diavlos.registry.resources import ResourceState

TAG = "diavlos-0123456789abcdef0123456789abcdef"


def test_mount_spec_defaults_to_read_only() -> None:
    """Catch a mount specification that defaults to writable access."""
    spec = MountSpec("/source", "/target")

    assert spec.access is MountAccess.READ_ONLY
    assert MountSpec.from_dict(spec.to_dict()) == spec


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("relative", "/target"),
        ("/source", "relative"),
        ("//source", "/target"),
        ("/source", "//target"),
        (Path("/source"), "/target"),
        ("/source", Path("/target")),
        (None, "/target"),
    ],
)
def test_mount_spec_rejects_bad_paths(source: Any, target: Any) -> None:
    """Catch source or target paths that cannot be mounted or recorded safely."""
    with pytest.raises(MountConfigurationError):
        MountSpec(source, target)


def test_spec_serializes_access() -> None:
    """Catch registry data that persists an enum object instead of its API value."""
    spec = MountSpec("/source", "/target", MountAccess.READ_WRITE)

    assert spec.to_dict() == {
        "source_path": "/source",
        "target_path": "/target",
        "access": "rw",
    }


def test_config_omits_secrets() -> None:
    """Catch registry serialization that persists SSH credential material."""
    config = SSHFSConfig(
        source_host="alice@caller.example",
        port=2222,
        identity_file="/keys/caller",
        known_hosts_file="/keys/known_hosts",
        options=("reconnect", "ServerAliveInterval=15"),
    )

    assert SSHFSConfig.from_dict(config.to_dict()) == config
    assert "private_key" not in config.to_dict()
    assert config.to_dict()["options"] == ["reconnect", "ServerAliveInterval=15"]


@pytest.mark.parametrize(
    "source_host", ["-caller", "-alice@caller", "", "a b", "caller/x", "caller\x1b"]
)
def test_config_rejects_bad_hosts(source_host: str) -> None:
    """Catch host values that SSH could interpret as command-line options."""
    with pytest.raises(MountConfigurationError):
        SSHFSConfig(source_host)


@pytest.mark.parametrize("port", [0, 65536, 22.5, True])
def test_config_rejects_bad_ports(port: int) -> None:
    """Catch non-integer or out-of-range ports that cannot identify an SSH endpoint."""
    with pytest.raises(MountConfigurationError):
        SSHFSConfig("alice@caller", port=port)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("identity_file", "keys/id"),
        ("known_hosts_file", "keys/known_hosts"),
        ("identity_file", Path("/keys/id")),
    ],
)
def test_config_rejects_relative_paths(field: str, value: str) -> None:
    """Catch credential paths resolved against an unpredictable working directory."""
    with pytest.raises(MountConfigurationError):
        SSHFSConfig("alice@caller", **{field: value})


@pytest.mark.parametrize("field", ["identity_file", "known_hosts_file"])
@pytest.mark.parametrize(
    "value",
    [
        "/dev/null,ProxyCommand=touch /tmp/pwned",
        "/keys/id\\,reconnect",
        "/keys/known_hosts=/attacker/known_hosts",
        "/keys/known_hosts /attacker/known_hosts",
        '/keys/"id"',
        "/keys/id\x00",
    ],
)
def test_config_rejects_splitting_paths(field: str, value: str) -> None:
    """Catch a credential path that FUSE or SSH would split into further options."""
    with pytest.raises(MountConfigurationError):
        SSHFSConfig("alice@caller", **{field: value})
    with pytest.raises(MountConfigurationError):
        SSHFSConfig.from_dict({**SSHFSConfig("alice@caller").to_dict(), field: value})


@pytest.mark.parametrize("value", ["/keys/id_ed25519", "/home/a.b/.ssh/id-rsa@host+1", "/k/%d"])
def test_config_accepts_ordinary_paths(value: str) -> None:
    """Catch path validation that rejects an ordinary single-token credential path."""
    config = SSHFSConfig("alice@caller", identity_file=value, known_hosts_file=value)

    assert SSHFSConfig.from_dict(config.to_dict()) == config


@pytest.mark.parametrize(
    "option",
    ["", " ServerAliveInterval=15", "Server AliveInterval=15", "=15", "9p=200"],
)
def test_config_rejects_option_names(option: str) -> None:
    """Catch options with ambiguous, empty, or unsafe SSHFS names."""
    with pytest.raises(MountConfigurationError):
        SSHFSConfig("alice@caller", options=(option,))


@pytest.mark.parametrize(
    "option", ["reconnect=", "reconnect=yes please", "reconnect=yes,no", "opt=$(id)"]
)
def test_config_rejects_option_values(option: str) -> None:
    """Catch an option value that can alter the intended SSHFS command."""
    with pytest.raises(MountConfigurationError):
        SSHFSConfig("alice@caller", options=(option,))


def test_config_options_are_immutable() -> None:
    """Catch mutable options that gain unvalidated entries after construction."""
    options = ["reconnect"]
    config = SSHFSConfig("alice@caller", options=options)

    options.append("opt=$(id)")

    assert config.options == ("reconnect",)


@pytest.mark.parametrize(
    "data",
    [
        {"source_host": 42},
        {"source_host": "alice@caller", "port": True},
        {"source_host": "alice@caller", "port": 22.0},
        {"source_host": "alice@caller", "identity_file": 42},
        {"source_host": "alice@caller", "known_hosts_file": 42},
        {"source_host": "alice@caller", "options": "reconnect"},
        {"source_host": "alice@caller", "options": [True]},
        {"source_host": "alice@caller", "options": ["reconnect", 42]},
    ],
)
def test_config_rejects_malformed(data: dict[str, object]) -> None:
    """Catch registry values that are coerced into a different SSHFS configuration."""
    with pytest.raises(MountConfigurationError):
        SSHFSConfig.from_dict(SSHFSConfig("alice@caller").to_dict() | data)


def test_resolved_serialization() -> None:
    """Catch persisted mounts that lose their destination or lifecycle state."""
    mount = ResolvedMount(
        MountSpec("/source", "/target"),
        "/diavlos/handle-1/0",
        provider_type="sshfs",
        state=ResourceState.OWNED,
        directory_created=True,
        tag=TAG,
    )

    assert mount.to_dict() == {
        "spec": {
            "source_path": "/source",
            "target_path": "/target",
            "access": "ro",
        },
        "host_path": "/diavlos/handle-1/0",
        "provider_type": "sshfs",
        "state": "owned",
        "directory_created": True,
        "tag": TAG,
    }
    assert ResolvedMount.from_dict(mount.to_dict()) == mount


@pytest.mark.parametrize(
    "tag",
    [
        "",
        "diavlos-",
        "diavlos-" + "0" * 31,
        "diavlos-" + "0" * 33,
        "diavlos-" + "A" * 32,
        "user@host:/source",
        f"{TAG} ",
        f"{TAG}\nother",
        17,
        True,
    ],
)
def test_a_malformed_tag_is_rejected_on_load(tag: object) -> None:
    data = ResolvedMount(MountSpec("/source", "/target"), "/target").to_dict()
    data["tag"] = tag

    with pytest.raises(MountConfigurationError, match="tag"):
        ResolvedMount.from_dict(data)


@pytest.mark.parametrize("host_path", ["relative", ""])
def test_resolved_rejects_relative_path(host_path: str) -> None:
    """Catch destination-host mount paths that cannot be addressed safely."""
    with pytest.raises(MountConfigurationError):
        ResolvedMount(MountSpec("/source", "/target"), host_path)


def test_resolved_rejects_non_boolean() -> None:
    """Catch registry ownership metadata that treats a string as a created directory."""
    data = ResolvedMount(MountSpec("/source", "/target"), "/target").to_dict()
    data["directory_created"] = "false"

    with pytest.raises(MountConfigurationError):
        ResolvedMount.from_dict(data)


def test_enum_values() -> None:
    """Catch incompatible serialized lifecycle or health values."""
    assert [member.value for member in MountAccess] == ["ro", "rw"]
    assert [member.value for member in ResourceState] == [
        "planned",
        "acquiring",
        "restoring",
        "owned",
        "released",
    ]
    assert [member.value for member in MountHealth] == ["healthy", "absent", "stale", "foreign"]


def test_public_exports() -> None:
    """Catch public mount models that cannot be imported from Diavlos's API."""
    import diavlos

    assert diavlos.MountSpec is MountSpec
    assert diavlos.SSHFSConfig is SSHFSConfig
    assert diavlos.MountAccess is MountAccess
    assert diavlos.ResolvedMount is ResolvedMount


def test_internal_types_are_not_exported() -> None:
    """Catch mount types only the package itself uses leaking into the public API."""
    import diavlos

    assert "MountHealth" not in diavlos.__all__


@pytest.mark.parametrize(
    ("value", "field"),
    [
        (value, field)
        for value in (
            SSHFSConfig("alice@caller"),
            ResolvedMount(MountSpec("/source", "/target"), "/target"),
        )
        for field in value.to_dict()
    ],
)
def test_record_requires_each_field(value: SSHFSConfig | ResolvedMount, field: str) -> None:
    """A default for a missing state would make a release leave the mount behind."""
    data = value.to_dict()
    del data[field]

    with pytest.raises(MountConfigurationError, match=f"is missing {field}"):
        type(value).from_dict(data)


def test_a_new_mount_has_a_tag_of_its_own() -> None:
    first = ResolvedMount(MountSpec("/source", "/target"), "/target")
    second = ResolvedMount(MountSpec("/source", "/target"), "/target")

    assert ResolvedMount.TAG_PATTERN.fullmatch(first.tag)
    assert first.tag != second.tag


@pytest.mark.parametrize("state", ["planned", "acquiring", "restoring", "owned", "released"])
def test_resolved_requires_tag(state: str) -> None:
    """Without a tag, release could not tell this mount from another at the path."""
    data = ResolvedMount(MountSpec("/source", "/target"), "/target").to_dict()

    with pytest.raises(MountConfigurationError, match="tag must be a string"):
        ResolvedMount.from_dict(data | {"state": state, "tag": None})
