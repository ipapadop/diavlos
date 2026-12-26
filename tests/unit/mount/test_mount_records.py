# SPDX-License-Identifier: MIT
"""Tests for mount collection decoding without runtime dependencies."""

import pytest

from diavlos.exceptions import MountConfigurationError
from diavlos.mount.records import parse_mounts


@pytest.mark.parametrize("raw", [None, []])
def test_parse_mounts_accepts_an_empty_collection(raw: object) -> None:
    assert parse_mounts(raw) == []


def test_parse_mounts_preserves_recorded_ownership() -> None:
    record = {
        "spec": {"source_path": "/source", "target_path": "/target", "access": "rw"},
        "host_path": "/staging/0",
        "provider_type": "sshfs",
        "state": "released",
        "directory_created": True,
        "tag": "diavlos-0123456789abcdef0123456789abcdef",
    }

    mounts = parse_mounts([record])

    assert len(mounts) == 1
    assert mounts[0].to_dict() == record


@pytest.mark.parametrize("raw", [{}, "mounts", False, 0, [None], [False], [[]], ["mount"]])
def test_parse_mounts_rejects_malformed_collections(raw: object) -> None:
    with pytest.raises(MountConfigurationError):
        parse_mounts(raw)


def test_parse_mounts_rejects_a_malformed_member_after_a_valid_one() -> None:
    raw = [
        {"spec": {"source_path": "/source", "target_path": "/target"}, "host_path": "/target"},
        {},
    ]

    with pytest.raises(MountConfigurationError):
        parse_mounts(raw)
