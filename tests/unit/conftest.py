# SPDX-License-Identifier: Apache-2.0
import os
from collections.abc import Generator
from pathlib import Path

import pytest

from diavlos import session_root


@pytest.fixture
def permissive_umask() -> Generator[None]:
    """Run a test under umask 022, under which files are world-readable by default."""
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@pytest.fixture
def local_session_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make session roots under `tmp_path`, for tests that run setup on a real shell.

    Returns:
        The prefix every session root now starts with.
    """
    prefix = tmp_path / "session-"
    monkeypatch.setattr(session_root, "SESSION_ROOT_PREFIX", str(prefix))
    return prefix
