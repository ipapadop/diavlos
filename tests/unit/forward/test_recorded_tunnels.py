# SPDX-License-Identifier: Apache-2.0
"""Tests that a recorded tunnel acts only on the control socket and address Diavlos made.

A registry record is read back from storage the caller owns, so a tampered or stale record
must not name a file to remove, another SSH master to close, or a wildcard to listen on.
"""

import os
import socket
import stat
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from diavlos import ForwardSpec, ResolvedForward
from diavlos.exceptions import (
    ForwardCleanupError,
    ForwardConfigurationError,
    ForwardSetupError,
    TransportError,
)
from diavlos.forward import (
    ForwardManager,
    ResolvedReverseForward,
    ReverseForwardManager,
    ReverseForwardSpec,
)
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.transport import LocalTransport
from tests.unit.forward.fakes import tmux_registry


class RecordingRunner(LocalTransport):
    """Local transport that records SSH commands; a master answers only when `alive`."""

    def __init__(self, *, alive: bool) -> None:
        self.commands: list[str] = []
        self.alive = alive

    async def run(self, command: Any) -> str:
        rendered = str(command)
        self.commands.append(rendered)
        if "-O check" in rendered and not self.alive:
            msg = "no master"
            raise TransportError(msg)
        if "-O forward -R" in rendered:
            return "40621\n"
        return ""


def _forward_record(control_path: str, local_port: int = 9001) -> dict[str, object]:
    return {
        "spec": {"remote_port": 80, "local_port": local_port, "target_host": "127.0.0.1"},
        "local_port": local_port,
        "control_path": control_path,
        "state": "owned",
        "connect_host": None,
        "connect_port": None,
    }


def _reverse_record(
    control_path: str, remote_host: str = "127.0.0.1", state: str = "owned"
) -> dict[str, object]:
    return {
        "spec": {"local_port": 1883, "remote_port": None, "local_host": "127.0.0.1"},
        "remote_port": 40621,
        "control_path": control_path,
        "state": state,
        "remote_host": remote_host,
    }


def _control_directory(base: Path) -> Path:
    directory = base / f"diavlos-ssh-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def _forward_manager(registry: SessionRegistry, runner: RecordingRunner) -> ForwardManager:
    return ForwardManager("user@host", registry, "h", runner)


def _reverse_manager(registry: SessionRegistry, runner: RecordingRunner) -> ReverseForwardManager:
    return ReverseForwardManager("user@host", registry, "h", runner)


async def test_victim_file_is_kept(
    tmp_path: Path,
) -> None:
    """A control path naming a victim file is refused and the file kept."""
    victim = tmp_path / "victim"
    victim.write_text("keep me")
    registry = tmux_registry()
    registry.update_session_data("h", {"forwards": [_forward_record(str(victim))]})
    runner = RecordingRunner(alive=False)

    with pytest.raises(ForwardConfigurationError, match="control_path"):
        await _forward_manager(registry, runner).release_all()

    assert victim.read_text() == "keep me"
    assert runner.commands == []


@pytest.mark.parametrize(
    "control_path",
    [
        "{home}/.ssh/cm-user@prod:22",
        "{directory}/cm-user@prod:22",
        "{directory}/fwd-other-9001",
        "{directory}/fwd-h-9002",
        "{directory}/rfwd-h-9001",
        "{directory}/../fwd-h-9001",
        "{base}/diavlos-ssh-0/fwd-h-9001",
        "diavlos-ssh-{uid}/fwd-h-9001",
    ],
)
async def test_foreign_control_path(tmp_path: Path, control_path: str) -> None:
    """A control path Diavlos did not build is refused before any SSH."""
    directory = _control_directory(tmp_path)
    forged = control_path.format(
        home=tmp_path / "home", directory=directory, base=tmp_path, uid=os.getuid()
    )
    if forged.endswith("diavlos-ssh-0/fwd-h-9001") and os.getuid() == 0:
        pytest.skip("uid 0 owns the directory this case forges")
    registry = tmux_registry()
    registry.update_session_data("h", {"forwards": [_forward_record(forged)]})
    runner = RecordingRunner(alive=True)
    manager = _forward_manager(registry, runner)

    for action in (manager.release_all, manager.reconcile, lambda: manager.remove(9001)):
        with pytest.raises(ForwardConfigurationError, match="control_path"):
            await action()

    assert runner.commands == []


async def test_foreign_reverse_control_path(tmp_path: Path) -> None:
    """A reverse control path Diavlos did not build is refused."""
    directory = _control_directory(tmp_path)
    registry = tmux_registry()
    registry.update_session_data(
        "h", {"reverse_forwards": [_reverse_record(str(directory / "fwd-h-1883"))]}
    )
    runner = RecordingRunner(alive=True)

    with pytest.raises(ForwardConfigurationError, match="control_path"):
        await _reverse_manager(registry, runner).release_all()

    assert runner.commands == []


