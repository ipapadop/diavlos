# SPDX-License-Identifier: Apache-2.0
"""Tests for the check of the shell tools of a host, on a real shell with fake programs."""

import os
import shutil
import signal
import time
from collections.abc import Generator
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from diavlos import tool_check
from diavlos.exceptions import TransportError
from diavlos.runtime.dtach import DtachRuntime
from diavlos.runtime.runtime import Runtime
from diavlos.runtime.screen import ScreenRuntime
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.tool_check import HostCheck, check_host
from diavlos.tools import Feature, ToolStatus
from diavlos.transport import LocalTransport, Transport
from examples.custom_backend import FifoShellRuntime

SHELL_TOOLS: tuple[type[Runtime], ...] = (TmuxRuntime, ScreenRuntime, DtachRuntime)


def fake_program(directory: Path, name: str, body: str) -> str:
    program = directory / name
    program.write_text(f"#!/bin/sh\n{body}\n")
    program.chmod(0o755)
    return str(program)


@pytest.fixture(autouse=True)
def fake_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point each runtime at a fake of its program and of the process tools."""
    for runtime, printed in (
        (TmuxRuntime, "tmux 3.6"),
        (ScreenRuntime, "Screen version 4.09.01 (GNU) 20-Aug-23"),
        (DtachRuntime, "dtach - version 0.9, compiled on Jan  1 2026"),
    ):
        program = fake_program(tmp_path, runtime.executable, f"echo '{printed}'")
        monkeypatch.setattr(runtime, "executable", program)
    for variable in ("pgrep_executable", "pkill_executable"):
        program = fake_program(tmp_path, variable, ":")
        monkeypatch.setattr(Runtime, variable, program)


async def check(*runtimes: type[Runtime]) -> dict[str, ToolStatus]:
    return (await check_host(LocalTransport(), runtimes)).tools


async def test_every_tool_is_usable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # macOS has no `timeout`, which screen needs.
    program = fake_program(tmp_path, "fake-timeout", 'shift 2; exec "$@"')
    monkeypatch.setattr(ScreenRuntime, "timeout_executable", program)

    tools = await check(*SHELL_TOOLS)

    every = {Feature.ATTACH, Feature.CAPTURE, Feature.JOBS}
    assert tools == {
        "tmux": ToolStatus(
            "tmux",
            usable=True,
            version="3.6",
            features=frozenset(every | {Feature.INTERRUPT}),
            reason=None,
        ),
        "screen": ToolStatus(
            "screen", usable=True, version="4.09.01", features=frozenset(every), reason=None
        ),
        "dtach": ToolStatus(
            "dtach",
            usable=True,
            version="0.9",
            features=frozenset(every | {Feature.INTERRUPT}),
            reason=None,
        ),
    }
    assert list(tools) == ["tmux", "screen", "dtach"]


@pytest.mark.parametrize(
    ("printed", "usable", "version", "reason"),
    [
        ("tmux 3.6", True, "3.6", None),
        ("tmux 3.3a", True, "3.3a", None),
        ("tmux 2.0", False, "2.0", "needs 2.1 or later"),
        ("tmux master", True, None, None),
    ],
)
async def test_tmux_version(
    tmp_path: Path, *, printed: str, usable: bool, version: str | None, reason: str | None
) -> None:
    fake_program(tmp_path, "tmux", f"echo '{printed}'")

    status = (await check(TmuxRuntime))["tmux"]

    assert (status.usable, status.version, status.reason) == (usable, version, reason)


async def test_missing_program(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(TmuxRuntime, "executable", "/nonexistent/tmux")

    status = (await check(TmuxRuntime))["tmux"]

    assert (status.usable, status.version, status.reason) == (False, None, "not installed")


async def test_missing_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(TmuxRuntime, "pgrep_executable", "/nonexistent/pgrep")
    monkeypatch.setattr(TmuxRuntime, "pkill_executable", "/nonexistent/it's pkill")

    status = (await check(TmuxRuntime))["tmux"]

    assert (status.usable, status.reason) == (
        False,
        "needs /nonexistent/pgrep, /nonexistent/it's pkill",
    )


async def test_a_tool_that_fails_is_unusable(tmp_path: Path) -> None:
    fake_program(tmp_path, "tmux", "exit 3")

    status = (await check(TmuxRuntime))["tmux"]

    assert (status.usable, status.reason) == (False, "the check failed with status 3")


async def test_hanging_tool_does_not_affect_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_program(tmp_path, "tmux", "sleep 30")
    monkeypatch.setattr(tool_check, "TOOL_SECONDS", 1)

    tools = await check(TmuxRuntime, DtachRuntime)

    assert tools["tmux"].reason == "did not answer within 1 seconds"
    assert tools["dtach"].usable


@pytest.fixture
def child_pid_file(tmp_path: Path) -> Generator[Path]:
    """Name a file for the ID of a child that a fake tool starts, and end that child."""
    pid_file = tmp_path / "child"
    yield pid_file
    if pid_file.exists():
        with suppress(ProcessLookupError):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_a_child_that_keeps_the_output_is_not_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_pid_file: Path
) -> None:
    fake_program(tmp_path, "tmux", f"sleep 20 &\necho $! > '{child_pid_file}'\necho 'tmux 3.6'")
    monkeypatch.setattr(tool_check, "TOOL_SECONDS", 1)
    started = time.monotonic()

    tools = await check(TmuxRuntime, DtachRuntime)

    assert time.monotonic() - started < 10
    os.kill(int(child_pid_file.read_text()), 0)  # the child still runs
    assert (tools["tmux"].usable, tools["tmux"].version) == (True, "3.6")
    assert tools["dtach"].usable


@pytest.mark.skipif(shutil.which("timeout") is None, reason="the replacement only sends SIGTERM")
async def test_a_tool_that_ignores_sigterm_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_pid_file: Path
) -> None:
    fake_program(tmp_path, "tmux", f"trap '' TERM\nsleep 20 &\necho $! > '{child_pid_file}'\nwait")
    monkeypatch.setattr(tool_check, "TOOL_SECONDS", 1)
    started = time.monotonic()

    tools = await check(TmuxRuntime, DtachRuntime)

    assert time.monotonic() - started < 10
    assert tools["tmux"].reason == "did not answer within 1 seconds"
    assert tools["dtach"].usable


@pytest.mark.parametrize("status", [124, 137, 143])
async def test_statuses_of_a_time_limit(tmp_path: Path, status: int) -> None:
    fake_program(tmp_path, "tmux", f"exit {status}")

    tool = (await check(TmuxRuntime))["tmux"]

    assert tool.reason == "did not answer within 5 seconds"


@pytest.mark.parametrize("runtime", SHELL_TOOLS)
def test_missing_process_information(runtime: type[Runtime]) -> None:
    status = runtime.read_check("missing process information\n")

    assert (status.usable, status.reason) == (False, "needs process information")


@pytest.mark.parametrize("runtime", [ScreenRuntime, DtachRuntime])
def test_missing_bash(runtime: type[Runtime]) -> None:
    command = runtime.check_command()
    assert command is not None
    assert "missing /bin/bash" in command

    status = runtime.read_check("missing /bin/bash\n")

    assert (status.usable, status.reason) == (False, "needs /bin/bash")


def test_screen_that_is_too_old() -> None:
    status = ScreenRuntime.read_check("Screen version 3.09.15 (GNU) 2-Jan-03\n")

    assert (status.usable, status.version, status.reason) == (
        False,
        "3.09.15",
        "needs 4.0 or later",
    )


async def test_a_workspace_check_that_runs_out_of_time_says_no(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = fake_program(tmp_path, "expired-timeout", "exit 137")
    monkeypatch.setattr(Runtime, "timeout_executable", program)

    checked = await check_host(LocalTransport(), [], workspace=str(tmp_path))

    assert checked.workspace_ok is False


async def test_workspace_without_timeout_is_checked_without_a_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Runtime, "timeout_executable", "/nonexistent/timeout")

    checked = await check_host(LocalTransport(), [], workspace=str(tmp_path))

    assert checked.workspace_ok is True


def host_without_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave only `sh` on `PATH`, so that the host has no `timeout`."""
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    for name in ("sh", "base64", "find", "sed", "sleep"):
        program = shutil.which(name)
        assert program is not None
        (bin_directory / name).symlink_to(program)
    monkeypatch.setenv("PATH", str(bin_directory))


