# SPDX-License-Identifier: Apache-2.0
"""Tests for the typed port-forward models."""

import pytest

from diavlos import ForwardSpec, ResolvedForward
from diavlos.exceptions import ForwardConfigurationError
from diavlos.registry.resources import ResourceState


def test_spec_defaults() -> None:
    spec = ForwardSpec(remote_port=8000)

    assert spec.local_port is None
    assert spec.target_host == "127.0.0.1"


@pytest.mark.parametrize("port", [0, -1, 65536, True, "8000"])
def test_spec_rejects_bad_remote_port(port: object) -> None:
    with pytest.raises(ForwardConfigurationError, match="remote_port must be"):
        ForwardSpec(remote_port=port)  # type: ignore[arg-type]


def test_spec_rejects_an_unusable_local_port() -> None:
    with pytest.raises(ForwardConfigurationError, match="local_port must be"):
        ForwardSpec(remote_port=80, local_port=0)


@pytest.mark.parametrize("host", ["", "-oProxyCommand=x", "two words"])
def test_spec_rejects_option_like_address(host: str) -> None:
    """Spec rejects an address that could be read as an option."""
    with pytest.raises(ForwardConfigurationError, match="target_host must be"):
        ForwardSpec(remote_port=80, target_host=host)


def test_spec_round_trip() -> None:
    spec = ForwardSpec(remote_port=8000, local_port=9000, target_host="10.0.0.2")

    assert ForwardSpec.from_dict(spec.to_dict()) == spec


def test_spec_from_minimal_record() -> None:
    assert ForwardSpec.from_dict({"remote_port": 80}) == ForwardSpec(remote_port=80)


def test_spec_requires_remote_port() -> None:
    with pytest.raises(ForwardConfigurationError, match="missing its remote port"):
        ForwardSpec.from_dict({"local_port": 80})


def test_control_socket_owns_tunnel() -> None:
    spec = ForwardSpec(remote_port=80)

    assert ResolvedForward(spec, 8080, "/run/fwd").tunnelled is True
    assert ResolvedForward(spec, 8080).tunnelled is False


def test_resolved_round_trip() -> None:
    """Resolved forward round trips through its serialized form."""
    forward = ResolvedForward(ForwardSpec(remote_port=80), 8080, "/run/fwd", ResourceState.OWNED)

    assert ResolvedForward.from_dict(forward.to_dict()) == forward


def test_default_connect_target() -> None:
    """A forward connects to its spec unless told otherwise."""
    spec = ForwardSpec(remote_port=80, target_host="10.0.0.2")

    assert ResolvedForward(spec, 8080).target == ("10.0.0.2", 80)
    assert ResolvedForward(spec, 8080, connect_host="127.0.0.1", connect_port=8080).target == (
        "127.0.0.1",
        8080,
    )


def test_connect_target_round_trip() -> None:
    """A connect target round trips through its serialized form."""
    forward = ResolvedForward(
        ForwardSpec(remote_port=80), 8080, "/run/fwd", connect_host="172.17.0.2", connect_port=80
    )

    assert ResolvedForward.from_dict(forward.to_dict()) == forward


@pytest.mark.parametrize("host", ["", "-oProxyCommand=x", "a b"])
def test_resolved_rejects_bad_host(host: str) -> None:
    with pytest.raises(ForwardConfigurationError, match="connect_host must be"):
        ResolvedForward(ForwardSpec(remote_port=80), 8080, connect_host=host)


def test_resolved_rejects_unknown_state() -> None:
    record = ResolvedForward(ForwardSpec(remote_port=80), 8080).to_dict()
    record["state"] = "elsewhere"

    with pytest.raises(ForwardConfigurationError, match="valid resource state"):
        ResolvedForward.from_dict(record)


def test_resolved_requires_spec() -> None:
    """Resolved forward rejects a record without a specification."""
    with pytest.raises(ForwardConfigurationError, match="missing its specification"):
        ResolvedForward.from_dict({"local_port": 8080})