async def test_local_session_control_path(tmp_path: Path) -> None:
    directory = _control_directory(tmp_path)
    registry = tmux_registry()
    registry.update_session_data(
        "h", {"forwards": [_forward_record(str(directory / "fwd-h-9001"))]}
    )
    runner = RecordingRunner(alive=True)

    with pytest.raises(ForwardConfigurationError, match="control_path"):
        await ForwardManager(None, registry, "h", runner).release_all()

    assert runner.commands == []


async def test_planted_file_is_refused(tmp_path: Path) -> None:
    """The name passes decoding, but a regular file is not a socket an SSH master made."""
    planted = _control_directory(tmp_path) / "fwd-h-9001"
    planted.write_text("keep me")
    registry = tmux_registry()
    registry.update_session_data("h", {"forwards": [_forward_record(str(planted))]})
    runner = RecordingRunner(alive=False)

    with pytest.raises(ForwardCleanupError):
        await _forward_manager(registry, runner).release_all()

    assert planted.read_text() == "keep me"
    assert not any(command.startswith("rm") for command in runner.commands)
    assert not any("-O exit" in command for command in runner.commands)


async def test_stale_socket_is_removed(tmp_path: Path) -> None:
    """Closing removes a stale control socket nothing answers on."""
    stale = _control_directory(tmp_path) / "fwd-h-9001"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(stale))
    registry = tmux_registry()
    registry.update_session_data("h", {"forwards": [_forward_record(str(stale))]})

    await _forward_manager(registry, RecordingRunner(alive=False)).release_all()

    assert not stale.exists()
    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "released"


async def test_missing_socket_is_accepted(tmp_path: Path) -> None:
    """Closing tolerates a control socket that is already gone."""
    gone = _control_directory(tmp_path) / "fwd-h-9001"
    registry = tmux_registry()
    registry.update_session_data("h", {"forwards": [_forward_record(str(gone))]})

    await _forward_manager(registry, RecordingRunner(alive=False)).release_all()

    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "released"


async def test_restore_makes_control_directory(tmp_path: Path) -> None:
    """A restart of the caller empties `/tmp`, and ssh can't make its socket without it."""
    directory = tmp_path / f"diavlos-ssh-{os.getuid()}"
    registry = tmux_registry()
    record = _forward_record(str(directory / "fwd-h-9001"))
    registry.update_session_data("h", {"forwards": [record]})

    await _forward_manager(registry, RecordingRunner(alive=False)).reconcile()

    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


async def test_exposed_control_directory_is_not_used(tmp_path: Path) -> None:
    """Another user can make the directory, with a socket that answers as a master."""
    directory = _control_directory(tmp_path)
    directory.chmod(0o755)
    registry = tmux_registry()
    record = _forward_record(str(directory / "fwd-h-9001"))
    registry.update_session_data("h", {"forwards": [record]})
    runner = RecordingRunner(alive=True)

    with pytest.raises(ForwardSetupError) as raised:
        await _forward_manager(registry, runner).reconcile()

    assert "not a private directory" in str(raised.value.__cause__)
    assert runner.commands == []


@pytest.mark.parametrize("mode", [0o700, 0o000])
async def test_control_directory_of_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    """The master is gone if another user could make the directory, so a release succeeds."""
    user_id = os.getuid() + 1
    directory = tmp_path / f"diavlos-ssh-{user_id}"
    directory.mkdir()
    (directory / "fwd-h-9001").write_text("keep me")
    directory.chmod(mode)
    registry = tmux_registry()
    record = _forward_record(str(directory / "fwd-h-9001"))
    registry.update_session_data("h", {"forwards": [record]})
    runner = RecordingRunner(alive=True)
    monkeypatch.setattr("os.getuid", lambda: user_id)

    await _forward_manager(registry, runner).release_all()

    directory.chmod(0o700)
    assert (directory / "fwd-h-9001").read_text() == "keep me"
    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "released"
    assert runner.commands == []


async def test_resolved_forwards_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forwards resolved by this code round trip and release."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    registry = tmux_registry()
    runner = RecordingRunner(alive=True)
    forwards = _forward_manager(registry, runner)
    reverse = _reverse_manager(registry, runner)

    await forwards.start(forwards.resolve([ForwardSpec(remote_port=80, local_port=9001)]))
    await reverse.start(reverse.resolve([ReverseForwardSpec(local_port=1883)]))

    assert [forward.state for forward in forwards.items] == [ResourceState.OWNED]
    assert [forward.state for forward in reverse.items] == [ResourceState.OWNED]
    await forwards.release_all()
    await reverse.release_all()
    assert len([command for command in runner.commands if "-O exit" in command]) == 2


