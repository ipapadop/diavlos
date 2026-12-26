# SPDX-License-Identifier: MIT
from typing import Any

import pytest

from diavlos.exceptions import MountConfigurationError, SessionSetupError
from diavlos.registry.resources import OwnedResource, ResourceState, parse_owned_resource


def test_round_trips_through_its_record() -> None:
    resource = OwnedResource("/tmp/diavlos.sock", ResourceState.OWNED)

    record = resource.to_dict("path")

    assert record == {"path": "/tmp/diavlos.sock", "state": "owned"}
    assert parse_owned_resource(record, "path", "dtach socket") == resource


def test_released_marks_the_state_without_losing_the_locator() -> None:
    released = OwnedResource("diavlos-1", ResourceState.ACQUIRING).released()

    assert released == OwnedResource("diavlos-1", ResourceState.RELEASED)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (ResourceState.PLANNED, False),
        (ResourceState.ACQUIRING, True),
        (ResourceState.OWNED, True),
        (ResourceState.RELEASED, False),
    ],
)
def test_needs_release_covers_only_acquired_states(state: ResourceState, expected: bool) -> None:  # noqa: FBT001
    """Cleanup must touch a resource that may exist, and only such a resource."""
    assert OwnedResource("locator", state).needs_release is expected


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ("owned", "ownership metadata"),
        ({"state": "owned"}, "locator"),
        ({"path": "", "state": "owned"}, "locator"),
        ({"path": 1, "state": "owned"}, "locator"),
        ({"path": "/tmp/s"}, "state None"),
        ({"path": "/tmp/s", "state": "half-owned"}, "state 'half-owned'"),
    ],
)
def test_rejects_malformed_records(raw: Any, match: str) -> None:
    with pytest.raises(SessionSetupError, match=match):
        parse_owned_resource(raw, "path", "dtach socket")


def test_reports_failures_as_the_callers_error_type() -> None:
    """The mount package reports its own records as configuration errors."""
    with pytest.raises(MountConfigurationError):
        parse_owned_resource(None, "path", "mount handle directory", MountConfigurationError)
