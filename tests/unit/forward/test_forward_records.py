# SPDX-License-Identifier: Apache-2.0
"""Tests for forward collection decoding without tunnel operations."""

import pytest

from diavlos.exceptions import ForwardConfigurationError
from diavlos.forward.records import parse_forwards


@pytest.mark.parametrize("raw", [None, []])
def test_parse_empty(raw: object) -> None:
    assert parse_forwards(raw) == []


def test_parse_keeps_tunnel_target() -> None:
    record = {
        "spec": {"session_port": 80, "caller_port": 8080, "target_host": "127.0.0.1"},
        "caller_port": 8080,
        "control_path": "/run/forward",
        "state": "owned",
        "connect_host": "172.18.0.2",
        "connect_port": 80,
    }

    forwards = parse_forwards([record])

    assert len(forwards) == 1
    assert forwards[0].to_dict() == record


@pytest.mark.parametrize(
    "raw", [{}, "forwards", False, 0, [None], [False], [[]], [{}], ["forward"]]
)
def test_parse_rejects_malformed(raw: object) -> None:
    with pytest.raises(ForwardConfigurationError):
        parse_forwards(raw)