async def test_other_runtime_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cron job without XDG_RUNTIME_DIR must still close a master its caller started."""
    written_under = tmp_path / "run"
    written_under.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(written_under))
    registry = tmux_registry()
    runner = RecordingRunner(alive=True)
    manager = _forward_manager(registry, runner)
    await manager.start(manager.resolve([ForwardSpec(remote_port=80, local_port=9001)]))

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "elsewhere"))
    await _forward_manager(registry, runner).release_all()

    assert any(
        f"-S {written_under}/diavlos-ssh-{os.getuid()}/fwd-h-9001 -O exit" in command
        for command in runner.commands
    )


@pytest.mark.parametrize(
    "remote_host",
    ["*", "0.0.0.0", "::", "[::]", "localhost", "224.0.0.1"],  # noqa: S104 -- refused, not bound
)
async def test_wildcard_is_not_reopened(tmp_path: Path, remote_host: str) -> None:
    """A reverse forward recorded on a wildcard is never reopened."""
    control_path = str(_control_directory(tmp_path) / "rfwd-h-1883")
    registry = tmux_registry()
    registry.update_session_data(
        "h",
        {"reverse_forwards": [_reverse_record(control_path, remote_host, state="acquiring")]},
    )
    runner = RecordingRunner(alive=False)

    with pytest.raises(ForwardConfigurationError, match="remote_host"):
        await _reverse_manager(registry, runner).reconcile()

    assert runner.commands == []


@pytest.mark.parametrize("remote_host", ["*", "0.0.0.0", "::"])  # noqa: S104 -- refused
def test_wildcard_tunnel_is_refused(remote_host: str) -> None:
    """A tunnelled reverse forward cannot be built on a wildcard."""
    with pytest.raises(ForwardConfigurationError, match="remote_host"):
        ResolvedReverseForward(
            ReverseForwardSpec(local_port=1883), 40621, "/run/rfwd-h-1883", remote_host=remote_host
        )


@pytest.mark.parametrize("remote_host", ["127.0.0.1", "::1", "172.17.0.1", "fd00::1"])
def test_recorded_addresses_load(tmp_path: Path, remote_host: str) -> None:
    """The addresses Diavlos records for a reverse forward load."""
    control_path = str(_control_directory(tmp_path) / "rfwd-h-1883")
    registry = tmux_registry()
    registry.update_session_data(
        "h", {"reverse_forwards": [_reverse_record(control_path, remote_host)]}
    )

    [forward] = _reverse_manager(registry, RecordingRunner(alive=True)).items

    assert forward.remote_host == remote_host


def test_local_keeps_caller_address() -> None:
    """A local session owns no tunnel, so its address is the caller's and is never bound."""
    spec = ReverseForwardSpec(local_port=1883, local_host="0.0.0.0")  # noqa: S104 -- never bound
    forward = ResolvedReverseForward(spec, 1883)

    assert ResolvedReverseForward.from_dict(forward.to_dict()) == forward


def test_untunnelled_forwards_still_load() -> None:
    registry = tmux_registry()
    forward = ResolvedForward(ForwardSpec(remote_port=80), 8080, "", ResourceState.OWNED)
    registry.update_session_data("h", {"forwards": [forward.to_dict()]})

    assert ForwardManager(None, registry, "h", RecordingRunner(alive=True)).items == [forward]


@pytest.mark.parametrize("runtime_dir", ["{tmp}/a/../a", "relative/run"])
async def test_control_directory_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_dir: str
) -> None:
    """The control directory is one a later process accepts."""
    (tmp_path / "a").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", None)
    monkeypatch.setenv("XDG_RUNTIME_DIR", runtime_dir.format(tmp=tmp_path))
    registry = tmux_registry()
    manager = _forward_manager(registry, RecordingRunner(alive=True))

    await manager.start(manager.resolve([ForwardSpec(remote_port=80, local_port=9001)]))

    assert [forward.state for forward in manager.items] == [ResourceState.OWNED]


async def test_unusable_gateway_is_setup_error() -> None:
    """A gateway no reverse forward can listen on is a setup error."""
    from diavlos.exceptions import ForwardSetupError
    from diavlos.runtime.docker_network import ContainerNetwork

    attrs = {"NetworkSettings": {"Networks": {"default": {"Gateway": "0.0.0.0"}}}}  # noqa: S104

    client = MagicMock()
    client.containers.get.return_value = MagicMock(attrs=attrs)

    with pytest.raises(ForwardSetupError, match="remote_host"):
        await ContainerNetwork(client, "c", "user@host", MagicMock()).gateway()
