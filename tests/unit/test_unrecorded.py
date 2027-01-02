# SPDX-License-Identifier: Apache-2.0
"""Sessions that no record names, found by real shells in a directory of the test."""

import json
import socket
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from diavlos import (
    Diavlos,
    RegistryDataError,
    RuntimeStatus,
    SessionCleanupError,
    SessionFactory,
    SessionRegistry,
    SessionSetupError,
    SessionStateError,
    SessionType,
    TransportError,
    cli,
    unrecorded,
)
from diavlos.runtime import docker as docker_runtime
from diavlos.runtime import tmux as tmux_runtime
from diavlos.runtime.docker import DockerRuntime
from diavlos.runtime.runtime import MarkedRuntime
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.tools import ToolStatus
from diavlos.transport import LocalTransport
from tests.unit.fakes import SHELLS, ShellTransport, tmux_data

Marked = dict[str, list[MarkedRuntime] | SessionSetupError]


@pytest.fixture
def parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stand in for `/tmp`."""
    monkeypatch.setattr(unrecorded, "SESSION_ROOT_PARENT", str(tmp_path))
    return tmp_path


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> Marked:
    """What each backend finds, by its type."""
    found: Marked = {SessionType.TMUX: [], SessionType.DOCKER: []}

    def finder(session_type: str) -> Any:
        async def find_marked(*_: object) -> list[MarkedRuntime]:
            result = found[session_type]
            if isinstance(result, Exception):
                raise result
            return result

        return find_marked

    monkeypatch.setattr(TmuxRuntime, "find_marked", finder(SessionType.TMUX))
    monkeypatch.setattr(DockerRuntime, "find_marked", finder(SessionType.DOCKER))
    return found


@pytest.fixture
def released(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The records that the backends are asked to release."""
    records: list[dict[str, Any]] = []

    async def cleanup(_handle: str, record: dict[str, Any], *_: object, **__: object) -> None:
        records.append(json.loads(json.dumps(record)))

    async def status(*_: object) -> RuntimeStatus:
        return RuntimeStatus.PRESENT

    monkeypatch.setattr(SessionFactory, "cleanup", staticmethod(cleanup))
    monkeypatch.setattr(SessionFactory, "runtime_status", status)
    return records


def _root(parent: Path, handle_id: str, *directories: str) -> Path:
    root = parent / f"diavlos-session-{handle_id}"
    root.mkdir(mode=0o700)
    for directory in directories:
        (root / directory).mkdir(parents=True)
    return root


def _tmux(handle_id: str, name: str = "work", problem: str | None = None) -> MarkedRuntime:
    return MarkedRuntime(handle_id, name, {"session_name": name, "workspace": ""}, problem)


def _diavlos(registry: SessionRegistry | None = None) -> Diavlos:
    return Diavlos(LocalTransport(), SessionFactory(), registry)


@pytest.mark.parametrize("shell", SHELLS)
async def test_roots_are_listed_in_every_shell(parent: Path, shell: str) -> None:
    _root(parent, "plain", "jobs")
    _root(parent, "d", "dtach")
    (parent / "diavlos-session-link").symlink_to(parent / "diavlos-session-plain")
    (parent / "diavlos-session-bad name").mkdir()
    (parent / "diavlos-session-file").touch()
    other = parent / "with space"
    other.mkdir()
    _root(other, "o", "screen")

    command = unrecorded._roots_command([str(parent), str(other), str(parent / "absent")])
    found = unrecorded._read_roots(await ShellTransport(shell).run(command))

    assert {root.handle_id: root.kinds for root in found} == {
        "plain": set(),
        "d": {"dtach"},
        "o": {"screen"},
    }


