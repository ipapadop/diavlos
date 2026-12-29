# SPDX-License-Identifier: Apache-2.0
"""Tests for ending an SSH master whose control socket is gone, on real processes."""

import signal
import subprocess
import sys
from collections.abc import Callable, Generator
from pathlib import Path

import pytest

from diavlos import ForwardSpec, ResolvedForward
from diavlos.exceptions import ForwardCleanupError, TransportError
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
def path(tmp_path: Path) -> str:
    """A control path that Diavlos would record, with nothing there."""
    return str(tmp_path / control_directory_name() / "fwd-h-9001")


async def test_ends_only_the_master(spawn: Spawn, path: str) -> None:
    master = spawn("-M", "-S", path, "-f", "-N", "--", "host")
    others = [
        spawn("-M", "-S", f"{path}1", "-f", "-N", "--", "host"),
        spawn("-S", path, "-O", "check", "--", "host"),
        spawn(path),
    ]

    assert await end_masters(path)

    assert master.wait(timeout=5) == -signal.SIGTERM
    assert [other.poll() for other in others] == [None, None, None]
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


@pytest.mark.parametrize("operation", ["release_all", "remove", "reconcile"])
async def test_socket_that_vanished(spawn: Spawn, path: str, operation: str) -> None:
    """A tunnel must not stay open, unrecorded, because its control socket was cleaned up."""
    registry = tmux_registry()
    forward = ResolvedForward(ForwardSpec(remote_port=80), 9001, path, ResourceState.OWNED)
    registry.update_session_data("h", {"forwards": [forward.to_dict()]})
    runner = MasterRunner()
    manager = ForwardManager("user@host", registry, "h", runner)
    master = spawn("-M", "-S", path)

    await getattr(manager, operation)(*([9001] if operation == "remove" else []))

    assert master.wait(timeout=5) == -signal.SIGTERM
    assert len(runner.matching(" -M ")) == (operation == "reconcile")


async def test_master_that_stays_is_recorded(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(_path: str) -> bool:
        msg = "still runs"
        raise TransportError(msg)

    monkeypatch.setattr("diavlos.forward.tunnel.end_masters", fail)
    registry = tmux_registry()
    forward = ResolvedForward(ForwardSpec(remote_port=80), 9001, path, ResourceState.OWNED)
    registry.update_session_data("h", {"forwards": [forward.to_dict()]})
    manager = ForwardManager("user@host", registry, "h", MasterRunner())

    with pytest.raises(ForwardCleanupError):
        await manager.release_all()

    assert manager.items == [forward]
