# SPDX-License-Identifier: Apache-2.0
"""The command line, against fake hosts and a real registry file."""

import ast
import asyncio
import contextlib
import fcntl
import json
import os
import pty
import re
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import DEFAULT, AsyncMock, MagicMock, call

import pytest

from diavlos import (
    BatchSyncError,
    CleanupFailure,
    CommandResult,
    ContainerOptions,
    Diavlos,
    Feature,
    ForwardCleanupError,
    ForwardConfigurationError,
    ForwardSetupError,
    ForwardSpec,
    Job,
    JobOutput,
    JobStatus,
    LocalTransport,
    MountAccess,
    MountSpec,
    NoUsableToolError,
    ResolvedForward,
    ResolvedMount,
    ResolvedReverseForward,
    ResourceState,
    ReverseForwardSpec,
    Session,
    SessionExecutionError,
    SessionSetupError,
    SessionStatus,
    SessionTimeoutError,
    SessionType,
    SSHFSConfig,
    SyncFailure,
    SyncMapping,
    ToolStatus,
    TransportError,
    UnrecordedSession,
    cli,
)
from diavlos.concurrency import settled, was_abandoned
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.runtime.runtime import RuntimeStatus
from tests.unit.fakes import PerSessionTransport, tmux_data
from tests.waiting import wait_until


def _host(*running: str, error: str | None = None) -> PerSessionTransport:
    """Return a host that runs the sessions with these handles, or that does not answer."""
    host = PerSessionTransport(set(running))
    host.probe_error = TransportError(error) if error is not None else None
    return host


@pytest.fixture
def file(tmp_path: Path) -> cli.RegistryFile:
    return cli.RegistryFile(tmp_path / "state" / "sessions.json")


@pytest.fixture
def hosts(monkeypatch: pytest.MonkeyPatch) -> dict[str | None, PerSessionTransport]:
    """Replace both transports with the fake of the host they are asked for."""
    fakes: dict[str | None, PerSessionTransport] = {}
    monkeypatch.setattr(cli, "LocalTransport", lambda: fakes[None])

    class FakeSSHTransport:
        """Stays a class, for `isinstance`."""

        def __new__(cls, host: str, **_options: Any) -> PerSessionTransport:
            return fakes[host]

    monkeypatch.setattr(cli, "SSHTransport", FakeSSHTransport)
    return fakes


def _add(
    registry: SessionRegistry,
    handle_id: str,
    host: str | None = None,
    state: SessionRecordState = SessionRecordState.ACTIVE,
) -> None:
    data = tmux_data(handle_id, runtime={"name": f"diavlos-{handle_id}", "state": "owned"})
    data["host"] = host
    registry.set_record(handle_id, data, SessionType.TMUX, state=state)


@contextlib.contextmanager
def _held(file: cli.RegistryFile, handle_id: str, *, alone: bool = True) -> Iterator[None]:
    """Use a session in another process, because the locks of one process don't exclude it."""
    script = """
import asyncio, sys
from pathlib import Path
from diavlos import cli

async def main():
    async with cli.RegistryFile(Path(sys.argv[1])).session(sys.argv[2], alone=sys.argv[3] == "1"):
        print("held", flush=True)
        sys.stdin.read()

asyncio.run(main())
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, str(file.path), handle_id, str(int(alone))],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as holder:
        assert holder.stdout is not None
        assert holder.stdin is not None
        assert holder.stdout.readline() == b"held\n"
        try:
            yield
        finally:
            holder.stdin.close()


def _change_record(
    file: cli.RegistryFile, handle_id: str, change: dict[str, Any]
) -> dict[str, Any]:
    """Change or add a record as another version could, and return it."""
    data = json.loads(file.path.read_text())
    record = data["sessions"].setdefault(handle_id, {})
    record |= change
    file.path.write_text(json.dumps(data))
    return record


def _run(file: cli.RegistryFile, *arguments: str) -> int:
    return cli.main(["--registry", str(file.path), *arguments])


def _handles(file: cli.RegistryFile) -> list[str]:
    return file.read().list_handles(include_incomplete=True)


@pytest.mark.parametrize("content", ["{", "[]"])
def test_invalid_file_is_kept(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    file.path.parent.mkdir()
    file.path.write_text(content)

    assert _run(file, "reconcile") == cli.FAILURE

    assert capsys.readouterr().err.startswith("diavlos-cli: ")
    assert file.path.read_text() == content


def test_default_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cli.REGISTRY_VARIABLE, raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    assert cli.default_registry() == Path("~/.local/state/diavlos/sessions.json")

    monkeypatch.setenv("XDG_STATE_HOME", "/state")
    assert cli.default_registry() == Path("/state/diavlos/sessions.json")

    monkeypatch.setenv(cli.REGISTRY_VARIABLE, "/mine.json")
    assert cli.default_registry() == Path("/mine.json")


def test_list_asks_own_hosts(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
) -> None:
    hosts.update({None: _host("a"), "far": _host("b"), "down": _host(error="x")})
    registry = file.read()
    _add(registry, "a")
    _add(registry, "b", "far")
    _add(registry, "c", "down")
    _add(registry, "d")

    assert _run(file, "list", "--json") == 0

    rows = json.loads(capsys.readouterr().out)
    assert [(row["handle_id"], row["host"], row["status"], row["error"]) for row in rows] == [
        ("a", None, "active", None),
        ("b", "far", "active", None),
        ("c", "down", "unreachable", "x"),
        ("d", None, "ended", None),
    ]


def test_reconcile_uses_own_hosts(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reconcile releases only what no longer runs on its own host."""
    hosts.update({None: _host(), "far": _host("b"), "down": _host(error="x")})
    registry = file.read()
    _add(registry, "a")
    _add(registry, "b", "far")
    _add(registry, "c", "down")
    _add(registry, "d", state=SessionRecordState.CREATING)

    assert _run(file, "reconcile", "--dry-run") == cli.FAILURE
    assert _handles(file) == ["a", "b", "c", "d"]
    assert "a: ended, would be released" in capsys.readouterr().out

    assert _run(file, "reconcile") == cli.FAILURE
    assert _handles(file) == ["b", "c", "d"]
    output = capsys.readouterr()
    assert output.out == "b: active, kept\nd: incomplete, kept\na: ended, released\n"
    assert output.err == "c: x\n"

    assert _run(file, "reconcile", "--incomplete") == cli.FAILURE
    assert _handles(file) == ["b", "c"]


