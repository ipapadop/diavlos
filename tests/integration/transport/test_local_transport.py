# SPDX-License-Identifier: MIT
from pathlib import Path

import pytest

from diavlos.exceptions import TransportError
from diavlos.transport import LocalTransport

pytestmark = [pytest.mark.integration, pytest.mark.local]


async def test_run_captures_stdout() -> None:
    assert await LocalTransport().run("printf diavlos-local") == "diavlos-local"


async def test_push_and_pull_file(local_transport: LocalTransport, tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    pushed = tmp_path / "pushed.txt"
    pulled = tmp_path / "pulled.txt"
    source.write_text("diavlos-file")

    await local_transport.push(str(source), str(pushed))
    await local_transport.pull(str(pushed), str(pulled))

    assert pulled.read_text() == "diavlos-file"


async def test_push_and_pull_directory(local_transport: LocalTransport, tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "nested.txt").write_text("diavlos-directory")
    pushed = tmp_path / "pushed"
    pulled = tmp_path / "pulled"

    await local_transport.push(str(source), str(pushed))
    await local_transport.pull(str(pushed), str(pulled))

    assert (pulled / "nested.txt").read_text() == "diavlos-directory"


async def test_failing_command_raises_transport_error(local_transport: LocalTransport) -> None:
    with pytest.raises(TransportError, match="Local command failed"):
        await local_transport.run("sh -c 'printf expected-failure >&2; exit 23'")
