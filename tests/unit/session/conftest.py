# SPDX-License-Identifier: Apache-2.0
"""Fixtures that several modules of session tests share."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from diavlos.transport import Transport
from tests.unit.fakes import registry_mock


@pytest.fixture
def mock_registry() -> MagicMock:
    """Provide a mock SessionRegistry."""
    return registry_mock()


@pytest.fixture
def mock_transport() -> MagicMock:
    """Provide a mock Transport."""
    return MagicMock(spec=Transport)


@pytest.fixture
def shared_kernel(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Have the mocked Docker daemon run containers on the kernel of its host."""
    answer = AsyncMock(return_value=False)
    monkeypatch.setattr("diavlos.runtime.docker.runs_in_virtual_machine", answer)
    monkeypatch.setattr("diavlos.runtime.docker_network.runs_in_virtual_machine", answer)
    return answer
