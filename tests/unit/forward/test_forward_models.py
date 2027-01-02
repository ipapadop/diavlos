# SPDX-License-Identifier: Apache-2.0
"""Tests for the typed port-forward models."""

from typing import Any

import pytest

from diavlos import ForwardSpec, ResolvedForward, ResolvedReverseForward, ReverseForwardSpec
from diavlos.exceptions import ForwardConfigurationError


def test_spec_defaults() -> None:
    spec = ForwardSpec(session_port=8000)

    assert spec.caller_port is None
    assert spec.target_host == "127.0.0.1"


@pytest.mark.parametrize("port", [0, -1, 65536, True, "8000"])
def test_spec_rejects_bad_remote_port(port: object) -> None:
    with pytest.raises(ForwardConfigurationError, match="session_port must be"):
        ForwardSpec(session_port=port)  # type: ignore[arg-type]


def test_spec_rejects_an_unusable_local_port() -> None:
    with pytest.raises(ForwardConfigurationError, match="caller_port must be"):
        ForwardSpec(session_port=80, caller_port=0)


@pytest.mark.parametrize(
    "host",
    [
        "",
        "-oProxyCommand=x",
        "two words",
        "db:5432",
        "[::1]",
        "[db]:1",
        "a/b",
        "a\x00b",
        "a\nb",
        123,
        None,
    ],
)
def test_spec_rejects_bad_address(host: Any) -> None:
    """Spec rejects what ssh would read as an option, or as more than an address."""
    with pytest.raises(ForwardConfigurationError, match="target_host must be"):
        ForwardSpec(session_port=80, target_host=host)


@pytest.mark.parametrize("host", ["db", "db.example", "10.0.0.2", "::1", "fe80::1%eth0", "a_b"])
def test_spec_accepts_address(host: str) -> None:
    assert ForwardSpec(session_port=80, target_host=host).target_host == host


def test_spec_round_trip() -> None:
    spec = ForwardSpec(session_port=8000, caller_port=9000, target_host="10.0.0.2")

    assert ForwardSpec.from_dict(spec.to_dict()) == spec


@pytest.mark.parametrize("spec", [ForwardSpec, ReverseForwardSpec])
def test_spec_ports_are_keywords(spec: Any) -> None:
    """The two specifications have their ports in opposite orders."""
    with pytest.raises(TypeError, match="positional"):
        spec(8080, 80)


@pytest.mark.parametrize(
    ("value", "field"),
    [
        (value, field)
        for value in (
            ForwardSpec(session_port=80),
            ResolvedForward(ForwardSpec(session_port=80), 8080),
            ReverseForwardSpec(caller_port=80),
            ResolvedReverseForward(ReverseForwardSpec(caller_port=80)),
        )
        for field in value.to_dict()
    ],
)
def test_record_requires_each_field(value: Any, field: str) -> None:
    """A default for a missing state would make a release leave the tunnel open."""
    data = value.to_dict()
    del data[field]

    with pytest.raises(ForwardConfigurationError, match=f"is missing {field}"):
        type(value).from_dict(data)


def test_control_socket_owns_tunnel() -> None:
    spec = ForwardSpec(session_port=80)

    assert ResolvedForward(spec, 8080, "/run/fwd").tunnelled is True
    assert ResolvedForward(spec, 8080).tunnelled is False


def test_default_connect_target() -> None:
    """A forward connects to its spec unless told otherwise."""
    spec = ForwardSpec(session_port=80, target_host="10.0.0.2")

    assert ResolvedForward(spec, 8080).target == ("10.0.0.2", 80)
    assert ResolvedForward(spec, 8080, connect_host="127.0.0.1", connect_port=8080).target == (
        "127.0.0.1",
        8080,
    )


@pytest.mark.parametrize("host", ["", "-oProxyCommand=x", "a b"])
def test_resolved_rejects_bad_host(host: str) -> None:
    with pytest.raises(ForwardConfigurationError, match="connect_host must be"):
        ResolvedForward(ForwardSpec(session_port=80), 8080, connect_host=host)


def test_resolved_rejects_unknown_state() -> None:
    record = ResolvedForward(ForwardSpec(session_port=80), 8080).to_dict()
    record["state"] = "elsewhere"

    with pytest.raises(ForwardConfigurationError, match="valid resource state"):
        ResolvedForward.from_dict(record)
