# SPDX-License-Identifier: Apache-2.0
"""Tests that Diavlos acts only on a tmux session tagged with the record's handle.

The caller chooses the tmux session name, so after a Diavlos session ends, the user or
another record can have a session of the same name. Without the tag check, Diavlos would
probe that session as alive, send it keys, capture its output, and kill it. The user can also
rename the session of a record, so the tag alone must find it. The rendered
commands run under `sh` against a fake tmux that keeps its sessions in a JSON file, so the
tests exercise the shell logic end to end.
"""

import json
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from diavlos import Diavlos, TmuxSession
from diavlos.diavlos import SessionStatus
from diavlos.exceptions import (
    SessionCleanupError,
    SessionExecutionError,
    SessionSetupError,
    TransportError,
)
from diavlos.registry import SessionRegistry
from diavlos.runtime import RuntimeStatus
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.session import SessionFactory
from diavlos.session_root import session_root_path
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport

_FAKE_TMUX = """\
import json, os, sys
state_path = os.environ["FAKE_TMUX_STATE"]
with open(state_path) as handle:
    state = json.load(handle)
sessions = state["sessions"]

def save():
    with open(state_path, "w") as handle:
        json.dump(state, handle)

def by_target(target):
    if target.startswith("="):
        name = target[1:].removesuffix(":")
        return name if name in sessions else None
    for name, session in sessions.items():
        if target.removesuffix(":") in (session["id"], session["pane"]):
            return name
    return None

def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)

commands, current = [], []
for word in sys.argv[1:]:
    if word == ";":
        commands.append(current)
        current = []
    else:
        current.append(word)
commands.append(current)
for argv in commands:
    if argv == ["-V"]:
        print(state["version"])
        continue
    if argv[0] == "-u":
        argv = argv[1:]
    verb, args = argv[0], argv[1:]
    target = args[args.index("-t") + 1] if "-t" in args else None
    if verb == "new-session":
        name = args[args.index("-s") + 1]
        if name in sessions:
            fail("duplicate session: " + name)
        number = str(state["next_id"])
        sessions[name] = {"id": "$" + number, "pane": "%" + number, "tag": "", "pane_tag": ""}
        state["next_id"] += 1
        save()
        if "-P" in args:
            print(sessions[name]["pane"])
        continue
    if verb == "list-panes" and "-a" in args:
        for session in sessions.values():
            print(session["pane"], "0")
        continue
    if verb == "list-sessions":
        if not sessions:
            fail("no server running")
        for session in sessions.values():
            print(session["id"], session["tag"])
        continue
    name = by_target(target)
    if name is None:
        fail("can't find session: " + target)
    if verb == "has-session":
        continue
    session = sessions[name]
    if verb == "set-option":
        option, value = args[-2:]
        session[{"@diavlos-handle": "tag", "@diavlos-pane": "pane_tag"}[option]] = value
        save()
    elif verb == "display-message":
        print(
            args[-1]
            .replace("#{session_id}", session["id"])
            .replace("#{session_name}", name)
            .replace("#{@diavlos-handle}", session["tag"])
        )
    elif verb == "show-options":
        print(session["pane_tag"])
    elif verb == "list-panes" and "pane_id" in args[-1]:
        print(session["pane_tag"], session["pane"], "0")
    else:
        state["acted"].append([verb, session["id"]])
        if verb == "kill-session":
            del sessions[name]
        save()
"""


class FakeTmuxHost(LocalTransport):
    """Runs commands under `sh` against a fake tmux."""

    def __init__(self, tmp_path: Path, version: str) -> None:
        self.state_path = tmp_path / "tmux.json"
        self.state_path.write_text(
            json.dumps({"sessions": {}, "next_id": 0, "acted": [], "version": version})
        )
        self.tmux_path = tmp_path / "tmux"
        self.tmux_path.write_text(f"#!{sys.executable}\n{_FAKE_TMUX}")
        self.tmux_path.chmod(0o755)

    @property
    def state(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text())

    async def add_session(self, name: str, tag: str = "") -> str:
        """Start a session the way a user, or another Diavlos record, would."""
        tmux = shlex.quote(str(self.tmux_path))
        await self.run(f"{tmux} new-session -d -s {shlex.quote(name)}")
        if tag:
            pane = self.state["sessions"][name]["pane"]
            await self.run(f"{tmux} set-option -t ={shlex.quote(name)}: @diavlos-pane {pane}")
            await self.run(f"{tmux} set-option -t ={shlex.quote(name)}: @diavlos-handle {tag}")
        return self.state["sessions"][name]["id"]

    @property
    def acted(self) -> list[list[str]]:
        return self.state["acted"]


@pytest.fixture
def make_host(
    tmp_path: Path, local_session_root: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], FakeTmuxHost]:
    def make(version: str = "tmux 3.6") -> FakeTmuxHost:
        fake = FakeTmuxHost(tmp_path, version)
        monkeypatch.setenv("FAKE_TMUX_STATE", str(fake.state_path))
        monkeypatch.setattr(TmuxRuntime, "executable", str(fake.tmux_path))
        return fake

    return make


@pytest.fixture
def host(make_host: Callable[[str], FakeTmuxHost]) -> FakeTmuxHost:
    return make_host("tmux 3.6")


def _record(registry: SessionRegistry, handle_id: str) -> dict[str, Any]:
    data: dict[str, Any] = {
        "handle_id": handle_id,
        "host": None,
        "session_name": "work",
        "workspace": "/w",
        "runtime": {"session_name": "work", "state": "owned"},
        "session_root": {"path": str(session_root_path(handle_id)), "state": "planned"},
    }
    registry.set_session(handle_id, data, SessionType.TMUX)
    return data