async def test_screen_needs_a_real_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host_without_timeout(tmp_path, monkeypatch)

    tools = await check(*SHELL_TOOLS)

    assert tools["screen"].reason == "needs timeout"
    assert tools["tmux"].usable
    assert tools["dtach"].usable


async def test_a_snippet_that_cannot_be_bounded_is_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = tmp_path / "ran"
    fake_program(tmp_path, "tmux", f": > '{ran}'")
    monkeypatch.setattr(TmuxRuntime, "timeout_executable", "/nonexistent/timeout")

    status = (await check(TmuxRuntime))["tmux"]

    assert (status.usable, status.reason) == (False, "needs /nonexistent/timeout")
    assert not ran.exists()


async def test_output_is_read_only_if_the_snippet_ran() -> None:
    """A type of the user can take any output as success."""

    class TrustingRuntime(TmuxRuntime):
        timeout_executable = "/nonexistent/timeout"

        @classmethod
        def read_check(cls, output: str) -> ToolStatus:
            pytest.fail(f"read {output!r}")

    status = (await check(TrustingRuntime, DtachRuntime))["tmux"]

    assert status == ToolStatus(
        "tmux",
        usable=False,
        version=None,
        features=TmuxRuntime.features,
        reason="needs /nonexistent/timeout",
    )