@pytest.mark.usefixtures("released")
async def test_finds_each_kind_and_leaves_out_the_recorded(parent: Path, marked: Marked) -> None:
    marked[SessionType.TMUX] = [_tmux("t"), _tmux("known"), _tmux("../evil")]
    marked[SessionType.DOCKER] = SessionSetupError("no daemon")
    root = _root(parent, "t", "jobs")
    _root(parent, "d", "dtach")
    _root(parent, "left")
    _root(parent, "known")
    registry = SessionRegistry()
    registry.set_session("known", tmux_data("known"), SessionType.TMUX)

    report = await _diavlos(registry).find_unrecorded_sessions()

    found = {
        item.handle_id: (item.session_type, item.name, item.status) for item in report.sessions
    }
    assert found == {
        "t": ("tmux", "work", RuntimeStatus.PRESENT),
        "d": ("dtach", None, RuntimeStatus.PRESENT),
        "left": (None, None, None),
    }
    assert {item.session_root for item in report.sessions if item.handle_id == "t"} == {str(root)}
    assert report.not_searched == {"docker": "no daemon"}


async def test_terminate_releases_the_runtime_and_then_the_root(
    parent: Path, released: list[dict[str, Any]], marked: Marked
) -> None:
    marked[SessionType.TMUX] = [_tmux("t"), _tmux("other")]
    root = _root(parent, "t", "jobs/1", "exec", "mounts/late/gone")
    other = _root(parent, "other")

    session = await _diavlos().terminate_unrecorded_session("t")

    assert session.session_root == str(root)
    assert not root.exists()
    assert other.exists()
    assert [(record["type"], record["data"]["session_name"]) for record in released] == [
        ("tmux", "work")
    ]
    # The release of the runtime must leave the root, in which something can be mounted.
    assert released[0]["data"]["session_root"] == {"path": str(root), "state": "released"}


