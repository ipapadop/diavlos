# SPDX-License-Identifier: Apache-2.0
import os
from collections.abc import Generator
from pathlib import Path

import pytest

from diavlos import session_root
from diavlos.forward import tunnel
from diavlos.transport.ssh_transport import control_directory_name


@pytest.fixture(autouse=True)
def recorded_control_directories(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accept the directories under `/run` that tests record for tunnels, and check all others.

    Only root could make them.
    """
    recorded = {Path("/run"), Path("/run") / control_directory_name()}
    for name in ("is_private", "make_private"):
        check = getattr(tunnel, name)
        monkeypatch.setattr(tunnel, name, lambda path, check=check: path in recorded or check(path))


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
    monkeypatch.setattr(session_root, "SESSION_ROOT_PARENT", str(tmp_path))
    return tmp_path / session_root.SESSION_ROOT_PREFIX