def transport_printing(output: str, limit: float | None = None) -> AsyncMock:
    transport = AsyncMock(spec=Transport)
    transport.run.return_value = output
    transport.call_time_limit.return_value = limit
    return transport


async def test_text_before_the_first_marker_is_ignored() -> None:
    transport = transport_printing(
        "Welcome\n__DIAVLOS_TOOL__ tmux\ntmux 3.6\n\n__DIAVLOS_EXIT__ 0\n"
    )

    checked = await check_host(transport, [TmuxRuntime])

    assert checked.tools["tmux"].version == "3.6"


async def test_missing_markers_raise() -> None:
    with pytest.raises(TransportError):
        await check_host(transport_printing("Welcome\n"), [TmuxRuntime])
    with pytest.raises(TransportError):
        await check_host(transport_printing(""), [], workspace="/srv")


@pytest.mark.parametrize(("limit", "seconds"), [(None, 5), (10.0, 2), (1.0, 1), (1000.0, 5)])
async def test_seconds_fit_the_limit_of_the_transport(limit: float | None, seconds: int) -> None:
    block = "".join(
        f"__DIAVLOS_TOOL__ {name}\n\n__DIAVLOS_EXIT__ 0\n" for name in ("tmux", "screen", "dtach")
    )
    transport = transport_printing(block, limit)

    await check_host(transport, SHELL_TOOLS)

    command = transport.run.await_args.args[0]
    assert command.count(f" {seconds} sh -c ") == len(SHELL_TOOLS)


@pytest.mark.parametrize(
    ("workspace", "ok"),
    [("a b", True), ("it's", True), ("-x", True), ("./-", True), ("missing", False), (None, None)],
)
async def test_workspace(
    tmp_path: Path, *, monkeypatch: pytest.MonkeyPatch, workspace: str | None, ok: bool | None
) -> None:
    for name in ("a b", "it's", "-x", "-"):
        (tmp_path / name).mkdir()
    monkeypatch.chdir(tmp_path)

    checked = await check_host(LocalTransport(), [TmuxRuntime], workspace=workspace)

    assert checked.workspace_ok is ok


async def test_unreachable_host_raises() -> None:
    transport = transport_printing("")
    transport.run.side_effect = TransportError("unreachable")

    with pytest.raises(TransportError, match="unreachable"):
        await check_host(transport, SHELL_TOOLS)


async def test_a_runtime_without_a_check_is_not_asked() -> None:
    assert await check_host(LocalTransport(), [FifoShellRuntime]) == HostCheck({}, None)
    assert await FifoShellRuntime.check_service(None) is None
    with pytest.raises(NotImplementedError):
        FifoShellRuntime.read_check("")
