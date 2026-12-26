# SPDX-License-Identifier: Apache-2.0
import contextlib
import json
import shlex
import uuid
from pathlib import Path

import pytest

from diavlos.diavlos import Diavlos
from diavlos.exceptions import TransportError
from diavlos.registry import SessionRegistry
from diavlos.session import SessionFactory, TmuxSession
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport

from . import support

pytestmark = [pytest.mark.integration, pytest.mark.local, pytest.mark.tmux]


async def test_diavlos_rebuild_sync_and_terminate(
    request: pytest.FixtureRequest,
    local_tmux_transport: LocalTransport,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    token = uuid.uuid4().hex
    workspace = tmp_path / f"workspace-{token}"
    workspace.mkdir()
    session_name = f"diavlos-{token}"
    diavlos = Diavlos(local_tmux_transport, SessionFactory(), isolated_registry)
    baseline_registry_ids = set(isolated_registry.list_sessions())

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await local_tmux_transport.run(f"tmux kill-session -t {shlex.quote(session_name)}")
        with contextlib.suppress(Exception):
            new_handle_ids = set(isolated_registry.list_sessions()) - baseline_registry_ids
            for handle_id in new_handle_ids:
                isolated_registry.delete_session(handle_id)

    support.add_finalizer(request, cleanup)
    created = await diavlos.create_session(
        SessionType.TMUX,
        session_name=session_name,
        workspace=str(workspace),
    )
    assert isinstance(created, TmuxSession)
    assert diavlos.list_sessions() == [created.handle_id]
    assert await local_tmux_transport.run(f"tmux has-session -t {shlex.quote(session_name)}") == ""

    persisted = json.loads(json.dumps(isolated_registry.data))
    assert persisted["sessions"][created.handle_id]["type"] == SessionType.TMUX.value
    assert persisted["sessions"][created.handle_id]["data"]["session_name"] == session_name

    second_registry = SessionRegistry(persisted)
    rebuilt = await Diavlos(
        local_tmux_transport,
        SessionFactory(),
        second_registry,
    ).get_session(created.handle_id)
    assert isinstance(rebuilt, TmuxSession)

    source = tmp_path / f"source-{token}.txt"
    remote = workspace / f"remote-{token}.txt"
    pulled = tmp_path / f"pulled-{token}.txt"
    source.write_text(token)
    await rebuilt.sync_local_to_remote(str(source), str(remote))
    await rebuilt.sync_remote_to_local(str(remote), str(pulled))
    assert pulled.read_text() == token

    await rebuilt.terminate()
    assert second_registry.list_sessions() == []
    with pytest.raises(TransportError):
        await local_tmux_transport.run(f"tmux has-session -t {shlex.quote(session_name)}")