def test_reconcile_rechecks_under_lock(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Between the probe and the lock, one session was finished and another released."""
    hosts[None] = _host("h")
    registry = file.read()
    _add(registry, "h")

    async def outdated_probe(_registry: SessionRegistry) -> dict[str, cli.SessionStatus]:
        async with file.session("h"):
            return {"h": cli.SessionStatus.INCOMPLETE, "gone": cli.SessionStatus.ENDED}

    monkeypatch.setattr(cli, "probe", outdated_probe)

    assert _run(file, "reconcile", "--incomplete") == 0

    assert capsys.readouterr().out == "h: active, kept\n"
    assert _handles(file) == ["h"]


def test_exec_incomplete_session(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exec names the command that ends an incomplete session."""
    registry = file.read()
    _add(registry, "h", state=SessionRecordState.CREATING)

    assert _run(file, "exec", "h", "true") == cli.FAILURE
    assert "is creating; end it with: diavlos-cli terminate h" in capsys.readouterr().err


@pytest.mark.parametrize("options", [[], ["--keep-children"]])
def test_terminate_uses_host(
    file: cli.RegistryFile, hosts: dict[str | None, PerSessionTransport], options: list[str]
) -> None:
    hosts["far"] = _host("b")
    registry = file.read()
    _add(registry, "b", "far")

    assert _run(file, "terminate", *options, "b") == 0

    assert any("kill-session" in command for command in hosts["far"].commands)
    looked_up = any("list-panes" in command for command in hosts["far"].commands)
    assert looked_up == (not options)
    assert _handles(file) == []


@pytest.mark.parametrize("command", [["list"], ["terminate", "c"]])
def test_error_escapes_control_characters(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    """An error can hold the output of a command that ran in the session."""
    hosts["down"] = _host(error="first\x1b]0;title\x07\nsecond\x1b[2K\n")
    registry = file.read()
    _add(registry, "c", "down")

    _run(file, *command)

    error = capsys.readouterr().err
    assert "first\\x1b]0;title\\x07\nsecond\\x1b[2K\n" in error
    assert all(line.isprintable() for line in error.splitlines())


@pytest.mark.parametrize("command", ["inspect", "attach", "terminate"])
def test_an_unknown_handle_is_an_error(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert _run(file, command, "nope") == cli.FAILURE
    assert capsys.readouterr().err == "diavlos-cli: No session has the handle 'nope'\n"


def _add_named(registry: SessionRegistry, handle_id: str, name: str) -> None:
    data = tmux_data(handle_id, runtime={"name": name, "state": "owned"})
    registry.set_record(handle_id, {**data, "name": name}, SessionType.TMUX)


@pytest.mark.parametrize(
    ("reference", "handle_id"),
    [
        ("build", "abcd1"),
        ("abcd1", "abcd1"),
        ("abcd2", "abcd2"),
        ("fade", "fade55"),
        ("fad", None),  # too short for a prefix
        ("build-x", None),  # not the exact name
        ("fade55", "fade55"),  # a whole handle wins over a name
    ],
)
def test_a_session_is_found_by_name_or_prefix(
    file: cli.RegistryFile,
    capsys: pytest.CaptureFixture[str],
    hosts: dict[str | None, PerSessionTransport],
    reference: str,
    handle_id: str | None,
) -> None:
    hosts[None] = _host()
    registry = file.read()
    _add_named(registry, "abcd1", "build")
    _add_named(registry, "abcd2", "fade55")
    _add_named(registry, "fade55", "web")

    status = _run(file, "inspect", reference)

    out, err = capsys.readouterr()
    if handle_id is None:
        assert (status, err) == (1, f"diavlos-cli: No session has the handle {reference!r}\n")
    else:
        assert json.loads(out)["data"]["handle_id"] == handle_id


def test_a_container_and_an_unnamed_session(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hosts[None] = _host()
    monkeypatch.setattr(Diavlos, "session_status", AsyncMock(return_value=SessionStatus.ACTIVE))
    registry = file.read()
    docker = {
        "container_id": "0" * 64,
        "image": "i",
        "stop_timeout": 1,
        "runtime": {"name": "box", "state": "owned"},
    }
    root = {"path": "/tmp/diavlos-session-dock1", "state": "planned"}
    registry.set_record(
        "dock1",
        {"handle_id": "dock1", "host": None, **docker, "session_root": root},
        SessionType.DOCKER,
    )
    record = registry.get_record("dock1")
    assert record is not None
    assert cli.session_name(record) == "box"
    assert cli.session_name({"type": SessionType.DTACH, "data": {}}) is None
    assert cli.session_name({"type": "docker", "data": {"runtime": {}}}) is None

    assert _run(file, "inspect", "box") == 0
    assert json.loads(capsys.readouterr().out)["data"]["handle_id"] == "dock1"


@pytest.mark.parametrize("reference", ["build", "abcd", "ffff"])
def test_terminate_refuses_several_matches(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
    reference: str,
) -> None:
    hosts[None] = _host()
    registry = file.read()
    _add_named(registry, "abcd1", "build")
    _add_named(registry, "abcd2", "build")
    _add_named(registry, "ffff1", "web")
    _add_named(registry, "e", "ffff")  # the name of one, and the prefix of another

    assert _run(file, "terminate", reference) == cli.FAILURE

    error = capsys.readouterr().err
    assert f"Several sessions match {reference!r}" in error
    assert ("ffff1 (web), e (ffff)" if reference == "ffff" else "abcd1 (build)") in error
    assert len(_handles(file)) == 4


def test_terminate_takes_a_name(
    file: cli.RegistryFile, hosts: dict[str | None, PerSessionTransport]
) -> None:
    hosts[None] = _host("abcd1")
    registry = file.read()
    _add(registry, "abcd1")
    _add(registry, "abcd2")

    assert _run(file, "terminate", "diavlos-abcd1") == 0

    assert _handles(file) == ["abcd2"]


def test_a_failed_release_names_what_is_left(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
) -> None:
    hosts["down"] = _host(error="no route\n")
    registry = file.read()
    _add(registry, "c", "down")

    assert _run(file, "terminate", "c") == cli.FAILURE

    error = capsys.readouterr().err
    assert "not released: runtime c: no route\n  to retry" in error
    assert "to retry: diavlos-cli terminate c" in error
    assert _handles(file) == ["c"]


@pytest.mark.parametrize(
    ("words", "command"),
    [
        (["ls | wc -l"], "ls | wc -l"),
        (["--", "ls", "-l", "a b"], "ls -l 'a b'"),
        (["--", "git", "checkout", "--", "main"], "git checkout -- main"),
    ],
    ids=["shell-line", "arguments", "inner-dashes"],
)
def test_exec_does_not_hold_lock(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    words: list[str],
    command: str,
) -> None:
    """Exec passes on the output and status without holding the lock."""
    hosts[None] = _host()
    registry = file.read()
    _add(registry, "h")
    session = MagicMock()
    session.__enter__.return_value = session

    async def run(command: str, *, timeout: float | None, **_scope: Any) -> CommandResult:
        with _held(file, "h"):
            return CommandResult(command, 3, "out", f"err {timeout}")

    session.run = AsyncMock(side_effect=run)
    monkeypatch.setattr(Diavlos, "get_session", AsyncMock(return_value=session))

    assert _run(file, "exec", "--timeout", "500", "h", *words) == 3

    assert session.run.call_args.args == (command,)
    assert capsys.readouterr() == ("out", "err 500.0")
    session.__exit__.assert_called_once()


@pytest.mark.parametrize(
    ("arguments", "session_type", "options"),
    [
        (["tmux", "work", "sub"], "tmux", {"name": "work", "workspace": "{cwd}/sub"}),
        (
            ["dtach", "/w", "--keep-log", "--host", "far"],
            "dtach",
            {"workspace": "/w", "keep_log": True},
        ),
        (
            ["tmux", "work", "/w", "--session-root-parent", "/data"],
            "tmux",
            {"name": "work", "workspace": "/w", "session_root_parent": "/data"},
        ),
        (
            ["dtach", "/w", "--session-root-parent", "/data"],
            "dtach",
            {"workspace": "/w", "keep_log": False, "session_root_parent": "/data"},
        ),
        (
            ["docker", "alpine", "--name", "box"],
            "docker",
            {
                "image": "alpine",
                "name": "box",
                "forwards": [],
                "options": ContainerOptions(),
                "late_mount_root": None,
                "mount_config": None,
            },
        ),
        (
            ["docker", "alpine", "--forward", "80", "--forward", "8443:443"],
            "docker",
            {
                "image": "alpine",
                "name": None,
                "forwards": [
                    ForwardSpec(session_port=80),
                    ForwardSpec(session_port=443, caller_port=8443),
                ],
                "options": ContainerOptions(),
                "late_mount_root": None,
                "mount_config": None,
            },
        ),
        (
            [
                *("docker", "alpine", "--env", "A=1", "--env", "B=x=y", "--env", "A=2"),
                *("--workdir", "/w", "--user", "1:2", "--command", "sleep 9", "--memory", "1g"),
                *("--cpus", "1.5", "--gpus", "all", "--device", "/dev/fuse", "--network", "net"),
                *("--late-mount-root", "/mnt", "--source-host", "me@here", "--source-port", "2222"),
                *("--identity-file", "/k", "--known-hosts-file", "/h"),
                *("--sshfs-option", "cache=no"),
            ],
            "docker",
            {
                "image": "alpine",
                "name": None,
                "forwards": [],
                "options": ContainerOptions(
                    environment={"A": "2", "B": "x=y"},
                    working_dir="/w",
                    user="1:2",
                    command="sleep 9",
                    mem_limit="1g",
                    cpus=1.5,
                    gpus="all",
                    devices=("/dev/fuse",),
                    network="net",
                ),
                "late_mount_root": "/mnt",
                "mount_config": SSHFSConfig("me@here", 2222, "/k", "/h", ("cache=no",)),
            },
        ),
    ],
)
def test_create_prints_the_handle(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    session_type: str,
    options: dict[str, Any],
) -> None:
    hosts.update({None: _host(), "far": _host()})
    session = MagicMock(handle_id="new")
    session.__enter__.return_value = session
    created: list[tuple[str | None, str, dict[str, Any]]] = []

    async def create_session(self: Diavlos, kind: SessionType, **kwargs: Any) -> MagicMock:
        assert kwargs.pop("user_data")["label"] is None
        created.append((self.host, kind, kwargs))
        _add(self.registry, "new")
        return session

    monkeypatch.setattr(Diavlos, "create_session", create_session)

    assert _run(file, "create", *arguments) == 0

    expected = {
        key: value.format(cwd=Path.cwd()) if isinstance(value, str) else value
        for key, value in options.items()
    }
    assert created == [("far" if "far" in arguments else None, session_type, expected)]
    assert capsys.readouterr().out == "new\n"


def test_attach_exit_status(
    file: cli.RegistryFile,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A shell exits with the status of its last command, which is not a failure to attach."""
    session = MagicMock()
    session.__enter__.return_value = session
    session.__exit__.return_value = False

    async def attach() -> None:
        await LocalTransport().interactive("exit 130")

    session.attach = attach
    monkeypatch.setattr(cli, "open_session", AsyncMock(return_value=session))

    assert _run(file, "attach", "h") == 130

    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("arguments", "method"),
    [
        (["exec", "h", "sleep 1000"], "run"),
        (["push", "h", "big", "/big"], "push"),
        (["pull", "h", "/big", "big"], "pull"),
        (["push-manifest", "h", "m.json"], "push_manifest"),
    ],
)
def test_time_limit_covers_rebuild_only(
    file: cli.RegistryFile, monkeypatch: pytest.MonkeyPatch, arguments: list[str], method: str
) -> None:
    """The rebuild of a remote session is limited, but not the command or copy that follows."""
    limits: list[float | None] = []
    session = MagicMock()
    session.__enter__.return_value = session

    async def get_session(self: Diavlos, _handle: str) -> MagicMock:
        session.transport = self.transport
        limits.append(self.transport.timeout)
        return session

    async def work(*_arguments: str, **_options: Any) -> CommandResult:
        limits.append(session.transport.timeout)
        return CommandResult("", 0, "", "")

    setattr(session, method, AsyncMock(side_effect=work))
    monkeypatch.setattr(Diavlos, "get_session", get_session)
    registry = file.read()
    _add(registry, "h", "far")

    assert _run(file, *arguments) == 0

    assert limits == [cli.REMOTE_TIMEOUT_SECONDS, None]


def test_exec_needs_a_command(file: cli.RegistryFile, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(file, "exec", "h") == cli.FAILURE
    assert "command" in capsys.readouterr().err


def test_interrupt_ends_lock_wait(
    file: cli.RegistryFile, hosts: dict[str | None, PerSessionTransport]
) -> None:
    """Version 0.1.0 locks the whole file, and a blocking wait would hold up the interrupt."""
    hosts[None] = _host("h")
    registry = file.read()
    _add(registry, "h")
    holder = os.open(file.path.with_name(f"{file.path.name}.lock"), os.O_RDWR | os.O_CREAT)
    fcntl.flock(holder, fcntl.LOCK_EX)
    interrupt = threading.Timer(0.3, signal.raise_signal, [signal.SIGINT])
    interrupt.start()
    try:
        assert _run(file, "terminate", "h") == cli.INTERRUPTED
    finally:
        interrupt.cancel()
        os.close(holder)

    assert _handles(file) == ["h"]


@pytest.mark.parametrize(
    "arguments", [["exec", "h", "true"], ["terminate", "h"], ["forward", "h", "80"]]
)
def test_a_busy_session_is_an_error(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    """The command fails at once, before it reaches the host."""
    _add(file.read(), "h")

    with _held(file, "h"):
        assert _run(file, *arguments) == cli.FAILURE

    error = capsys.readouterr().err
    assert error == "diavlos-cli: Session 'h' is in use by another command; try again\n"


def test_a_busy_session_does_not_block_another(
    file: cli.RegistryFile, hosts: dict[str | None, PerSessionTransport]
) -> None:
    hosts[None] = _host("near")
    _add(file.read(), "near")
    _add(file.read(), "far", "stalled")

    with _held(file, "far"):
        assert _run(file, "terminate", "near") == 0

    assert _handles(file) == ["far"]


def test_commands_share_a_session_with_nothing_to_restore(
    file: cli.RegistryFile, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Otherwise, two commands that start at the same time would fail."""
    session = _session_mock()
    session.transport = LocalTransport()
    session.run.return_value = CommandResult("true", 0, "", "")
    monkeypatch.setattr(Diavlos, "get_session", AsyncMock(return_value=session))
    _add(file.read(), "h")
    with _held(file, "h", alone=False):
        assert _run(file, "exec", "h", "true") == 0
        assert _run(file, "terminate", "h") == cli.FAILURE

        forward = ResolvedForward(ForwardSpec(session_port=80), caller_port=8080)
        file.read().update_session_data("h", {"forwards": [forward.to_dict()]})
        assert _run(file, "exec", "h", "true") == cli.FAILURE

    assert capsys.readouterr().err.count("in use by another command") == 2


def test_a_session_being_created_is_not_released(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its record looks like one that a crash left."""
    hosts[None] = _host()
    outputs: list[str] = []

    async def create_session(self: Diavlos, _kind: SessionType, **_options: Any) -> MagicMock:
        _add(self.registry, "new", state=SessionRecordState.CREATING)
        outputs.append(
            subprocess.run(
                [
                    *(sys.executable, "-m", "diavlos.cli", "--registry", str(file.path)),
                    *("reconcile", "--incomplete"),
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        return MagicMock()

    monkeypatch.setattr(Diavlos, "create_session", create_session)

    assert _run(file, "create", "docker", "alpine") == 0

    assert outputs == ["new: in use by another command, kept\n"]
    assert _handles(file) == ["new"]


@pytest.mark.parametrize(
    ("arguments", "outcome"),
    [
        (["exec", "--timeout", "0.3", "h", "true"], "so the command was not started"),
        (["interrupt", "--timeout", "0.3", "h"], "so nothing was interrupted"),
        (["wait", "--timeout", "0.3", "h", "a" * 32], "so the state of the job is unknown"),
    ],
)
def test_the_timeout_covers_a_host_that_does_not_answer(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    outcome: str,
) -> None:
    hosts[None] = _host("h")

    async def stalled(_command: object) -> str:
        await asyncio.sleep(60)
        return ""

    monkeypatch.setattr(hosts[None], "run", stalled)
    _add(file.read(), "h")
    started = time.monotonic()

    assert _run(file, *arguments) == cli.FAILURE

    assert time.monotonic() - started < 10
    error = capsys.readouterr().err
    assert error == f"diavlos-cli: The session did not answer within 0.3 seconds, {outcome}\n"


def test_the_timeout_covers_a_lock_of_the_whole_file(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str]
) -> None:
    _add(file.read(), "h")
    with Path(f"{file.path}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert _run(file, "exec", "--timeout", "0.3", "h", "true") == cli.FAILURE

    assert "so the command was not started" in capsys.readouterr().err


def test_an_interrupt_that_stalls_ends(
    file: cli.RegistryFile,
    session: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The host stops answering after the session was opened."""
    monkeypatch.setattr(cli, "ANSWER_SECONDS", 0.1)

    async def stalled(**_options: Any) -> None:
        await asyncio.sleep(60)

    session.interrupt.side_effect = stalled

    assert _run(file, "interrupt", "--timeout", "0.3", "h") == cli.FAILURE
    assert "so the command may still run" in capsys.readouterr().err


def test_create_relative_remote_workspace(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str]
) -> None:
    """Create refuses a relative workspace on a remote host."""
    assert _run(file, "create", "tmux", "work", "sub", "--host", "far") == cli.FAILURE
    assert "absolute path: 'sub'" in capsys.readouterr().err


def test_uses_public_package_only() -> None:
    """It is an example, so it must not rely on what an application should not import."""
    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    imported = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("diavlos")
    }

    assert imported == {"diavlos"}


@pytest.mark.parametrize(
    "arguments",
    [["docker", "alpine"], ["auto", "/w"]],
    ids=["docker", "auto"],
)
@pytest.mark.parametrize("interrupts", [1, 2])
def test_interrupted_create(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interrupts: int,
    arguments: list[str],
) -> None:
    """A step that nothing can stop holds the first interrupt, and a second one ends the wait."""
    hosts[None] = _host()
    registry = file.read()
    _add(registry, "old")
    step_seconds = 0.5 if interrupts == 1 else 60

    def interrupt_in(seconds: float) -> None:
        # To the main thread, as from a terminal: only that wakes a loop that waits for long.
        main_thread = threading.main_thread().ident
        threading.Timer(seconds, signal.pthread_kill, [main_thread, signal.SIGINT]).start()

    async def interrupt_again(creation: asyncio.Task[Any]) -> None:
        # Only once the first is handled: the system merges two that are pending into one.
        await wait_until(lambda: creation.cancelling() > 0, description="the first interrupt")
        interrupt_in(0.2)

    async def create_session(self: Diavlos, *_kind: SessionType, **_options: Any) -> None:
        _add(self.registry, "new", state=SessionRecordState.CREATING)
        creation = asyncio.current_task()
        assert creation is not None
        interrupt_in(0.2)
        again = asyncio.create_task(interrupt_again(creation)) if interrupts == 2 else None
        try:
            await settled(asyncio.sleep(step_seconds), grace=None)
        except asyncio.CancelledError as exc:
            if not was_abandoned(exc):
                self.registry.delete_record("new")
            raise
        finally:
            if again is not None:
                again.cancel()

    monkeypatch.setattr(Diavlos, "create_session", create_session)
    monkeypatch.setattr(Diavlos, "create_auto_session", create_session)

    assert _run(file, "create", *arguments) == cli.INTERRUPTED

    error = capsys.readouterr().err
    assert error.count("Interrupt again") == 1
    assert ("diavlos-cli terminate new" in error) == (interrupts == 2)
    assert "terminate old" not in error
    assert _handles(file) == (["old"] if interrupts == 1 else ["old", "new"])


@pytest.mark.parametrize(
    ("arguments", "options"),
    [
        (["sub"], {"workspace": "{cwd}/sub"}),
        (["/w", "--host", "far", "--label", "me"], {"workspace": "/w"}),
        (
            ["/w", "--need", "attach", "--need", "jobs", "--session-root-parent", "/data"],
            {
                "workspace": "/w",
                "required_features": ["attach", "jobs"],
                "session_root_parent": "/data",
            },
        ),
        (
            ["/w", "--need", "isolation", "--image", "alpine"],
            {"workspace": "/w", "required_features": ["isolation"], "image": "alpine"},
        ),
    ],
)
def test_create_auto(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    options: dict[str, Any],
) -> None:
    hosts.update({None: _host(), "far": _host()})
    session = MagicMock(handle_id="new", session_type="tmux")
    session.__enter__.return_value = session
    created: list[tuple[str | None, dict[str, Any], Any]] = []

    async def create_auto_session(self: Diavlos, **kwargs: Any) -> MagicMock:
        user_data = kwargs.pop("user_data")
        created.append((self.host, kwargs, user_data))
        _add(self.registry, "new")
        return session

    monkeypatch.setattr(Diavlos, "create_auto_session", create_auto_session)

    assert _run(file, "create", "auto", *arguments) == 0

    expected = {"required_features": [], "image": None, "session_root_parent": None} | options
    expected["workspace"] = expected["workspace"].format(cwd=Path.cwd())
    [(host, kwargs, user_data)] = created
    assert (host, kwargs) == ("far" if "far" in arguments else None, expected)
    assert user_data.keys() == {"created_at", "label"}
    assert user_data["label"] == ("me" if "--label" in arguments else None)
    assert capsys.readouterr() == ("new\n", "Picked tmux\n")
    session.__exit__.assert_called_once()


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["sub", "--host", "far"], "absolute path: 'sub'"),
        (["sub", "--need", "isolation", "--image", "alpine"], "absolute path: 'sub'"),
        ([""], "workspace must not be empty"),
        (["", "--host", "far"], "workspace must not be empty"),
        (["", "--need", "isolation", "--image", "alpine"], "workspace must not be empty"),
        (["/w", "--image", "alpine"], "--image needs --need isolation"),
        (["/w", "--image", ""], "--image needs --need isolation"),
        (["/w", "--need", "isolation"], "--need isolation needs --image"),
        (["/w", "--need", "isolation", "--image", ""], "--need isolation needs --image"),
    ],
)
def test_create_auto_refuses_arguments(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    message: str,
) -> None:
    hosts.update({None: _host(), "far": _host()})

    assert _run(file, "create", "auto", *arguments) == cli.FAILURE

    output = capsys.readouterr()
    assert message in output.err
    assert output.out == ""
    assert _handles(file) == []


def test_create_auto_refuses_an_unknown_feature(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as error:
        _run(file, "create", "auto", "/w", "--need", "nope")

    assert error.value.code == 2
    assert "invalid choice: 'nope'" in capsys.readouterr().err


def test_create_auto_names_why_each_type_was_passed_over(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hosts[None] = _host()
    tools = [("tmux", "no tmux"), ("dtach", "failed:\n\x1b[2K")]
    monkeypatch.setattr(
        Diavlos, "create_auto_session", AsyncMock(side_effect=NoUsableToolError(tools))
    )

    assert _run(file, "create", "auto", "/w") == cli.FAILURE

    error = (
        "diavlos-cli: No tool can start the session\n  tmux: no tmux\n  dtach: failed:\\n\\x1b[2K\n"
    )
    assert capsys.readouterr() == ("", error)


_STATUSES = [
    ToolStatus(
        "tmux",
        version="3.4",
        features=frozenset({Feature.JOBS, Feature.ATTACH}),
        reason=None,
    ),
    ToolStatus("dtach", version="\x1b[2K", features=frozenset(), reason="bad\n\x07"),
    ToolStatus(
        "docker",
        version=None,
        features=frozenset({Feature.ISOLATION}),
        reason="no daemon",
    ),
]


@pytest.fixture
def hosts_for_tools(hosts: dict[str | None, PerSessionTransport]) -> None:
    hosts.update({None: _host(), "far": _host()})


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """Make each host report `_STATUSES`, and return the hosts that were asked."""
    asked: list[str | None] = []

    async def check_tools(self: Diavlos) -> list[ToolStatus]:
        asked.append(self.host)
        return _STATUSES

    monkeypatch.setattr(Diavlos, "check_tools", check_tools)
    return asked


@pytest.mark.usefixtures("hosts_for_tools")
def test_tools_prints_a_table(
    file: cli.RegistryFile, checked: list[str | None], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(file, "tools") == 0

    lines = capsys.readouterr().out.splitlines()
    assert [line.split() for line in lines] == [
        ["TYPE", "USABLE", "VERSION", "FEATURES", "REASON"],
        ["tmux", "yes", "3.4", "attach,jobs", "-"],
        ["dtach", "no", "\\x1b[2K", "-", "bad\\n\\x07"],
        ["docker", "no", "-", "isolation", "no", "daemon"],
    ]
    assert checked == [None]


@pytest.mark.usefixtures("hosts_for_tools")
def test_tools_prints_json_without_the_registry(
    file: cli.RegistryFile, checked: list[str | None], capsys: pytest.CaptureFixture[str]
) -> None:
    file.path.parent.mkdir()
    file.path.write_text("{", encoding="utf-8")

    assert _run(file, "tools", "--json", "--host", "far") == 0

    rows = json.loads(capsys.readouterr().out)
    assert rows[0] == {
        "type": "tmux",
        "usable": True,
        "version": "3.4",
        "features": ["attach", "jobs"],
        "reason": None,
    }
    assert [row["usable"] for row in rows] == [True, False, False]
    assert checked == ["far"]
    assert file.path.read_text(encoding="utf-8") == "{"


@pytest.mark.usefixtures("hosts_for_tools")
def test_tools_succeeds_if_nothing_is_usable(
    file: cli.RegistryFile, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(Diavlos, "check_tools", AsyncMock(return_value=_STATUSES[1:]))

    assert _run(file, "tools") == 0
    assert len(capsys.readouterr().out.splitlines()) == 3


def _session_mock() -> MagicMock:
    """Make a session that a `with` statement enters and leaves."""
    session = MagicMock(spec=Session)
    session.__enter__.return_value = session
    session.__exit__.return_value = False
    return session


@pytest.fixture
def session(file: cli.RegistryFile, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """A session that `open_session()` returns for the handle `h`."""
    session = _session_mock()
    session.get_job.return_value = None
    session.transport = LocalTransport()
    monkeypatch.setattr(cli, "open_session", AsyncMock(return_value=session))
    return session


def _job(status: JobStatus = JobStatus.RUNNING, command: str = "make") -> MagicMock:
    job = MagicMock(spec=Job, id="a" * 32, command=command)
    job.status.return_value = status
    return job


@pytest.mark.parametrize(
    ("words", "command"), [(["make | tail"], "make | tail"), (["--", "ls", "a b"], "ls 'a b'")]
)
def test_start_prints_the_job_id(
    file: cli.RegistryFile,
    session: MagicMock,
    capsys: pytest.CaptureFixture[str],
    words: list[str],
    command: str,
) -> None:
    session.start_job.return_value = _job()

    assert _run(file, "start", "h", *words) == 0

    session.start_job.assert_awaited_once_with(command, cwd=None, env=None)
    assert capsys.readouterr().out == f"{'a' * 32}\n"


def test_start_needs_a_command(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(file, "start", "h") == cli.FAILURE
    assert capsys.readouterr().err == "diavlos-cli: start needs a command to run\n"


def test_jobs_lists_each_job(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    session.list_jobs.return_value = [_job(command="make\nmake test"), _job(JobStatus.LOST)]

    assert _run(file, "jobs", "h") == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split() for line in lines] == [
        ["JOB", "STATUS", "COMMAND"],
        ["a" * 32, "running", "make", "..."],
        ["a" * 32, "lost", "make"],
    ]

    assert _run(file, "jobs", "--json", "h") == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0] == {"id": "a" * 32, "status": "running", "command": "make\nmake test"}


def test_jobs_escapes_control_characters(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """The session can rewrite the command of a job, which must not control the terminal."""
    command = "\N{RIGHT-TO-LEFT OVERRIDE}é\x1b]0;title\x07\x1b[2K\x9b2K"
    session.list_jobs.return_value = [_job(command=command)]

    assert _run(file, "jobs", "h") == 0

    row = capsys.readouterr().out.splitlines()[1]
    assert row.endswith(r"é\x1b]0;title\x07\x1b[2K\x9b2K")
    assert row.isprintable()


def test_jobs_skips_removed_job(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    removed = _job()
    removed.status.side_effect = SessionExecutionError("no longer exist")
    session.list_jobs.return_value = [removed, _job(JobStatus.LOST)]

    assert _run(file, "jobs", "--json", "h") == 0
    assert [row["status"] for row in json.loads(capsys.readouterr().out)] == ["lost"]

    session.get_job.return_value = removed  # it still exists, so the error is another one
    assert _run(file, "jobs", "h") == cli.FAILURE


@pytest.mark.parametrize("options", [[], ["--follow"]])
def test_logs_copies_both_streams(
    file: cli.RegistryFile,
    session: MagicMock,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
) -> None:
    follows: list[bool] = []

    async def stream(*, follow: bool) -> AsyncGenerator[JobOutput]:
        follows.append(follow)
        yield JobOutput("stdout", "out")
        yield JobOutput("stderr", "err")

    job = _job()
    job.stream = stream
    session.get_job.return_value = job

    assert _run(file, "logs", *options, "h", "a" * 32) == 0

    assert capsys.readouterr() == ("out", "err")
    assert follows == [bool(options)]


def _numbered(count: int, end: str = "\n") -> str:
    return "\n".join(map(str, range(1, count + 1))) + end


@pytest.mark.parametrize(
    ("text", "limit", "printed"),
    [
        (_numbered(8), 8, _numbered(8)),
        (_numbered(8, end=""), 8, _numbered(8, end="")),
        (_numbered(9), 8, "1\n2\n[diavlos-cli: 1 lines left out; {}]\n4\n5\n6\n7\n8\n9\n"),
        (_numbered(9, end=""), 4, "1\n[diavlos-cli: 5 lines left out; {}]\n7\n8\n9"),
        (_numbered(3), 1, "[diavlos-cli: 2 lines left out; {}]\n3\n"),
        (_numbered(3), 0, "[diavlos-cli: 3 lines left out; {}]\n"),
        (_numbered(999), -1, _numbered(999)),
        ("", 0, ""),
        ("a\rb\x0cc\u2028d\n", 1, "a\rb\x0cc\u2028d\n"),
    ],
)
async def test_write_output_leaves_out_the_middle(
    capsys: pytest.CaptureFixture[str], text: str, limit: int, printed: str
) -> None:
    await cli.write_output(text, text, limit)

    assert capsys.readouterr() == (printed.format("without --max-lines, all are printed"),) * 2


async def test_a_slow_save_does_not_block_the_event_loop(
    capsys: pytest.CaptureFixture[str],
) -> None:
    release = threading.Event()

    def save(_name: str, _text: str) -> Path:
        assert release.wait(10)  # The event loop must run to end this.
        return Path("kept")

    printing = asyncio.create_task(cli.write_output(_numbered(3), "", 1, save))
    await asyncio.sleep(0.05)
    release.set()
    await printing

    assert capsys.readouterr().out == "[diavlos-cli: 2 lines left out; all are in kept]\n3\n"


def test_exec_keeps_the_whole_of_a_long_output(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    session.run.return_value = CommandResult("make", 3, _numbered(21), "err\n")

    assert _run(file, "exec", "--max-lines", "20", "h", "make") == 3

    out, err = capsys.readouterr()
    kept = file.path.with_name("sessions.json.output") / "h.stdout"
    assert f"\n5\n[diavlos-cli: 1 lines left out; all are in {kept}]\n7\n" in out
    assert err == "err\n"
    assert kept.read_text() == _numbered(21)
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert stat.S_IMODE(kept.parent.stat().st_mode) == 0o700
    assert list(kept.parent.iterdir()) == [kept]

    assert _run(file, "exec", "h", "make") == 3
    assert capsys.readouterr().out == _numbered(21)


def test_exec_prints_all_that_it_cannot_keep(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    session.run.return_value = CommandResult("make", 0, _numbered(99), "")
    file.path.parent.mkdir(parents=True)
    file.path.with_name("sessions.json.output").touch()  # in the place of the directory

    assert _run(file, "exec", "--max-lines", "20", "h", "make") == 0

    assert capsys.readouterr().out == _numbered(99)


@pytest.mark.parametrize("command", ["terminate", "reconcile"])
def test_the_end_of_a_session_deletes_its_output(
    file: cli.RegistryFile, hosts: dict[str | None, PerSessionTransport], command: str
) -> None:
    hosts[None] = _host()
    registry = file.read()
    _add(registry, "h")
    kept = file.save_output("h", "stdout", "text")
    other = file.save_output("other", "stderr", "text")

    assert _run(file, command, *(["h"] if command == "terminate" else [])) == 0

    assert not kept.exists()
    assert other.exists()


def test_logs_and_wait_limit_the_lines(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    async def stream(*, follow: bool) -> AsyncGenerator[JobOutput]:
        yield JobOutput("stdout", "1\n2\n3")
        yield JobOutput("stderr", "err")
        yield JobOutput("stdout", "3\n4\n5\n")

    job = _job()
    job.stream = stream
    job.wait.return_value = CommandResult("make", 3, "1\n2\n33\n4\n5\n", "err")
    session.get_job.return_value = job
    cut = "1\n[diavlos-cli: 1 lines left out; without --max-lines, all are printed]\n33\n4\n5\n"

    for command, status in (("logs", 0), ("wait", 3)):
        assert _run(file, command, "--max-lines", "4", "h", "a" * 32) == status
        assert capsys.readouterr() == (cut, "err")
    for options in ([], ["--max-lines", "-1"], ["--follow"]):
        assert _run(file, "logs", *options, "h", "a" * 32) == 0
        assert capsys.readouterr() == ("1\n2\n33\n4\n5\n", "err")


def test_logs_prints_what_it_read_before_an_error(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    async def stream(*, follow: bool) -> AsyncGenerator[JobOutput]:
        yield JobOutput("stdout", "out\n")
        msg = "gone"
        raise TransportError(msg)

    job = _job()
    job.stream = stream
    session.get_job.return_value = job

    assert _run(file, "logs", "--max-lines", "9", "h", "a" * 32) == cli.FAILURE
    assert capsys.readouterr() == ("out\n", "diavlos-cli: gone\n")


@pytest.mark.parametrize(
    "options", [["--max-lines", "-2"], ["--max-lines", "x"], ["--follow", "--max-lines", "3"]]
)
def test_a_wrong_line_limit_is_refused(file: cli.RegistryFile, options: list[str]) -> None:
    with pytest.raises(SystemExit):
        _run(file, "logs", *options, "h", "a" * 32)


def test_wait_exit_status(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    job = _job()
    job.wait.return_value = CommandResult("make", 3, "out", "err")
    session.get_job.return_value = job

    assert _run(file, "wait", "--timeout", "5", "h", "a" * 32) == 3

    job.wait.assert_awaited_once_with(pytest.approx(5, abs=0.5))
    assert capsys.readouterr() == ("out", "err")


@pytest.mark.parametrize(("command", "method"), [("cancel", "cancel"), ("remove-job", "remove")])
def test_a_job_is_cancelled_and_removed(
    file: cli.RegistryFile, session: MagicMock, command: str, method: str
) -> None:
    job = session.get_job.return_value = _job()

    assert _run(file, command, "h", "a" * 32) == 0

    getattr(job, method).assert_awaited_once_with()


def test_a_job_is_found_by_the_start_of_its_id(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    jobs = [_job(), _job(), _job()]
    for job, job_id in zip(jobs, ("abcd1" * 6 + "ab", "abcd2" * 6 + "ab", "ef" * 16), strict=True):
        job.id = job_id
    session.list_jobs.return_value = jobs

    assert _run(file, "cancel", "h", "abcd2") == 0
    jobs[1].cancel.assert_awaited_once_with()

    assert _run(file, "cancel", "h", "abcd") == cli.FAILURE
    assert capsys.readouterr().err == (
        f"diavlos-cli: Several jobs match 'abcd': {jobs[0].id}, {jobs[1].id}\n"
    )
    assert _run(file, "cancel", "h", "efe") == cli.FAILURE  # too short
    assert _run(file, "cancel", "h", "0000") == cli.FAILURE
    jobs[0].cancel.assert_not_awaited()
    jobs[2].cancel.assert_not_awaited()


def test_status_shows_the_jobs_and_forwards(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    _add(file.read(), "h", host="box")
    session.forwards = [ResolvedForward(ForwardSpec(session_port=80), 8080)]
    session.reverse_forwards = []
    session.list_jobs.return_value = [_job()]
    printed = (
        "handle: h\nname: diavlos-h\ntype: tmux\nhost: box\nstatus: active\n"
        f"JOB{' ' * 31}STATUS     COMMAND\n{'a' * 32}  running    make\n"
        f"TYPE     OPEN  LOCAL{' ' * 18}REMOTE\n"
        f"forward  no    127.0.0.1:8080{' ' * 9}127.0.0.1:80\n"
    )

    assert _run(file, "status", "h") == 0
    assert capsys.readouterr().out == printed

    assert _run(file, "status", "--json", "h") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["jobs"] == [{"id": "a" * 32, "status": "running", "command": "make"}]
    assert [row["local_port"] for row in report["forwards"]] == [8080]


def test_status_of_all_sessions(
    file: cli.RegistryFile, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It opens only what it can't change, and no session hides the others or its own name."""
    assert _run(file, "status") == 0
    assert capsys.readouterr().out == ""
    registry = file.read()
    for handle_id in ("ok", "broken", "forwards", "gone"):
        _add(registry, handle_id)
    _add(registry, "down", host="box")
    _add(registry, "new", state=SessionRecordState.CREATING)
    registry.update_session_data("forwards", {"forwards": [{"any": 1}]})

    async def session_status(_: Diavlos, handle_id: str) -> cli.SessionStatus:
        if handle_id == "down":
            msg = "no route"
            raise TransportError(msg)
        special = {"gone": cli.SessionStatus.ENDED, "new": cli.SessionStatus.INCOMPLETE}
        return special.get(handle_id, cli.SessionStatus.ACTIVE)

    session = _session_mock()
    session.forwards = session.reverse_forwards = []
    session.list_jobs.return_value = [_job()]
    ended = MagicMock(spec=cli.EndedSession)
    ended.list_jobs.return_value = [_job(JobStatus.FINISHED)]
    opened: list[str] = []

    async def get_session(_: Diavlos, handle_id: str) -> MagicMock:
        opened.append(handle_id)
        if handle_id == "broken":
            msg = "bad record"
            raise cli.SessionStateError(msg)
        return session

    monkeypatch.setattr(Diavlos, "session_status", session_status)
    monkeypatch.setattr(Diavlos, "get_session", get_session)
    monkeypatch.setattr(Diavlos, "get_ended_session", AsyncMock(return_value=ended))
    # The lock file must not be opened for several sessions, because closing it drops all locks.
    monkeypatch.setattr(cli.RegistryFile, "session", MagicMock(side_effect=AssertionError))

    assert _run(file, "status", "--json") == 0

    rows = {row["handle_id"]: row for row in json.loads(capsys.readouterr().out)}
    assert sorted(opened) == ["broken", "ok"]
    assert {key: (row["status"], row["error"]) for key, row in rows.items()} == {
        "ok": ("active", None),
        "broken": ("active", "bad record"),
        "forwards": ("active", None),
        "gone": ("ended", None),
        "down": ("unreachable", "no route"),
        "new": ("incomplete", None),
    }
    assert {key for key, row in rows.items() if row["jobs"]} == {"ok", "gone"}

    assert _run(file, "status") == 0

    printed = {text.split()[1]: text for text in capsys.readouterr().out.split("\n\n")}
    assert "jobs and forwards: run diavlos-cli status forwards" in printed["forwards"]
    assert "name: diavlos-down\n" in printed["down"]
    assert "host: box\nstatus: unreachable\nerror: no route" in printed["down"]
    assert printed["new"].endswith("status: incomplete\n")


async def test_for_each_finishes_every_call_before_it_fails() -> None:
    """The caller closes the session after an error, so no call may still use it."""
    finished: list[int] = []

    async def call(item: int) -> None:
        if item == 0:
            msg = "first"
            raise ValueError(msg)
        await asyncio.sleep(0.01)
        finished.append(item)

    with pytest.raises(ValueError, match="first"):
        await cli.for_each(call, range(3))

    assert finished == [1, 2]


def test_status_of_a_session_that_ended(
    file: cli.RegistryFile, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ended = MagicMock(spec=cli.EndedSession)
    ended.list_jobs.return_value = [_job(JobStatus.FINISHED)]
    opened = contextlib.nullcontext(ended)
    monkeypatch.setattr(cli, "open_jobs", AsyncMock(return_value=opened))
    _add(file.read(), "h")

    assert _run(file, "status", "h") == 0

    out = capsys.readouterr().out
    assert "status: ended\n" in out
    assert f"{'a' * 32}  finished   make\n" in out


@pytest.mark.parametrize("command", ["logs", "wait", "cancel", "remove-job"])
def test_an_unknown_job_is_an_error(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert _run(file, command, "h", "b" * 32) == cli.FAILURE
    assert capsys.readouterr().err == f"diavlos-cli: No job has the ID '{'b' * 32}'\n"


def test_push_and_pull_name_the_source_first(file: cli.RegistryFile, session: MagicMock) -> None:
    assert _run(file, "push", "h", "here", "/there") == 0
    assert _run(file, "pull", "h", "/there", "here") == 0

    session.push.assert_awaited_once_with("here", "/there")
    session.pull.assert_awaited_once_with("/there", "here")


def test_create_screen_takes_no_session_root_parent(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str]
) -> None:
    """Screen can't keep its files elsewhere, so the option is refused before anything runs."""
    with pytest.raises(SystemExit):
        _run(file, "create", "screen", "work", "/w", "--session-root-parent", "/data")

    assert "unrecognized arguments: --session-root-parent /data" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "http", ":80", "80:", "1:2:3", "0", "80:65536"])
def test_create_refuses_a_malformed_forward(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    with pytest.raises(SystemExit):
        _run(file, "create", "docker", "alpine", "--forward", value)

    assert "is not [LOCAL_PORT:]PORT" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("options", "base_path", "max_concurrency"),
    [([], None, None), (["--base-path", "data", "--max-concurrency", "1"], "data", 1)],
)
def test_push_manifest(
    file: cli.RegistryFile,
    session: MagicMock,
    options: list[str],
    base_path: str | None,
    max_concurrency: int | None,
) -> None:
    assert _run(file, "push-manifest", *options, "h", "m.json") == 0

    session.push_manifest.assert_awaited_once_with(
        "m.json", base_path, max_concurrency=max_concurrency
    )


def test_push_manifest_names_each_failed_copy(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    session.push_manifest.side_effect = BatchSyncError(
        "2 transfers failed",
        [SyncFailure(SyncMapping(name, "/d"), TransportError("no\x1b")) for name in ("a", "b\n")],
    )

    assert _run(file, "push-manifest", "h", "m.json") == cli.FAILURE

    assert capsys.readouterr().err.splitlines() == [
        "diavlos-cli: 2 transfers failed",
        r"  not copied: a to /d: no\x1b",
        r"  not copied: b\n to /d: no\x1b",
    ]


def test_failed_copy_is_an_error(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    session.pull.side_effect = TransportError("no such file")

    assert _run(file, "pull", "h", "/there", "here") == cli.FAILURE

    assert capsys.readouterr() == ("", "diavlos-cli: no such file\n")


def _caused(error: Exception, cause: Exception) -> Exception:
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            _caused(ForwardSetupError("not forwarded"), TransportError("in\x1b use")),
            "diavlos-cli: not forwarded\n  reason: in\\x1b use\n",
        ),
        (
            _caused(
                SessionSetupError("not created: not forwarded"),
                _caused(ForwardSetupError("not forwarded"), TransportError("in use")),
            ),
            "diavlos-cli: not created: not forwarded\n  reason: in use\n",
        ),
        (
            _caused(ForwardSetupError("bad gateway"), ForwardConfigurationError("bad gateway")),
            "diavlos-cli: bad gateway\n",
        ),
        (
            ForwardCleanupError(
                "not closed",
                [CleanupFailure("forward", "forward", "8080", TransportError("still runs"))],
            ),
            "diavlos-cli: not closed\n  not released: forward 8080: still runs\n",
        ),
    ],
)
def test_forward_error_names_its_reason(
    capsys: pytest.CaptureFixture[str], error: Exception, expected: str
) -> None:
    cli.report_error(error)

    assert capsys.readouterr().err == expected


@pytest.fixture
def changing(file: cli.RegistryFile, monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    """A session `h` whose resources change only while its lock is held."""
    session = _session_mock()

    async def get_session(self: Diavlos, handle_id: str) -> MagicMock:
        def save(*_arguments: Any) -> Any:
            self.registry.update_session_data(handle_id, {"workspace": "/changed"})
            return DEFAULT

        for change in (
            session.add_mounts,
            session.remove_mount,
            session.add_forwards,
            session.add_reverse_forwards,
            session.remove_forward,
            session.remove_reverse_forward,
        ):
            change.side_effect = save
        return session

    monkeypatch.setattr(Diavlos, "get_session", get_session)
    registry = file.read()
    _add(registry, "h")
    yield session
    assert file.read().get_record("h")["data"]["workspace"] == "/changed"


@pytest.mark.parametrize(
    ("options", "spec"),
    [
        ([], ForwardSpec(session_port=80)),
        (
            ["--local-port", "8080", "--target-host", "db"],
            ForwardSpec(session_port=80, caller_port=8080, target_host="db"),
        ),
    ],
)
def test_forward_prints_the_local_port(
    file: cli.RegistryFile,
    changing: MagicMock,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    spec: ForwardSpec,
) -> None:
    changing.add_forwards.return_value = [ResolvedForward(spec, 8080)]

    assert _run(file, "forward", *options, "h", "80") == 0

    changing.add_forwards.assert_awaited_once_with([spec])
    assert capsys.readouterr().out == "8080\n"


@pytest.mark.parametrize(
    ("options", "spec", "remote_host", "printed"),
    [
        ([], ReverseForwardSpec(caller_port=1883), "127.0.0.1", "127.0.0.1:4000"),
        (
            ["--remote-port", "4000", "--local-host", "broker"],
            ReverseForwardSpec(caller_port=1883, session_port=4000, target_host="broker"),
            "fd00::1",
            "[fd00::1]:4000",
        ),
    ],
)
def test_reverse_forward_prints_the_address(
    file: cli.RegistryFile,
    changing: MagicMock,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    spec: ReverseForwardSpec,
    remote_host: str,
    printed: str,
) -> None:
    changing.add_reverse_forwards.return_value = [
        ResolvedReverseForward(spec, 4000, session_host=remote_host)
    ]

    assert _run(file, "reverse-forward", *options, "h", "1883") == 0

    changing.add_reverse_forwards.assert_awaited_once_with([spec])
    assert capsys.readouterr().out == f"{printed}\n"


@pytest.mark.parametrize(
    ("command", "option"), [("forward", "--target-host"), ("reverse-forward", "--local-host")]
)
def test_an_invalid_address_is_an_error(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str], command: str, option: str
) -> None:
    with pytest.raises(SystemExit):
        _run(file, command, "h", "80", option, "db:5432")
    assert f"{option}: 'db:5432' is not the address" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["remove-forward", "remove-reverse-forward"])
def test_a_forward_is_removed(file: cli.RegistryFile, changing: MagicMock, command: str) -> None:
    assert _run(file, command, "h", "8080") == 0

    getattr(changing, command.replace("-", "_")).assert_awaited_once_with(8080)


@pytest.mark.parametrize("port", ["0", "65536", "http"])
def test_an_invalid_port_is_an_error(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str], port: str
) -> None:
    """The error names the option of the command line, not the field of the library."""
    with pytest.raises(SystemExit):
        _run(file, "forward", "h", "80", "--local-port", port)
    assert f"--local-port: '{port}' is not a port" in capsys.readouterr().err


def test_forwards_lists_both_directions(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    session.forwards = [
        # The tunnel to a container connects elsewhere than the port that was asked for.
        ResolvedForward(
            ForwardSpec(session_port=80), 8080, state=ResourceState.OWNED, connect_host="172.17.0.2"
        )
    ]
    session.reverse_forwards = [
        ResolvedReverseForward(
            ReverseForwardSpec(caller_port=1883), 4000, session_host="172.17.0.1"
        )
    ]

    assert _run(file, "forwards", "h") == 0
    assert [line.split() for line in capsys.readouterr().out.splitlines()] == [
        ["TYPE", "OPEN", "LOCAL", "REMOTE"],
        ["forward", "yes", "127.0.0.1:8080", "127.0.0.1:80"],
        ["reverse", "no", "127.0.0.1:1883", "172.17.0.1:4000"],
    ]

    assert _run(file, "forwards", "--json", "h") == 0
    assert json.loads(capsys.readouterr().out)[1] == {
        "type": "reverse",
        "local_host": "127.0.0.1",
        "local_port": 1883,
        "remote_host": "172.17.0.1",
        "remote_port": 4000,
        "open": False,
    }


def test_help_names_the_agent_guide(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An agent that has only the installed package finds the guide through it."""
    monkeypatch.setenv("COLUMNS", "50")

    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--help"])

    assert cli.AGENT_GUIDE in capsys.readouterr().out
    path = cli.AGENT_GUIDE.partition("/blob/main/")[2]
    assert (Path(__file__).parents[2] / path).is_file()


@pytest.mark.parametrize("page", ["README.md", "llms.txt"])
def test_links_name_files_that_exist(page: str) -> None:
    """These pages use full addresses, which no other check compares with the repository."""
    root = Path(__file__).parents[2]
    text = (root / page).read_text(encoding="utf-8")
    paths = re.findall(r"github\.com/ipapadop/diavlos/blob/main/([^\s)#]+)", text)

    assert paths
    assert [path for path in paths if not (root / path).is_file()] == []
    assert re.findall(r"\]\((?!https:)[^)]*\)", text) == []


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--source-host", "me@here"], "need each other"),
        (["--late-mount-root", "/mnt"], "need each other"),
        (["--late-mount-root", "/mnt", "--source-port", "22"], "need --source-host"),
        (["--source-port", "22"], "need --source-host"),
        (["--source-port", "0"], "need --source-host"),
        (
            ["--late-mount-root", "/mnt", "--source-host", "me@here", "--source-port", "0"],
            "port must be between 1",
        ),
        (["--cpus", "0"], "cpus must be more than zero"),
    ],
)
def test_create_docker_refuses_options(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    message: str,
) -> None:
    hosts[None] = _host()

    assert _run(file, "create", "docker", "alpine", *options) == cli.FAILURE

    assert message in capsys.readouterr().err
    assert _handles(file) == []


@pytest.mark.parametrize("value", ["NAME", "=value"])
def test_env_needs_a_name_and_value(
    file: cli.RegistryFile, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    with pytest.raises(SystemExit, match="2"):
        _run(file, "exec", "--env", value, "h", "true")

    assert "is not NAME=VALUE" in capsys.readouterr().err


def test_list_shows_what_create_stored(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Data of another application, or none, is no reason for `list` to fail."""
    hosts[None] = _host("a", "b", "c")

    async def create_session(self: Diavlos, _kind: SessionType, **options: Any) -> MagicMock:
        _add(self.registry, "a")
        self.registry.set_user_data("a", options["user_data"])
        session = MagicMock(handle_id="a")
        session.__enter__.return_value = session
        return session

    monkeypatch.setattr(Diavlos, "create_session", create_session)
    assert _run(file, "create", "tmux", "work", "/w", "--label", "mine\x1b[2K") == 0
    registry = file.read()
    _add(registry, "b")
    _add(registry, "c")
    registry.set_user_data("c", {"label": 3, "other": True})
    capsys.readouterr()

    assert _run(file, "list", "--json") == 0
    first, *others = json.loads(capsys.readouterr().out)
    assert first["label"] == "mine\x1b[2K"
    age = datetime.now(UTC) - datetime.fromisoformat(first["created_at"])
    assert timedelta() <= age < timedelta(minutes=5)
    assert [(row["created_at"], row["label"]) for row in others] == [(None, None)] * 2

    assert _run(file, "list") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].endswith(r"mine\x1b[2K")
    assert lines[2].split() == ["b", "diavlos-b", "tmux", "active", "-", "local", "-"]


@pytest.mark.parametrize("source", ["pipe", "file"])
def test_exec_refuses_ready_stdin_without_starting_or_consuming_it(
    file: cli.RegistryFile,
    session: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    source: str,
) -> None:
    session.run.return_value = CommandResult("cat > keep", 0, "", "")
    if source == "pipe":
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"new")
        os.close(write_fd)
        stream = os.fdopen(read_fd)
    else:
        path = tmp_path / "input"
        path.write_text("new")
        stream = path.open()
    with stream:
        monkeypatch.setattr(sys, "stdin", stream)
        assert _run(file, "exec", "h", "cat > keep") == cli.FAILURE
        assert stream.read() == "new"

    error = capsys.readouterr().err
    assert "standard input" in error
    assert "push" in error
    session.run.assert_not_awaited()


@pytest.mark.parametrize(
    "source", ["empty-pipe", "open-pipe", "empty-file", "at-eof", "closed", "devnull", "tty"]
)
def test_exec_accepts_empty_or_closed_stdin(
    file: cli.RegistryFile,
    session: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    source: str,
) -> None:
    session.run.return_value = CommandResult("true", 0, "", "")
    with contextlib.ExitStack() as stack:
        if source in {"empty-pipe", "open-pipe"}:
            read_fd, write_fd = os.pipe()
            stream = stack.enter_context(os.fdopen(read_fd))
            if source == "empty-pipe":
                os.close(write_fd)
            else:
                stack.callback(os.close, write_fd)
        elif source in {"empty-file", "at-eof"}:
            path = tmp_path / "empty"
            path.write_text("already read" if source == "at-eof" else "")
            stream = stack.enter_context(path.open())
            stream.read()
        elif source == "tty":
            try:
                master, slave = pty.openpty()
            except OSError:
                pytest.skip("no pseudo-terminal available")
            stack.callback(os.close, master)
            stream = stack.enter_context(os.fdopen(slave))
        else:
            stream = stack.enter_context(Path(os.devnull).open())
            if source == "closed":
                stream.close()
        monkeypatch.setattr(sys, "stdin", stream)
        assert _run(file, "exec", "h", "true") == 0
    session.run.assert_awaited_once()
    error = capsys.readouterr().err
    if source == "open-pipe":
        assert "standard input" in error
        assert "push" in error
    else:
        assert error == ""


def test_exec_warns_when_input_pending_count_is_unavailable(
    file: cli.RegistryFile,
    session: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    session.run.return_value = CommandResult("true", 0, "", "")
    with os.fdopen(read_fd) as stream:
        monkeypatch.setattr(sys, "stdin", stream)
        monkeypatch.setattr(fcntl, "ioctl", MagicMock(side_effect=OSError("unsupported")))
        assert _run(file, "exec", "h", "true") == 0
    session.run.assert_awaited_once()
    assert "standard input" in capsys.readouterr().err


def test_exec_and_start_pass_the_scope(file: cli.RegistryFile, session: MagicMock) -> None:
    session.run.return_value = CommandResult("true", 0, "", "")
    session.start_job.return_value = _job()
    scope = {"cwd": "/w", "env": {"A": "x y"}}

    for command in ("exec", "start"):
        assert _run(file, command, "--cwd", "/w", "--env", "A=x y", "h", "true") == 0

    session.run.assert_awaited_once_with("true", timeout=None, **scope)
    session.start_job.assert_awaited_once_with("true", **scope)


@pytest.mark.parametrize("error_type", [SessionTimeoutError, SessionExecutionError])
def test_exec_failure_prints_partial_output(
    file: cli.RegistryFile,
    session: MagicMock,
    capsys: pytest.CaptureFixture[str],
    error_type: type[SessionTimeoutError | SessionExecutionError],
) -> None:
    session.run.side_effect = error_type("no result", stdout="out", stderr="err")

    assert _run(file, "exec", "--timeout", "1", "h", "true") == cli.FAILURE

    assert capsys.readouterr() == ("out", "err\ndiavlos-cli: no result\n")


@pytest.mark.parametrize(
    "arguments",
    [
        ["exec", "h", "true"],
        ["pull", "h", "/a", "b"],
        ["forward", "h", "80"],
        ["jobs", "h"],
        ["status", "h"],
    ],
)
def test_an_ended_session_is_kept(
    file: cli.RegistryFile,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    """Only `terminate` and `reconcile` release it, also if it left no jobs."""
    monkeypatch.setattr(Diavlos, "session_status", AsyncMock(return_value=cli.SessionStatus.ENDED))
    monkeypatch.setattr(Diavlos, "get_session", AsyncMock(return_value=None))
    monkeypatch.setattr(Diavlos, "get_ended_session", AsyncMock(return_value=None))
    _add(file.read(), "h")

    assert _run(file, *arguments) == cli.FAILURE

    assert capsys.readouterr().err == (
        "diavlos-cli: Session 'h' no longer runs; release it with: diavlos-cli terminate h\n"
    )
    assert _handles(file) == ["h"]


@pytest.mark.parametrize("command", ["capture", "jobs"])
def test_an_unusable_record_does_not_suggest_a_release(
    file: cli.RegistryFile,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """The session can still run."""
    monkeypatch.setattr(Diavlos, "get_session", AsyncMock(return_value=None))
    monkeypatch.setattr(
        Diavlos, "session_status", AsyncMock(return_value=cli.SessionStatus.UNUSABLE)
    )
    _add(file.read(), "h")

    assert _run(file, command, "h") == cli.FAILURE

    assert capsys.readouterr().err == "diavlos-cli: The record of session 'h' can't be used\n"


def test_interrupt_and_capture(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    session.capture_output.return_value = "screen\n"

    assert _run(file, "interrupt", "--timeout", "3", "h") == 0
    assert _run(file, "capture", "--lines", "5", "h") == 0

    session.interrupt.assert_awaited_once_with(timeout=pytest.approx(3, abs=0.5))
    session.capture_output.assert_awaited_once_with(lines=5)
    assert capsys.readouterr().out == "screen\n"


def test_mount_commands(
    file: cli.RegistryFile,
    changing: MagicMock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = MountSpec(str(Path.cwd() / "src"), "/w/src", MountAccess.READ_WRITE)
    changing.mounts = [ResolvedMount(spec, spec.target_path)]

    options = ["--read-write", "--source-host", "me@here"]
    assert _run(file, "mount", *options, "h", "src", "/w/src") == 0
    assert _run(file, "mount", "h", "/other", "/w/other") == 0
    assert _run(file, "remove-mount", "h", "/w/src") == 0

    assert changing.add_mounts.await_args_list == [
        call([spec], SSHFSConfig("me@here")),
        call([MountSpec("/other", "/w/other")], None),
    ]
    changing.remove_mount.assert_awaited_once_with("/w/src")

    assert _run(file, "mounts", "h") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].split() == ["rw", spec.source_path, "/w/src"]
    assert _run(file, "mounts", "--json", "h") == 0
    assert json.loads(capsys.readouterr().out) == [spec.to_dict()]


@pytest.mark.parametrize("command", ["list", "jobs h"])
def test_closed_output_is_quiet(file: cli.RegistryFile, command: str) -> None:
    """A reader such as `head` that has seen enough is not an error."""
    script = (
        "import sys; from diavlos import cli\n"
        "async def write(*_): print('x' * 200_000); return 0\n"
        "cli.list_sessions = cli.list_jobs = write\n"
        "sys.exit(cli.main(sys.argv[1:]))"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, "--registry", str(file.path), *command.split()],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdout is not None
        process.stdout.close()
        assert process.stderr is not None
        assert process.stderr.read() == b""
    assert process.returncode == cli.BROKEN_PIPE


def test_other_broken_pipe_is_reported(
    file: cli.RegistryFile, session: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lost connection to a host must not pass for a reader that had enough."""
    session.interrupt.side_effect = BrokenPipeError(32, "Broken pipe")

    assert _run(file, "interrupt", "h") == cli.FAILURE

    assert "Broken pipe" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"newfield": 1}, "must have exactly"),
        ({"type": "later"}, "has unknown type 'later'"),
        ({"schema_version": 99}, "has unsupported schema_version"),
    ],
)
def test_an_unreadable_record_affects_only_its_own_session(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
    change: dict[str, Any],
    reason: str,
) -> None:
    hosts[None] = _host("healthy", "unread")
    for handle_id in ("healthy", "unread"):
        _add(file.read(), handle_id)
    record = _change_record(file, "unread", change)

    assert _run(file, "list", "--json") == 0
    rows = {row["handle_id"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows["healthy"]["status"] == "active"
    assert rows["unread"]["status"] == "unusable"
    assert reason in rows["unread"]["error"]
    assert _run(file, "status", "--json") == 0
    assert {row["handle_id"]: row["status"] for row in json.loads(capsys.readouterr().out)} == {
        "healthy": "active",
        "unread": "unusable",
    }
    assert _run(file, "list") == 0
    printed = capsys.readouterr()
    assert re.search(r"^unread +- +- +unusable +- +- +-$", printed.out, re.MULTILINE)
    assert reason in printed.err
    assert _run(file, "status") == 0
    assert reason in capsys.readouterr().out

    # The start of the handle finds it too, so that the error names the cause.
    for arguments in (["exec", "unre", "true"], ["terminate", "unread"], ["inspect", "unread"]):
        assert _run(file, *arguments) == cli.FAILURE
        error = capsys.readouterr().err
        assert error.startswith("diavlos-cli: Can't read the record: session 'unread' ")
        assert reason in error

    assert _run(file, "reconcile", "--incomplete") == 0
    assert "unread: unusable, kept\n" in capsys.readouterr().out
    assert _run(file, "terminate", "healthy") == 0
    assert json.loads(file.path.read_text())["sessions"] == {"unread": record}


@pytest.mark.parametrize("names", [[{"terminal": "diavlos-bbbb"}], {"diavlos-bbbb": {}}])
def test_the_name_of_an_unreadable_record_is_not_guessed(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
    names: object,
) -> None:
    hosts[None] = _host("aaaa", "bbbb")
    for handle_id in ("aaaa", "bbbb"):
        _add(file.read(), handle_id)
    later = _change_record(file, "later", {"schema_version": 99, "names": names})

    assert _run(file, "terminate", "diavlos-bbbb") == cli.FAILURE
    assert "Several sessions match 'diavlos-bbbb'" in capsys.readouterr().err
    assert _run(file, "terminate", "diavlos-aaaa") == 0
    assert _run(file, "terminate", "bbbb") == 0
    capsys.readouterr()
    assert _run(file, "terminate", "diavlos-bbbb") == cli.FAILURE
    assert "Can't read the record: session 'later'" in capsys.readouterr().err
    assert json.loads(file.path.read_text())["sessions"] == {"later": later}


def test_the_handle_of_an_unreadable_record_is_escaped(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
) -> None:
    hosts[None] = _host("h")
    _add(file.read(), "h")
    _change_record(file, "x\x1b[2J\ny\ud800", {})

    for arguments in (["list"], ["status"], ["reconcile", "--dry-run"]):
        assert _run(file, *arguments) == 0
        printed = capsys.readouterr()
        assert r"x\x1b[2J\ny\ud800" in printed.out
        assert "\x1b" not in printed.out + printed.err
        assert "\ud800" not in printed.out + printed.err


def _main_process(
    file: cli.RegistryFile, body: str, *, redirect: str = "", **environment: str
) -> subprocess.CompletedProcess[str]:
    """Run `list` with another body, in a process whose output has a buffer."""
    script = (
        "import sys; from diavlos import cli\n"
        f"async def command(*_):\n    {body}\n"
        "cli.list_sessions = command\n"
        "sys.exit(cli.main(sys.argv[1:]))"
    )
    inherited = {key: value for key, value in os.environ.items() if key != "PYTHONUNBUFFERED"}
    command = shlex.join([sys.executable, "-c", script, "--registry", str(file.path), "list"])
    return subprocess.run(
        ["bash", "-c", f"{command} {redirect}"],
        capture_output=True,
        text=True,
        check=False,
        env=inherited | environment,
    )


def test_failure_after_the_reader_is_gone(file: cli.RegistryFile) -> None:
    done = _main_process(
        file,
        "import time; print('x'); time.sleep(0.5); raise ValueError('late')",
        redirect="| true; exit ${PIPESTATUS[0]}",
    )

    assert (done.returncode, done.stderr) == (cli.BROKEN_PIPE, "diavlos-cli: late\n")


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="/dev/full missing")
def test_full_output_is_reported_once(file: cli.RegistryFile) -> None:
    done = _main_process(file, "print('x'); return 0", redirect="> /dev/full")

    assert done.returncode == cli.FAILURE
    assert len(done.stderr.splitlines()) == 1


def test_closed_standard_output(file: cli.RegistryFile) -> None:
    """A command that took effect must not fail because nobody wants its output."""
    done = _main_process(file, "print('x'); return 0", redirect=">&-")

    assert (done.returncode, done.stderr) == (0, "")


def test_output_that_the_locale_cannot_print(file: cli.RegistryFile) -> None:
    done = _main_process(file, "print('h\\u00e9'); return 0", PYTHONIOENCODING="ascii")

    assert (done.returncode, done.stdout) == (0, "h\\xe9\n")


def test_unknown_home_directory(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--registry", "~no-such-user/sessions.json", "list"]) == cli.FAILURE

    assert "--registry" in capsys.readouterr().err


def test_terminate_unrecorded_deletes_the_output(
    file: cli.RegistryFile, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The output is in files of its own, which can outlive the registry."""
    kept = file.save_output("lost", "stdout", "private")
    ended = UnrecordedSession("lost", "tmux", "n", RuntimeStatus.PRESENT, "/tmp/root")
    monkeypatch.setattr(Diavlos, "terminate_unrecorded_session", AsyncMock(return_value=ended))

    assert _run(file, "terminate", "--unrecorded", "lost") == 0

    assert not kept.exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["create", "tmux", "name", ""],
        ["create", "screen", "name", ""],
        ["create", "dtach", ""],
        ["mount", "--source-host", "me@here", "h", "", "/w/src"],
    ],
)
def test_empty_path_is_refused(
    file: cli.RegistryFile,
    hosts: dict[str | None, PerSessionTransport],
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    """An unset variable must not stand for the current directory."""
    hosts[None] = _host()

    assert _run(file, *arguments) == cli.FAILURE

    assert "must not be empty" in capsys.readouterr().err
    assert _handles(file) == []
