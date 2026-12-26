# SPDX-License-Identifier: MIT
import pytest

from diavlos.transport import LocalTransport

pytestmark = [pytest.mark.integration, pytest.mark.local]


async def test_local_transport_probe(local_transport: LocalTransport) -> None:
    assert await local_transport.run("printf capability") == "capability"