async def test_terminate_keeps_a_root_with_a_mount(
    parent: Path, marked: Marked, released: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    marked[SessionType.TMUX] = [_tmux("t")]
    root = _root(parent, "t", "jobs", "mounts/x")
    table = f"printf '%s\\n' 'src {root}/mounts/x fuse rw 0 0'"
    monkeypatch.setattr(unrecorded, "proc_or", lambda *_: table)

    with pytest.raises(SessionCleanupError) as error:
        await _diavlos().terminate_unrecorded_session("t")

    assert "still mounted" in str(error.value.failures[0].error)
    assert error.value.failures[0].locator == str(root)
    assert (root / "jobs").exists()
    assert len(released) == 1


@pytest.mark.usefixtures("marked", "released")
@pytest.mark.parametrize("failure", ["false", "exit 3"])
async def test_terminate_keeps_the_root_if_mounts_are_unknown(
    parent: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root = _root(parent, "t", "jobs")
    monkeypatch.setattr(unrecorded, "proc_or", lambda *_: failure)
    with pytest.raises(SessionCleanupError):
        await _diavlos().terminate_unrecorded_session("t")
    assert (root / "jobs").exists()


@pytest.mark.usefixtures("marked", "released")
async def test_terminate_keeps_files_in_a_mount_point(parent: Path) -> None:
    root = _root(parent, "t", "mounts/x")
    (root / "mounts" / "x" / "data").touch()
    with pytest.raises(SessionCleanupError):
        await _diavlos().terminate_unrecorded_session("t")
    assert (root / "mounts" / "x" / "data").exists()


async def test_terminate_refuses_what_it_cannot_tell(
    parent: Path, marked: Marked, released: list[dict[str, Any]]
) -> None:
    marked[SessionType.TMUX] = [
        _tmux("twice", "a"),
        _tmux("twice", "b"),
        _tmux("odd", "a b", "bad"),
    ]
    roots = [_root(parent, "twice"), _root(parent, "odd")]
    diavlos = _diavlos()

    with pytest.raises(SessionStateError, match="tmux a, tmux b"):
        await diavlos.terminate_unrecorded_session("twice")
    with pytest.raises(SessionStateError, match="bad"):
        await diavlos.terminate_unrecorded_session("odd")
    with pytest.raises(SessionStateError, match="Found no session"):
        await diavlos.terminate_unrecorded_session("twic")
    with pytest.raises(RegistryDataError):
        await diavlos.terminate_unrecorded_session("../x")

    assert released == []
    assert all(root.exists() for root in roots)


async def test_terminate_refuses_a_recorded_session(
    parent: Path, marked: Marked, released: list[dict[str, Any]]
) -> None:
    marked[SessionType.TMUX] = [_tmux("t")]
    root = _root(parent, "t")
    registry = SessionRegistry()
    registry.set_session("t", tmux_data("t"), SessionType.TMUX)
    with pytest.raises(SessionStateError, match="has a record"):
        await _diavlos(registry).terminate_unrecorded_session("t")
    assert root.exists()
    assert released == []


@pytest.mark.usefixtures("marked", "released")
async def test_several_screen_sockets_are_a_problem(parent: Path) -> None:
    """To end one session would delete the sockets of the others."""
    root = _root(parent, "s", "screen")
    sockets = [socket.socket(socket.AF_UNIX) for _ in range(2)]
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(root / "screen")  # A socket path is short.
            sockets[0].bind("1.one")
            assert (await _diavlos().find_unrecorded_sessions()).sessions[0].name == "one"
            sockets[1].bind("2.two")
        session = (await _diavlos().find_unrecorded_sessions()).sessions[0]
    finally:
        for item in sockets:
            item.close()
    assert session.problem is not None
    assert "one, two" in session.problem


@pytest.mark.usefixtures("marked", "released")
async def test_a_symlink_to_the_first_parent_repeats_nothing(
    parent: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    root = _root(parent, "t")
    link = tmp_path_factory.mktemp("links") / "link"
    link.symlink_to(parent)
    session = await _diavlos().terminate_unrecorded_session("t", session_root_parent=str(link))
    assert session.session_root == str(root)
    assert not root.exists()


async def test_terminate_keeps_the_root_if_tmux_fails(parent: Path, marked: Marked) -> None:
    marked[SessionType.TMUX] = SessionSetupError("no answer")
    root = _root(parent, "t", "jobs")
    with pytest.raises(SessionStateError, match="tmux was not searched: no answer"):
        await _diavlos().terminate_unrecorded_session("t")
    assert (root / "jobs").exists()


@pytest.mark.usefixtures("marked")
async def test_terminate_keeps_the_root_if_its_jobs_are_unknown(
    parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(unrecorded, "find_job_sessions", AsyncMock(side_effect=TransportError("x")))
    root = _root(parent, "t", "jobs")
    with pytest.raises(SessionCleanupError):
        await _diavlos().terminate_unrecorded_session("t")
    assert (root / "jobs").exists()
    # The caller wants to keep them, so nothing looks for them.
    await _diavlos().terminate_unrecorded_session("t", kill_children=False)
    assert not root.exists()


@pytest.mark.usefixtures("marked", "released")
async def test_searches_another_parent_too(parent: Path) -> None:
    other = parent / "other"
    other.mkdir(mode=0o700)
    root = _root(other, "t")
    diavlos = _diavlos()
    assert (await diavlos.find_unrecorded_sessions()).sessions == []
    report = await diavlos.find_unrecorded_sessions(session_root_parent=str(other))
    assert [session.session_root for session in report.sessions] == [str(root)]
    with pytest.raises(SessionSetupError):
        await diavlos.find_unrecorded_sessions(session_root_parent=str(parent / "absent"))


@pytest.mark.usefixtures("marked")
async def test_a_failed_probe_is_a_problem(parent: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def status(*_: object) -> RuntimeStatus:
        msg = "no answer"
        raise TransportError(msg)

    monkeypatch.setattr(SessionFactory, "runtime_status", status)
    root = _root(parent, "d", "dtach")
    session = (await _diavlos().find_unrecorded_sessions()).sessions[0]
    assert session.status is None
    with pytest.raises(SessionStateError, match="no answer"):
        await _diavlos().terminate_unrecorded_session("d")
    assert root.exists()


async def test_tmux_sessions_of_any_name() -> None:
    """A user can rename a session to a name that Diavlos would not create."""
    transport = MagicMock(spec=LocalTransport)
    transport.run.return_value = "h1 work\n plain\nh2 two words\n"
    found = await TmuxRuntime.find_marked(transport, None)
    assert [(item.handle_id, item.name, item.problem is None) for item in found] == [
        ("h1", "work", True),
        ("h2", "two words", True),
    ]
    transport.run.side_effect = TransportError("x", exit_code=124)
    with pytest.raises(SessionSetupError):
        await TmuxRuntime.find_marked(transport, None)


async def test_tmux_that_is_missing_has_no_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tmux_runtime.TmuxRuntime, "executable", "/absent/tmux")
    assert await TmuxRuntime.find_marked(LocalTransport(), None) == []


async def test_containers_are_found_by_their_label(monkeypatch: pytest.MonkeyPatch) -> None:
    names = ["/other/alias", "/box"]
    attrs = {"Image": "i", "Labels": {"diavlos.handle": "h"}, "Names": names}
    container = MagicMock(id="c1", attrs=attrs)
    client = MagicMock()
    client.containers.list.return_value = [container]
    monkeypatch.setattr(docker_runtime, "docker_client", lambda _host: client)

    found = await DockerRuntime.find_marked(LocalTransport(), None)

    assert [(item.handle_id, item.name, item.data["container_id"]) for item in found] == [
        ("h", "box", "c1")
    ]
    assert client.containers.list.call_args.kwargs["all"] is True
    # The data fits the schema of a record.
    data = found[0].data | {"handle_id": "h", "host": None, "session_root": {}}
    SessionRegistry().set_session("h", data, SessionType.DOCKER)


async def test_docker_that_does_not_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(_host: str | None) -> ToolStatus:
        return ToolStatus(SessionType.DOCKER, None, frozenset(), "no daemon")

    monkeypatch.setattr(DockerRuntime, "check_service", check)
    with pytest.raises(SessionSetupError, match="no daemon"):
        await DockerRuntime.find_marked(LocalTransport(), None)


def _run(tmp_path: Path, *arguments: str) -> int:
    return cli.main(["--registry", str(tmp_path / "state" / "r.json"), *arguments])


@pytest.mark.usefixtures("released")
def test_command_line_lists_and_ends(
    parent: Path, marked: Marked, capsys: pytest.CaptureFixture[str]
) -> None:
    marked[SessionType.TMUX] = [_tmux("handle-1")]
    marked[SessionType.DOCKER] = SessionSetupError("no daemon")
    root = _root(parent, "handle-1")

    assert _run(parent, "list", "--unrecorded", "--json") == 0
    output, error = capsys.readouterr()
    assert json.loads(output) == [
        {
            "handle_id": "handle-1",
            "name": "work",
            "type": "tmux",
            "host": None,
            "status": "active",
            "error": None,
            "session_root": str(root),
        }
    ]
    assert "docker was not searched: no daemon" in error
    assert "another registry" in error

    for wrong in ("work", "handle"):  # Only the whole handle names it.
        assert _run(parent, "terminate", "--unrecorded", wrong) == cli.FAILURE
        assert root.exists()
    assert _run(parent, "terminate", "--unrecorded", "handle-1") == 0
    assert not root.exists()


@pytest.mark.usefixtures("released")
def test_command_line_reports_what_is_left(
    parent: Path, marked: Marked, capsys: pytest.CaptureFixture[str]
) -> None:
    marked[SessionType.TMUX] = [_tmux("h")]
    assert _run(parent, "terminate", "--unrecorded", "h") == 0
    assert "--session-root-parent" in capsys.readouterr().err

    root = _root(parent, "h", "mounts/x")
    (root / "mounts" / "x" / "data").touch()
    options = ("--unrecorded", "--session-root-parent", str(parent))
    assert _run(parent, "terminate", *options, "h") == cli.FAILURE
    assert f"to retry: diavlos-cli terminate {' '.join(options)} h" in capsys.readouterr().err


@pytest.mark.usefixtures("released")
def test_command_line_refuses_a_recorded_session(
    parent: Path, marked: Marked, capsys: pytest.CaptureFixture[str]
) -> None:
    marked[SessionType.TMUX] = [_tmux("h")]
    registry = cli.RegistryFile(parent / "state" / "r.json").read()
    registry.set_session("h", tmux_data("h"), SessionType.TMUX)
    assert _run(parent, "terminate", "--unrecorded", "h") == cli.FAILURE
    assert "diavlos-cli terminate h" in capsys.readouterr().err
    assert _run(parent, "list", "--unrecorded", "--json") == 0
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize("command", [["list"], ["terminate", "h"]])
def test_command_line_options_need_unrecorded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    assert _run(tmp_path, command[0], "--host", "x", *command[1:]) == cli.FAILURE
    assert "--host needs --unrecorded" in capsys.readouterr().err
