# SPDX-License-Identifier: MIT
"""Tests for forward collection decoding without tunnel operations."""

import pytest

from diavlos.exceptions import ForwardConfigurationError
from diavlos.forward.records import parse_forwards


@pytest.mark.parametrize("raw", [None, []])
def test_parse_forwards_accepts_an_empty_collection(raw: object) -> None:
    assert parse_forwards(raw) == []


def test_parse_forwards_preserves_recorded_tunnel_target() -> None:
    record = {
        "spec": {"remote_port": 80, "local_port": 8080, "target_host": "127.0.0.1"},
        "local_port": 8080,
        "control_path": "/run/forward",
        "state": "owned",
        "connect_host": "172.18.0.2",
        "connect_port": 80,
    }

    forwards = parse_forwards([record])

    assert len(forwards) == 1
    assert forwards[0].to_dict() == record


@pytest.mark.parametrize("raw", [{}, "forwards", False, 0, [None], [False], [[]], ["forward"]])
def test_parse_forwards_rejects_malformed_collections(raw: object) -> None:
    with pytest.raises(ForwardConfigurationError):
        parse_forwards(raw)


def test_parse_forwards_rejects_a_malformed_member_after_a_valid_one() -> None:
    raw = [{"spec": {"remote_port": 80}, "local_port": 8080}, {}]

    with pytest.raises(ForwardConfigurationError):
        parse_forwards(raw)
