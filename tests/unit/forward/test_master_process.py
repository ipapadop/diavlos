# SPDX-License-Identifier: Apache-2.0
"""Tests for ending an SSH master whose control socket is gone, on real processes."""

import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Callable, Generator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from diavlos import ForwardSpec, ResolvedForward
from diavlos.exceptions import ForwardCleanupError, ForwardSetupError, TransportError
from diavlos.forward import ForwardManager, master_process
from diavlos.forward.master_process import end_masters
from diavlos.registry.resources import ResourceState
from diavlos.transport.ssh_transport import control_directory_name
from tests.unit.forward.fakes import MasterRunner, tmux_registry

Spawn = Callable[..., subprocess.Popen[str]]


@pytest.fixture
def spawn() -> Generator[Spawn]:
    """Start processes that sleep, with the arguments of an SSH master or of another program."""
    children: list[subprocess.Popen[str]] = []

    def start(*arguments: str, setup: str = "pass") -> subprocess.Popen[str]:
        code = f"import signal, time; {setup}; print('up', flush=True); time.sleep(60)"
        child = subprocess.Popen(
            [sys.executable, "-c", code, *arguments], stdout=subprocess.PIPE, text=True
        )
        children.append(child)
        assert child.stdout is not None
        child.stdout.readline()
        return child

    yield start
    for child in children:
        child.kill()
        child.communicate()


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """A control path that Diavlos would record, with nothing there."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    return str(tmp_path / control_directory_name() / "fwd-h-9001")


async def test_ends_only_the_master(spawn: Spawn, path: str) -> None:
    master = spawn("-M", "-S", path, "-f", "-N", "--", "host")
    other = spawn("-M", "-S", f"{path}1", "-f", "-N", "--", "host")

    assert await end_masters(path)

    assert master.wait(timeout=5) == -signal.SIGTERM
    assert other.poll() is None
    assert not await end_masters(path)


async def test_kills_a_stubborn_master(
    spawn: Spawn, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(master_process, "EXIT_SECONDS", 0.1)
    master = spawn("-M", "-S", path, setup="signal.signal(signal.SIGTERM, signal.SIG_IGN)")

    assert await end_masters(path)

    assert master.wait(timeout=5) == -signal.SIGKILL


@pytest.mark.parametrize(
    ("cmdline", "matches"),
    [
        (b"ssh\0-M\0-S\0/c/fwd\0-f\0", True),
        # OpenSSH can give a master in the background this title.
        (b"ssh: /c/fwd [mux]\0\0\0", True),
        (b"ssh-9: /c/fwd [mux]\0", True),
        (b"ssh: /c/fwd2 [mux]\0", False),
        (b"ssh\0-F\0/dev/null\0-S\0/c/fwd\0-O\0check\0", False),
        (b"sh\0-c\0ssh -M -S /c/fwd\0", False),
        (b"", False),
    ],
)
def test_recognizes_a_master(cmdline: bytes, *, matches: bool) -> None:
    assert master_process.is_master(cmdline, "/c/fwd") is matches


async def test_unknown_without_proc(
    path: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """Without `/proc`, a master that still runs can't be told from one that is gone."""
    monkeypatch.setattr(master_process, "PROC", tmp_path / "none")

    assert not await end_masters(path)

    assert [record.levelname for record in caplog.records] == ["WARNING"]


def _owned_manager(path: str, runner: MasterRunner) -> ForwardManager:
    """A manager of one recorded forward with this control path."""
    registry = tmux_registry()
    forward = ResolvedForward(ForwardSpec(remote_port=80), 9001, path, ResourceState.OWNED)
    registry.update_session_data("h", {"forwards": [forward.to_dict()]})
    return ForwardManager("user@host", registry, "h", runner)


@pytest.mark.parametrize("operation", ["release_all", "remove", "reconcile"])
async def test_socket_that_vanished(spawn: Spawn, path: str, operation: str) -> None:
    """A tunnel must not stay open, unrecorded, because its control socket was cleaned up."""
    runner = MasterRunner()
    manager = _owned_manager(path, runner)
    master = spawn("-M", "-S", path)

    await getattr(manager, operation)(*([9001] if operation == "remove" else []))

    assert master.wait(timeout=5) == -signal.SIGTERM
    assert len(runner.matching(" -M ")) == (operation == "reconcile")


async def test_restored_in_the_current_directory(
    spawn: Spawn, path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A logout removes the whole directory of the socket, where ssh could bind no new one."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "new"))
    manager = _owned_manager(path, MasterRunner())
    master = spawn("-M", "-S", path)

    [restored] = await manager.reconcile()

    assert master.wait(timeout=5) == -signal.SIGTERM
    directory = tmp_path / "new" / control_directory_name()
    assert restored.control_path == str(directory / "fwd-h-9001")
    assert directory.is_dir()
    assert manager.items == [restored]


async def test_tunnel_is_kept_without_a_directory(
    spawn: Spawn, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tunnel that can't be started again must not be ended."""
    monkeypatch.setattr("diavlos.forward.tunnel.control_directory", lambda: None)
    manager = _owned_manager(path, MasterRunner())
    master = spawn("-M", "-S", path)

    with pytest.raises(ForwardSetupError, match="Could not restore"):
        await manager.reconcile()

    assert master.poll() is None
    assert [forward.control_path for forward in manager.items] == [path]


async def test_master_that_stays_is_recorded(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    stays = AsyncMock(side_effect=TransportError("still runs"))
    monkeypatch.setattr("diavlos.forward.tunnel.end_masters", stays)
    manager = _owned_manager(path, MasterRunner())

    with pytest.raises(ForwardCleanupError):
        await manager.release_all()

    assert [forward.state for forward in manager.items] == [ResourceState.OWNED]


async def test_recognizes_the_master_it_starts(path: str) -> None:
    runner = MasterRunner()
    await _owned_manager(path, runner).reconcile()

    [command] = runner.matching(" -M ")
    assert master_process.is_master(b"\0".join(map(os.fsencode, shlex.split(command))), path)
