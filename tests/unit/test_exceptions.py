# SPDX-License-Identifier: MIT
from typing import Never

import pytest

import diavlos
from diavlos.diavlos import Diavlos
from diavlos.exceptions import (
    BatchSyncError,
    DiavlosError,
    MountCleanupError,
    MountConfigurationError,
    MountRecoveryError,
    MountSetupError,
    RegistryDataError,
    SessionCleanupError,
    SessionSetupError,
    SessionStateError,
    TransportError,
)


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


def test_exception_message_preservation() -> Never:
    """Verify that exception messages are preserved."""
    msg = "test message"

    with pytest.raises(DiavlosError) as excinfo:
        raise DiavlosError(msg)
    assert str(excinfo.value) == msg

    with pytest.raises(SessionSetupError) as excinfo:
        raise SessionSetupError(msg)
    assert str(excinfo.value) == msg

    with pytest.raises(TransportError) as excinfo:
        raise TransportError(msg)
    assert str(excinfo.value) == msg


def test_public_api_exports_diavlos_names() -> None:
    assert diavlos.Diavlos is Diavlos
    assert diavlos.DiavlosError is DiavlosError


def test_session_setup_error_preserves_lifecycle_context() -> None:
    """Catch setup errors that omit a recovery handle or cleanup failure."""
    cleanup_error = SessionCleanupError("handle-1", [{"phase": "mount"}])
    error = SessionSetupError(
        "session setup failed",
        handle_id="handle-1",
        cleanup_error=cleanup_error,
    )

    assert error.handle_id == "handle-1"
    assert error.cleanup_error is cleanup_error


def test_session_cleanup_error_exposes_all_cleanup_failures() -> None:
    """Catch cleanup failures that drop the handle or individual failures."""
    failures: list[dict[str, object]] = [
        {"phase": "mount", "resource_type": "sshfs", "locator": "/target"}
    ]

    error = SessionCleanupError("handle-1", failures)

    assert error.handle_id == "handle-1"
    assert error.failures == failures


def test_mount_errors_preserve_manager_cleanup_context() -> None:
    """Mount setup and cleanup aggregates must retain every recovery detail."""
    failures: list[dict[str, object]] = [
        {
            "phase": "mount",
            "resource_type": "sshfs",
            "locator": "/target",
            "error": RuntimeError("busy"),
        }
    ]
    cleanup_error = MountCleanupError("mount cleanup failed", failures)

    setup_error = MountSetupError("mount setup failed", cleanup_error=cleanup_error)

    assert cleanup_error.failures == failures
    assert setup_error.cleanup_error is cleanup_error


def test_batch_sync_error() -> None:
    errors = [{"mapping": {"src": "a", "dest": "b"}, "error": Exception("fail")}]
    err = BatchSyncError("Batch sync failed", errors)
    assert err.errors == errors
    assert "Batch sync failed" in str(err)
