# SPDX-License-Identifier: Apache-2.0
"""Fixtures that several modules of session tests share."""

from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def shared_kernel(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Have the mocked Docker daemon run containers on the kernel of its host."""
    answer = AsyncMock(return_value=False)
    monkeypatch.setattr("diavlos.runtime.docker.runs_in_virtual_machine", answer)
    monkeypatch.setattr("diavlos.runtime.docker_network.runs_in_virtual_machine", answer)
    return answer