async def _rebuilt(host: FakeTmuxHost, registry: SessionRegistry, handle_id: str) -> TmuxSession:
    record = registry.get_session(handle_id)
    assert record is not None
    session = await SessionFactory().rebuild(record["type"], record["data"], host, registry)
    assert isinstance(session, TmuxSession)
    return session


@pytest.mark.parametrize("other_tag", ["", "other-handle"], ids=["untagged", "other-handle"])
async def test_same_name_is_never_touched(host: FakeTmuxHost, other_tag: str) -> None:
    """The record's own session is gone; a user's or another record's has its name."""
    registry = SessionRegistry()
    _record(registry, "mine")
    session = await _rebuilt(host, registry, "mine")
    await host.add_session("work", tag=other_tag)

    assert await session.runtime_status() is RuntimeStatus.ABSENT
    diavlos = Diavlos(host, SessionFactory(), registry)
    assert await diavlos.session_status("mine") is SessionStatus.VANISHED
    with pytest.raises(SessionExecutionError, match="ended"):
        await session.run_cmd("true")
    with pytest.raises(SessionExecutionError, match="ended"):
        await session.exec_cmd("true", timeout=1)
    with pytest.raises(SessionExecutionError, match="ended"):
        await session.start_job("true")
    with pytest.raises(SessionExecutionError, match="ended"):
        await session.interrupt(timeout=1)
    with pytest.raises(TransportError):
        await session.capture_output()
    with pytest.raises(TransportError):
        await session.interactive_shell()
    await session.terminate()

    assert host.acted == []
    assert "work" in host.state["sessions"]
    assert registry.get_session("mine") is None


async def test_release_only_the_record(host: FakeTmuxHost) -> None:
    registry = SessionRegistry()
    _record(registry, "mine")
    await host.add_session("work")
    diavlos = Diavlos(host, SessionFactory(), registry)

    assert await diavlos.get_session("mine") is None
    assert registry.get_session("mine") is not None

    await diavlos.reconcile()

    assert registry.get_session("mine") is None
    assert host.acted == []
    assert "work" in host.state["sessions"]


async def test_tagged_session_is_reached_by_id(host: FakeTmuxHost) -> None:
    registry = SessionRegistry()
    _record(registry, "mine")
    session_id = await host.add_session("work", tag="mine")
    session = await _rebuilt(host, registry, "mine")

    assert await session.runtime_status() is RuntimeStatus.PRESENT
    await session.capture_output()
    await session.terminate()

    assert host.acted == [
        ["capture-pane", session_id],
        ["list-panes", session_id],
        ["kill-session", session_id],
    ]


async def test_renamed_session_is_reached(host: FakeTmuxHost) -> None:
    """The record keeps the old name, which a session of the user has by now."""
    registry = SessionRegistry()
    _record(registry, "mine")
    await host.add_session("work")
    session_id = await host.add_session("renamed", tag="mine")
    diavlos = Diavlos(host, SessionFactory(), registry)

    assert await diavlos.session_status("mine") is SessionStatus.ACTIVE
    assert (await diavlos.reconcile()).active == ["mine"]
    assert host.acted == []
    await diavlos.terminate_session("mine")

    assert host.acted == [["list-panes", session_id], ["kill-session", session_id]]
    assert list(host.state["sessions"]) == ["work"]


async def test_several_sessions_with_the_tag(host: FakeTmuxHost) -> None:
    """Nothing tells which one belongs to the record, so none is ended and the record stays."""
    registry = SessionRegistry()
    _record(registry, "mine")
    await host.add_session("work", tag="mine")
    await host.add_session("other", tag="mine")
    session = await _rebuilt(host, registry, "mine")

    with pytest.raises(TransportError, match="several tmux sessions have the handle mine"):
        await session.runtime_status()
    with pytest.raises(SessionCleanupError):
        await session.terminate()

    assert host.acted == []
    assert registry.get_session("mine") is not None


async def test_missing_record_needs_tag(host: FakeTmuxHost) -> None:
    """Without a record, terminate releases from the session's own data, tag included."""
    session = TmuxSession(
        host,
        handle_id="mine",
        host=None,
        session_name="work",
        workspace="/w",
        registry=SessionRegistry(),
    )
    await host.add_session("work")

    await session.terminate()

    assert host.acted == []


@pytest.mark.parametrize("version", ["tmux 2.0", "tmux 1.8"])
async def test_old_tmux_is_refused(make_host: Callable[[str], FakeTmuxHost], version: str) -> None:
    host = make_host(version)
    registry = SessionRegistry()

    with pytest.raises(SessionSetupError, match=r"tmux 2\.1 or later"):
        await TmuxSession.create(host, registry, session_name="work", workspace="/")

    assert host.state["sessions"] == {}
    assert registry.list_sessions(include_incomplete=True) == []


@pytest.mark.parametrize("version", ["tmux 2.1", "tmux 3.3a", "tmux next-3.7", "tmux master"])
async def test_new_tmux_is_accepted(make_host: Callable[[str], FakeTmuxHost], version: str) -> None:
    host = make_host(version)

    session = await TmuxSession.create(host, SessionRegistry(), session_name="work", workspace="/")

    assert host.state["sessions"]["work"]["tag"] == session.handle_id
    assert await session.runtime_status() is RuntimeStatus.PRESENT
