# SPDX-License-Identifier: Apache-2.0
import copy
import pickle
from typing import Any

import pytest

import diavlos
from diavlos.diavlos import Diavlos
from diavlos.exceptions import (
    BatchSyncError,
    CleanupFailure,
    DiavlosError,
    ForwardCleanupError,
    MountCleanupError,
    MountConfigurationError,
    MountRecoveryError,
    MountSetupError,
    NoUsableToolError,
    RegistryDataError,
    SessionCleanupError,
    SessionExecutionError,
    SessionSetupError,
    SessionStateError,
    SessionTimeoutError,
    SyncFailure,
    TransportError,
)
from diavlos.manifest import SyncMapping


def test_exception_hierarchy() -> None:
    """Verify the exception hierarchy."""
    assert issubclass(DiavlosError, Exception)
    assert issubclass(SessionSetupError, DiavlosError)
    assert issubclass(TransportError, DiavlosError)
    assert issubclass(BatchSyncError, DiavlosError)
    assert issubclass(RegistryDataError, DiavlosError)
    assert issubclass(MountConfigurationError, DiavlosError)
    assert issubclass(MountSetupError, DiavlosError)
    assert issubclass(MountCleanupError, DiavlosError)
    assert issubclass(MountRecoveryError, DiavlosError)
    assert issubclass(SessionCleanupError, DiavlosError)
    assert issubclass(SessionStateError, DiavlosError)


def test_public_api_exports_diavlos_names() -> None:
    assert diavlos.Diavlos is Diavlos
    assert diavlos.DiavlosError is DiavlosError


def test_setup_error_context() -> None:
    """Catch setup errors that omit a recovery handle or cleanup failure."""
    cleanup_error = SessionCleanupError(
        "handle-1", [CleanupFailure("mount", "sshfs", "/target", OSError())]
    )
    error = SessionSetupError(
        "session setup failed",
        handle_id="handle-1",
        cleanup_error=cleanup_error,
    )

    assert error.handle_id == "handle-1"
    assert error.cleanup_error is cleanup_error


def test_mount_error_context() -> None:
    """Mount setup and cleanup aggregates must retain every recovery detail."""
    failures: list[CleanupFailure] = [
        CleanupFailure("mount", "sshfs", "/target", RuntimeError("busy"))
    ]
    cleanup_error = MountCleanupError("mount cleanup failed", failures)

    setup_error = MountSetupError("mount setup failed", cleanup_error=cleanup_error)

    assert cleanup_error.failures == failures
    assert setup_error.cleanup_error is cleanup_error


_FAILURES = [CleanupFailure("mount", "sshfs", "/target", OSError("busy"))]


@pytest.mark.parametrize(
    ("error", "fields"),
    [
        (MountCleanupError("mount failed", _FAILURES), {"failures"}),
        (ForwardCleanupError("forward failed", _FAILURES), {"failures"}),
        (SessionCleanupError("h", _FAILURES), {"handle_id", "failures"}),
        (
            SessionSetupError(
                "failed", cleanup_error=SessionCleanupError("h", _FAILURES), failed_step="mounts"
            ),
            {"handle_id", "cleanup_error", "failed_step"},
        ),
        (NoUsableToolError([("tmux", "not installed")]), {"reasons", "failed_step"}),
        (TransportError("failed", exit_code=3), {"exit_code"}),
        (SessionExecutionError("failed", exit_code=3), {"exit_code"}),
        (
            BatchSyncError("sync failed", [SyncFailure(SyncMapping("/a", "/b"), OSError("x"))]),
            {"failures"},
        ),
    ],
    ids=lambda value: type(value).__name__,
)
@pytest.mark.parametrize(
    "duplicate",
    [copy.copy, lambda error: pickle.loads(pickle.dumps(error))],
    ids=["copy", "pickle"],
)
def test_errors_can_be_copied(error: Exception, fields: set[str], duplicate: Any) -> None:
    """A process pool pickles an exception, and breaks if it can't be made again."""
    copied = duplicate(error)

    assert type(copied) is type(error)
    assert str(copied) == str(error)
    for field in fields:
        assert repr(getattr(copied, field)) == repr(getattr(error, field))


def test_timeout_error_keeps_output() -> None:
    """The output survives a pickle and a copy, and stays out of the message."""
    error = SessionTimeoutError("too slow", stdout="secret", stderr="warning")

    pickled = pickle.loads(pickle.dumps(error))
    for again in (pickled, copy.copy(error)):
        assert (str(again), again.stdout, again.stderr) == ("too slow", "secret", "warning")
    assert "secret" not in repr(error)
