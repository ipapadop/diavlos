# SPDX-License-Identifier: Apache-2.0
"""Automatic sessions: which types can start one, in which order, and when the next one is tried."""

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Generator
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, call

import docker
import paramiko
import pytest
import requests

from diavlos import (
    ContainerOptions,
    Diavlos,
    DiavlosError,
    Feature,
    ForwardConfigurationError,
    ForwardSpec,
    LocalTransport,
    MountConfigurationError,
    MountSpec,
    NoUsableToolError,
    ReverseForwardSpec,
    Session,
    SessionCleanupError,
    SessionFactory,
    SessionHostError,
    SessionNameError,
    SessionRegistry,
    SessionSetupError,
    SessionType,
    SSHFSConfig,
    SSHTransport,
    ToolStatus,
    TransportError,
    session_root,
)
from diavlos.command import Command
from diavlos.runtime import DockerRuntime, Runtime
from diavlos.runtime.screen import ScreenRuntime
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.session import TmuxSession
from diavlos.tool_check import HostCheck, check_host
from tests.unit.fakes import RecordingTransport

SHELL_TYPES = ["tmux", "screen", "dtach"]
MOUNTS = [MountSpec("/src", "/srv/project")]
MOUNT_CONFIG = SSHFSConfig(source_host="user@source")
ISOLATED = {"required_features": {"isolation"}, "image": "debian"}


def _status(session_type: str, reason: str | None = None) -> ToolStatus:
    return ToolStatus(session_type, "1.0", frozenset(), reason)


class _Host:
    """A host whose tools can be made unusable, and whose creations can be made to fail."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.unusable: dict[str, str] = {}
        self.workspace_ok = True
        self.failures: dict[str, BaseException] = {}
        self.check = AsyncMock(side_effect=self._check)
        self.service = AsyncMock(side_effect=lambda _host: self._answer("docker"))
        self.create = AsyncMock(side_effect=self._create)
        self.diavlos = Diavlos(RecordingTransport(), SessionFactory(), host="user@host")
        monkeypatch.setattr("diavlos.automatic.check_host", self.check)
        monkeypatch.setattr(DockerRuntime, "check_service", self.service)
        monkeypatch.setattr(self.diavlos, "create_session", self.create)

    @property
    def tried(self) -> list[str]:
        return [attempt.args[0] for attempt in self.create.await_args_list]

    def options(self, attempt: int = 0) -> dict[str, Any]:
        """The arguments of one creation."""
        return self.create.await_args_list[attempt].kwargs

    async def auto(self, workspace: str = "/srv/project", **kwargs: Any) -> Session:
        return await self.diavlos.create_auto_session(workspace=workspace, **kwargs)

    def _answer(self, session_type: str) -> ToolStatus:
        return _status(session_type, self.unusable.get(session_type))

    async def _check(
        self, _transport: object, runtimes: list[type[Runtime]], *, workspace: str | None = None
    ) -> HostCheck:
        names = [str(runtime.session_type) for runtime in runtimes]
        return HostCheck(
            {name: self._answer(name) for name in names},
            None if workspace is None else self.workspace_ok,
        )

    async def _create(self, session_type: str, **_kwargs: Any) -> Session:
        if session_type in self.failures:
            raise self.failures[session_type]
        session_class = await SessionFactory._get_session_class(session_type)
        session = object.__new__(session_class)
        session.handle_id = "h"
        return session


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> _Host:
    return _Host(monkeypatch)


@pytest.fixture
def docker_host(monkeypatch: pytest.MonkeyPatch, local_session_root: Path) -> MagicMock:
    """A client of a Docker daemon that passes its check and has no container."""
    del local_session_root
    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("gone")
    monkeypatch.setattr("diavlos.runtime.docker.docker.from_env", lambda: client)
    monkeypatch.setattr(DockerRuntime, "check_service", AsyncMock(return_value=_status("docker")))
    return client


def _failure(step: Any = "runtime", cause: BaseException | None = None, **kwargs: Any) -> Exception:
    error = SessionSetupError("secret text", failed_step=step, **kwargs)
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("unusable", "arguments", "picked"),
    [
        ([], {}, "tmux"),
        (["tmux"], {}, "screen"),
        (["tmux", "screen"], {}, "dtach"),
        (["tmux"], {"required_features": {"interrupt"}}, "dtach"),
        (["tmux"], {"required_features": [Feature.INTERRUPT, "attach"]}, "dtach"),
        (["tmux"], {"session_root_parent": "/var/lib/work"}, "dtach"),
    ],
)
async def test_choice(
    host: _Host, unusable: list[str], arguments: dict[str, Any], picked: str
) -> None:
    host.unusable = dict.fromkeys(unusable, "not installed")

    session = await host.auto(**arguments)

    assert session.session_type == picked
    assert host.tried == [picked]
    host.service.assert_not_awaited()


async def test_one_check_of_the_host(host: _Host) -> None:
    """One command checks the workspace and only the tools that can start the session."""
    await host.auto(required_features={"interrupt"})

    (check,) = host.check.await_args_list
    assert check.args[0] is host.diavlos.transport
    assert [runtime.session_type for runtime in check.args[1]] == ["tmux", "dtach"]
    assert check.kwargs == {"workspace": "/srv/project"}


async def test_common_arguments(host: _Host) -> None:
    """What the caller gives reaches the creation of the picked type."""
    host.unusable = {"tmux": "not installed", "screen": "not installed"}
    forwards = [ForwardSpec(session_port=80)]
    reverse_forwards = [ReverseForwardSpec(caller_port=90)]

    await host.auto(
        mounts=MOUNTS,
        mount_config=MOUNT_CONFIG,
        forwards=forwards,
        reverse_forwards=reverse_forwards,
        session_root_parent="/var//work/",
        user_data={"a": 1},
    )

    assert host.options() == {
        "host": "user@host",
        "user_data": {"a": 1},
        "workspace": "/srv/project",
        "enter_workspace": True,
        "keep_log": False,
        "mounts": tuple(MOUNTS),
        "mount_config": MOUNT_CONFIG,
        "forwards": tuple(forwards),
        "reverse_forwards": tuple(reverse_forwards),
        "session_root_parent": "/var/work",
    }


async def test_dtach_keeps_a_log_to_capture(host: _Host) -> None:
    host.unusable = {"tmux": "not installed", "screen": "not installed"}

    await host.auto(required_features={"capture"})

    assert host.options()["keep_log"] is True
    assert host.options()["enter_workspace"] is True


@pytest.mark.parametrize("session_type", ["tmux", "screen"])
async def test_session_names(host: _Host, session_type: str) -> None:
    host.unusable = {name: "not installed" for name in SHELL_TYPES if name != session_type}

    await host.auto()
    await host.auto()

    names = {host.options(attempt)["name"] for attempt in range(2)}
    assert len(names) == 2
    assert all(re.fullmatch(r"diavlos-[0-9a-f]{8}", name) for name in names)


@pytest.mark.parametrize(
    ("session_type", "arguments", "option"),
    [
        ("tmux", {}, "name"),
        ("screen", {}, "name"),
        ("docker", ISOLATED, "name"),
        ("dtach", {}, None),
    ],
)
async def test_chosen_name(
    host: _Host, session_type: str, arguments: dict[str, Any], option: str | None
) -> None:
    """A type whose sessions have no name ignores it."""
    session = await host.auto(name="mine", session_types=[session_type], **arguments)

    assert session.session_type == session_type
    named = {key: value for key, value in host.options().items() if value == "mine"}
    assert named == ({} if option is None else {option: "mine"})


async def test_name_only_has_to_suit_the_allowed_types(host: _Host) -> None:
    await host.auto(name="a.b", session_types=["screen"])
    await host.auto(name="n" * 35, session_types=["tmux"])

    assert host.tried == ["screen", "tmux"]


async def test_types_keep_the_order(host: _Host) -> None:
    await host.auto(session_types=iter(["dtach", SessionType.SCREEN]))

    assert host.tried == ["screen"]
    assert [runtime.session_type for runtime in host.check.await_args.args[1]] == [
        "screen",
        "dtach",
    ]


async def test_only_the_allowed_types_are_tried_and_reported(host: _Host) -> None:
    host.failures = {"tmux": _failure()}

    with pytest.raises(NoUsableToolError) as excinfo:
        await host.auto(session_types=["tmux", "docker"])

    assert host.tried == ["tmux"]
    reasons = dict(excinfo.value.reasons)
    assert list(reasons) == ["tmux", "docker"]
    assert "isolation" in reasons["docker"]
    host.service.assert_not_awaited()


@pytest.mark.parametrize("session_type", SHELL_TYPES)
@pytest.mark.parametrize("workspace", ["-", "sub", "../sub"])
async def test_relative_workspace(host: _Host, session_type: str, workspace: str) -> None:
    """`cd` enters the previous directory for `-`, and looks for `sub` in `CDPATH`."""
    host.unusable = {name: "not installed" for name in SHELL_TYPES if name != session_type}

    await host.auto(workspace)

    assert host.check.await_args.kwargs == {"workspace": f"./{workspace}"}
    assert host.options()["workspace"] == f"./{workspace}"


async def test_isolated_workspace_is_unchanged(host: _Host) -> None:
    """It is a path in the container, which no shell of the host enters."""
    await host.auto("work", **ISOLATED)

    assert host.options()["options"].working_dir == "work"


async def test_isolation(host: _Host) -> None:
    """The workspace is a directory in the container, so nothing on the host is checked."""
    transport = RecordingTransport()
    host.diavlos.transport = transport
    host.check.side_effect = check_host
    session = await host.auto(**ISOLATED)

    assert session.session_type == "docker"
    assert host.options()["image"] == "debian"
    assert host.options()["options"] == ContainerOptions(working_dir="/srv/project")
    assert host.check.await_args == call(transport, [DockerRuntime], workspace=None)
    assert transport.commands == []
    host.service.assert_awaited_once_with("user@host")


async def test_isolation_needs_an_image(host: _Host) -> None:
    with pytest.raises(NoUsableToolError) as excinfo:
        await host.auto(required_features={"isolation"})

    reasons = dict(excinfo.value.reasons)
    assert list(reasons) == [*SHELL_TYPES, "docker"]
    assert "image" in reasons["docker"]
    assert "isolation" in reasons["tmux"]
    assert host.check.await_count == host.service.await_count == host.create.await_count == 0


@pytest.mark.parametrize(
    ("arguments", "error", "message"),
    [
        ({"workspace": ""}, ValueError, "workspace"),
        ({"workspace": "", **ISOLATED}, ValueError, "workspace"),
        ({"image": "debian"}, ValueError, "isolation"),
        ({"image": ""}, ValueError, "isolation"),
        ({"name": ""}, ValueError, "name"),
        ({"name": "a.b"}, SessionNameError, "tmux"),
        ({"name": "a\udce9b"}, SessionNameError, "tmux"),
        ({"name": "n" * 35}, SessionNameError, "34 bytes"),
        ({"name": "a b", **ISOLATED}, SessionNameError, "container"),
        ({"name": "a", **ISOLATED}, SessionNameError, "container"),
        ({"session_types": [None]}, ValueError, "session type"),
        ({"session_types": ()}, ValueError, "session_types"),
        ({"session_types": "tmux"}, ValueError, "session_types"),
        ({"session_types": ("tmux", "nope")}, ValueError, "nope"),
        ({"required_features": {"nope"}}, ValueError, "nope"),
        ({"required_features": "attach"}, ValueError, "attach"),
        ({"session_root_parent": "work"}, ValueError, "session_root_parent"),
        ({"mounts": MOUNTS}, MountConfigurationError, "SSHFSConfig"),
        (
            {"forwards": [ForwardSpec(session_port=port, caller_port=80) for port in (1, 2)]},
            ForwardConfigurationError,
            "same local port",
        ),
        (
            {"reverse_forwards": [ReverseForwardSpec(caller_port=80)] * 2},
            ForwardConfigurationError,
            "same local port",
        ),
        ({"host": "user@other"}, SessionHostError, "other"),
        ({"host": None}, SessionHostError, "local machine"),
    ],
)
async def test_refused_arguments(
    host: _Host, arguments: dict[str, Any], error: type[Exception], message: str
) -> None:
    """A mistake of the caller is reported as it is, before the host is reached."""
    with pytest.raises(error, match=message):
        await host.auto(**arguments)

    host.check.assert_not_awaited()
    host.create.assert_not_awaited()


async def test_missing_workspace(host: _Host) -> None:
    host.workspace_ok = False

    with pytest.raises(SessionSetupError, match="/srv/project") as excinfo:
        await host.auto()

    assert not isinstance(excinfo.value, NoUsableToolError)
    host.create.assert_not_awaited()


async def test_unreachable_host(host: _Host) -> None:
    error = TransportError("ssh down")
    host.check.side_effect = error

    with pytest.raises(TransportError) as excinfo:
        await host.auto()

    assert excinfo.value is error
    host.create.assert_not_awaited()


@pytest.mark.parametrize("step", ["preflight", "runtime"])
@pytest.mark.parametrize(
    "cause",
    [None, TransportError("exited", exit_code=1), SessionSetupError("refused")],
    ids=repr,
)
async def test_next_tool(host: _Host, step: str, cause: Exception | None) -> None:
    host.failures = {"tmux": _failure(step, cause)}

    session = await host.auto()

    assert session.session_type == "screen"
    assert host.tried == ["tmux", "screen"]


@pytest.mark.parametrize("cause", [OSError("no socket"), ValueError("bad")], ids=repr)
async def test_next_tool_after_a_preflight_with_any_cause(host: _Host, cause: Exception) -> None:
    """Nothing was started yet, so what a runtime chains to its refusal doesn't matter."""
    host.failures = {"tmux": _failure("preflight", cause)}

    session = await host.auto()

    assert session.session_type == "screen"


def _nested(cause: Exception) -> Exception:
    middle = SessionSetupError("inspection failed")
    middle.__cause__ = cause
    return middle


@pytest.mark.parametrize(
    "error",
    [
        _failure(cleanup_error=SessionCleanupError("h", [])),
        _failure("mounts"),
        _failure("forwards"),
        _failure("session_root"),
        _failure(None),
        _failure("preflight", TransportError("ssh down")),
        _failure("runtime", _nested(TransportError("ssh down"))),
        _failure("runtime", TimeoutError("no answer")),
        _failure("runtime", ValueError("bad")),
        ValueError("bad"),
        DiavlosError("unknown"),
        TransportError("exited", exit_code=1),
        asyncio.CancelledError(),
    ],
    ids=repr,
)
async def test_stops(host: _Host, error: BaseException) -> None:
    """After an unclear failure, a second tool could leave two sessions."""
    host.failures = {"tmux": error}

    with pytest.raises(type(error)) as excinfo:
        await host.auto()

    assert excinfo.value is error
    assert host.tried == ["tmux"]


@pytest.mark.parametrize("waiting", ["check", "create", "service"])
async def test_cancellation(host: _Host, waiting: str) -> None:
    """A cancelled call ends at once and starts no further tool."""
    started = asyncio.Event()

    async def hang(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    getattr(host, waiting).side_effect = hang
    task = asyncio.create_task(host.auto(**(ISOLATED if waiting == "service" else {})))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(host.tried) == (1 if waiting == "create" else 0)


@pytest.mark.parametrize("workspace", ["/srv/project", "/srv/project/sub", "/srv/x/../project/"])
async def test_workspace_in_a_mount(host: _Host, workspace: str) -> None:
    """The directory can be absent until the mount is made, and can be why the start fails."""
    error = _failure("runtime")
    host.failures = {"tmux": error}

    with pytest.raises(SessionSetupError) as excinfo:
        await host.auto(workspace, mounts=MOUNTS, mount_config=MOUNT_CONFIG)

    assert excinfo.value is error
    assert host.check.await_args.kwargs == {"workspace": None}
    assert host.tried == ["tmux"]


async def test_preflight_with_a_workspace_in_a_mount(host: _Host) -> None:
    """The workspace plays no part in the preflight, so the next tool is tried."""
    host.failures = {"tmux": _failure("preflight")}

    session = await host.auto(mounts=MOUNTS, mount_config=MOUNT_CONFIG)

    assert session.session_type == "screen"


async def test_workspace_beside_a_mount(host: _Host) -> None:
    host.failures = {"tmux": _failure("runtime")}

    session = await host.auto("/srv/project2", mounts=MOUNTS, mount_config=MOUNT_CONFIG)

    assert session.session_type == "screen"
    assert host.check.await_args.kwargs == {"workspace": "/srv/project2"}


async def test_no_tool_left(host: _Host) -> None:
    last = SessionSetupError("no socket", failed_step="runtime")
    host.failures = {"tmux": SessionSetupError("too old", failed_step="preflight")}
    host.failures["dtach"] = last
    host.unusable = {"screen": "needs 4.0 or later"}

    with pytest.raises(NoUsableToolError) as excinfo:
        await host.auto()

    assert excinfo.value.reasons == [
        ("tmux", "too old"),
        ("screen", "needs 4.0 or later"),
        ("dtach", "no socket"),
    ]
    assert excinfo.value.__cause__ is last
    for session_type, reason in excinfo.value.reasons:
        assert f"{session_type}: {reason}" in str(excinfo.value)


async def test_unusable_docker(host: _Host) -> None:
    host.unusable = {"docker": "the Docker daemon did not answer"}

    with pytest.raises(NoUsableToolError) as excinfo:
        await host.auto(**ISOLATED)

    assert excinfo.value.reasons[-1] == ("docker", "the Docker daemon did not answer")
    assert excinfo.value.__cause__ is None
    host.create.assert_not_awaited()


async def test_long_session_root_parent(host: _Host) -> None:
    """Dtach takes 37 bytes. The type is left out, and the call goes on."""
    host.unusable = {"tmux": "not installed"}

    with pytest.raises(NoUsableToolError) as excinfo:
        await host.auto(session_root_parent="/" + "p" * 37)

    reasons = dict(excinfo.value.reasons)
    assert "37 bytes" in reasons["dtach"]
    assert "session_root_parent" in reasons["screen"]
    assert [runtime.session_type for runtime in host.check.await_args.args[1]] == ["tmux"]


async def test_docker_target_host(host: _Host) -> None:
    with pytest.raises(NoUsableToolError) as excinfo:
        await host.auto(**ISOLATED, forwards=[ForwardSpec(session_port=80, target_host="db")])

    assert "target_host" in dict(excinfo.value.reasons)["docker"]
    host.service.assert_not_awaited()


class _CustomRuntime(TmuxRuntime):
    session_type = "custom"


class _CustomSession(TmuxSession):
    runtime_class = _CustomRuntime
    automatic = True


@pytest.mark.usefixtures("custom_types")
async def test_custom_type_ranks_after_the_built_in_types(host: _Host) -> None:
    SessionFactory.register("custom", _CustomSession)
    host.failures = {name: _failure() for name in SHELL_TYPES}

    session = await host.auto()

    assert isinstance(session, _CustomSession)
    assert host.tried == [*SHELL_TYPES, "custom"]


@pytest.mark.usefixtures("custom_types")
async def test_subclass_does_not_inherit_the_choice(host: _Host) -> None:
    """A registered subclass of a built-in class takes part only if it says so itself."""

    class SilentSession(TmuxSession):
        runtime_class = _CustomRuntime

    SessionFactory.register("custom", SilentSession)
    host.unusable = dict.fromkeys(SHELL_TYPES, "not installed")

    with pytest.raises(NoUsableToolError) as excinfo:
        await host.auto()

    assert [session_type for session_type, _ in excinfo.value.reasons] == SHELL_TYPES
    assert SilentSession not in await SessionFactory.automatic_classes(docker=True)


@pytest.mark.usefixtures("custom_types")
async def test_custom_type_that_isolates(host: _Host) -> None:
    """Its workspace is no directory of the host, so it is used only if the caller asks for it."""

    class IsolatingRuntime(_CustomRuntime):
        features: ClassVar[frozenset[Feature]] = frozenset({Feature.ISOLATION})

    class IsolatingSession(_CustomSession):
        runtime_class = IsolatingRuntime
        automatic = True

    SessionFactory.register("custom", IsolatingSession)
    host.unusable = dict.fromkeys(SHELL_TYPES, "not installed")

    with pytest.raises(NoUsableToolError) as excinfo:
        await host.auto()
    assert "isolation" in dict(excinfo.value.reasons)["custom"]
    host.create.assert_not_awaited()

    session = await host.auto(**ISOLATED)
    assert isinstance(session, IsolatingSession)
    runtimes = [IsolatingRuntime, DockerRuntime]
    assert host.check.await_args == call(host.diavlos.transport, runtimes, workspace=None)
    host.service.assert_not_awaited()


@pytest.mark.usefixtures("custom_types")
async def test_type_without_options(host: _Host) -> None:
    """A type that opts in but maps no arguments is a mistake of its author, and says so."""

    class IncompleteSession(TmuxSession):
        runtime_class = _CustomRuntime
        automatic = True
        automatic_options = Session.automatic_options

    SessionFactory.register("custom", IncompleteSession)

    with pytest.raises(NotImplementedError, match="automatic_options"):
        await host.auto()

    host.create.assert_not_awaited()


async def test_logs(host: _Host, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="diavlos.automatic")
    host.failures = {"tmux": _failure("runtime")}
    host.unusable = {"screen": "needs 4.0 or later"}

    await host.auto()

    warning, picked = caplog.records
    assert warning.levelno == logging.WARNING
    assert "tmux" in warning.getMessage()
    assert "SessionSetupError" in warning.getMessage()
    assert picked.levelno == logging.INFO
    assert "dtach" in picked.getMessage()
    assert "tmux (SessionSetupError), screen (needs 4.0 or later)" in picked.getMessage()
    assert "secret" not in caplog.text


async def test_logs_hide_refused_arguments(host: _Host, caplog: pytest.LogCaptureFixture) -> None:
    """The reason that a type gives for an argument can hold the argument."""
    caplog.set_level(logging.INFO, logger="diavlos.automatic")

    await host.auto(session_root_parent="/" + "s" * 40, required_features={"attach"})
    host.unusable = {"tmux": "not installed"}
    with pytest.raises(NoUsableToolError):
        await host.auto(session_root_parent="/" + "s" * 40)

    assert "ssss" not in caplog.text


async def test_default_host_of_ssh() -> None:
    """Without `host`, the session is on the host of the transport."""
    diavlos = Diavlos(SSHTransport("user@host"), SessionFactory())

    with pytest.raises(SessionHostError):
        await diavlos.create_auto_session(workspace="/w", host=None)
    with pytest.raises(ValueError, match="isolation"):
        await diavlos.create_auto_session(workspace="/w", image="debian")


def test_docker_sdk_is_not_imported() -> None:
    """Without isolation, an automatic session does not pay for importing the Docker SDK."""
    code = (
        "import asyncio, sys\n"
        "from diavlos import Diavlos, LocalTransport, NoUsableToolError, SessionFactory\n"
        "async def main():\n"
        "    for runtime in SessionFactory._session_classes.values():\n"
        "        runtime.runtime_class.executable = 'no-such-program'\n"
        "    try:\n"
        "        diavlos = Diavlos(LocalTransport(), SessionFactory())\n"
        "        await diavlos.create_auto_session(workspace='/')\n"
        "    except NoUsableToolError as exc:\n"
        "        print([name for name, _ in exc.reasons], 'docker' in sys.modules)\n"
        "asyncio.run(main())"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )

    assert result.stdout.strip() == "['tmux', 'screen', 'dtach'] False", result.stderr


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux missing")
@pytest.mark.usefixtures("local_session_root")
async def test_real_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A local session starts in the workspace, and its record names the picked type."""
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    workspace = tmp_path / "a 'quoted' dir"
    workspace.mkdir()
    diavlos = Diavlos(LocalTransport(), SessionFactory(), SessionRegistry())

    session = await diavlos.create_auto_session(workspace=str(workspace), user_data="mine")
    try:
        record = diavlos.registry.get_record(session.handle_id)
        assert record is not None
        assert (record["type"], record["user_data"]) == ("tmux", "mine")
        assert "auto" not in record | record["data"]
        result = await session.run("pwd", timeout=30)
        assert result.stdout == f"{workspace}\n"
        assert len(diavlos.list_handles(include_incomplete=True)) == 1
    finally:
        await session.terminate()

    assert diavlos.list_handles(include_incomplete=True) == []


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux missing")
@pytest.mark.usefixtures("local_session_root")
@pytest.mark.parametrize("raced", [False, True])
async def test_taken_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, raced: bool) -> None:
    """The call stops, also if the name is taken only after the check, and the first stays."""
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    # In this locale, the error of tmux has `_` in place of the last letter.
    monkeypatch.setenv("LC_ALL", "C")
    diavlos = Diavlos(LocalTransport(), SessionFactory(), SessionRegistry())
    first = await diavlos.create_auto_session(
        workspace=str(tmp_path), name="café", session_types=["tmux"]
    )
    try:
        if raced:
            monkeypatch.setattr(TmuxRuntime, "preflight", AsyncMock())
        with pytest.raises(SessionNameError, match="'café' already exists") as caught:
            await diavlos.create_auto_session(workspace=str(tmp_path), name="café")

        assert caught.value.failed_step == ("runtime" if raced else "preflight")
        assert caught.value.cleanup_error is None
        assert diavlos.list_handles(include_incomplete=True) == [first.handle_id]
        assert (await first.run("echo here", timeout=30)).stdout == "here\n"
    finally:
        await first.terminate()


@pytest.fixture
def cdpath(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Export a `CDPATH` whose directory holds `both` and `elsewhere`, and enter another one.

    Returns:
        The current directory, which holds only `both`.
    """
    current = tmp_path / "current"
    for directory in (current / "both", tmp_path / "other/both", tmp_path / "other/elsewhere"):
        directory.mkdir(parents=True)
    monkeypatch.chdir(current)
    monkeypatch.setenv("CDPATH", str(tmp_path / "other"))
    return current


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux missing")
@pytest.mark.usefixtures("local_session_root")
async def test_relative_workspace_ignores_cdpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cdpath: Path
) -> None:
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    session = await diavlos.create_auto_session(workspace="both")
    try:
        assert (await session.run("pwd", timeout=30)).stdout == f"{cdpath / 'both'}\n"
    finally:
        await session.terminate()


@pytest.mark.parametrize("session_type", ["tmux", "screen"])
@pytest.mark.parametrize("workspace", ["both", "elsewhere", "-"])
async def test_named_type_enters_exactly_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
    cdpath: Path,
    short_session_root_parent: Path,
    session_type: str,
    workspace: str,
) -> None:
    """`create_session()` follows neither `CDPATH` nor `OLDPWD` either."""
    if None in map(shutil.which, (session_type, "timeout")):
        pytest.skip(f"{session_type} or timeout missing")
    monkeypatch.setenv("TMUX_TMPDIR", str(short_session_root_parent))
    monkeypatch.setenv("OLDPWD", str(cdpath.parent))
    diavlos = Diavlos(LocalTransport(), SessionFactory())
    creation = diavlos.create_session(session_type, name="exact", workspace=workspace)

    if workspace != "both":
        with pytest.raises(SessionSetupError) as caught:
            await creation
        assert (caught.value.failed_step, caught.value.cleanup_error) == ("runtime", None)
        assert diavlos.list_handles(include_incomplete=True) == []
        return
    session = await creation
    try:
        assert (await session.run("pwd", timeout=30)).stdout == f"{cdpath / 'both'}\n"
    finally:
        await session.terminate()


@pytest.mark.usefixtures("cdpath")
@pytest.mark.parametrize("workspace", ["elsewhere", "-"])
async def test_directory_that_only_cd_finds_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace: str
) -> None:
    monkeypatch.setenv("OLDPWD", str(tmp_path))
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    with pytest.raises(SessionSetupError, match=f"'\\./{workspace}' is not a directory"):
        await diavlos.create_auto_session(workspace=workspace)

    assert diavlos.list_handles(include_incomplete=True) == []


@pytest.mark.skipif(
    None in map(shutil.which, ("screen", "timeout")), reason="screen or its timeout missing"
)
async def test_real_next_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    short_session_root_parent: Path,
) -> None:
    """A tool that passes the check but starts no session leaves nothing, and the next one works."""
    tmux = tmp_path / "tmux"
    tmux.write_text('#!/bin/sh\n[ "$1" = -V ] && echo "tmux 3.6"\n')
    tmux.chmod(0o755)
    monkeypatch.setattr(TmuxRuntime, "executable", str(tmux))
    recorded: set[str] = set()
    registry = SessionRegistry(on_change=lambda data: recorded.update(data["sessions"]))
    diavlos = Diavlos(LocalTransport(), SessionFactory(), registry)

    try:
        session = await diavlos.create_auto_session(workspace=str(tmp_path))

        assert session.session_type == "screen"
        assert "with tmux: SessionSetupError at the runtime step" in caplog.text
        assert len(recorded) == 2
        assert diavlos.list_handles(include_incomplete=True) == [session.handle_id]
        roots = [path.name for path in short_session_root_parent.iterdir()]
        assert roots == [f"{session_root.SESSION_ROOT_PREFIX}{session.handle_id}"]
        assert (await session.run("pwd", timeout=30)).stdout == f"{tmp_path}\n"
    finally:
        for handle_id in diavlos.list_handles(include_incomplete=True):
            await diavlos.terminate_session(handle_id)

    assert list(short_session_root_parent.iterdir()) == []


@pytest.mark.skipif(shutil.which("dtach") is None, reason="dtach missing")
async def test_next_tool_after_a_silent_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_session_root_parent: Path
) -> None:
    """`screen -dm` exits with 0 even if the process that it leaves behind fails."""
    screen = tmp_path / "screen"
    screen.write_text(
        '#!/bin/sh\n[ "$1" = --version ] && echo "Screen version 4.09.01"\n'
        '[ "$1" != -ls ] || exit 1\nexit 0\n'
    )
    screen.chmod(0o755)
    monkeypatch.setattr(TmuxRuntime, "executable", "/nonexistent")
    monkeypatch.setattr(ScreenRuntime, "executable", str(screen))
    monkeypatch.setattr(ScreenRuntime, "_start_polls", 1, raising=False)
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    session = await diavlos.create_auto_session(workspace=str(tmp_path))
    try:
        assert session.session_type == "dtach"
        assert diavlos.list_handles(include_incomplete=True) == [session.handle_id]
        roots = [path.name for path in short_session_root_parent.iterdir()]
        assert roots == [f"{session_root.SESSION_ROOT_PREFIX}{session.handle_id}"]
    finally:
        await session.terminate()


@pytest.fixture
def stopped_tmux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Give the tests a tmux server of their own, and stop it, so that it answers nothing."""
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    socket = tmp_path / f"tmux-{os.getuid()}" / "default"
    socket.parent.mkdir(mode=0o700)
    tmux = ["tmux", "-S", str(socket), "-f", "/dev/null"]
    subprocess.run([*tmux, "new-session", "-d", "-s", "other", "sleep 60"], check=True)
    server = int(subprocess.check_output([*tmux, "display-message", "-p", "#{pid}"]))
    os.kill(server, signal.SIGSTOP)
    try:
        yield
    finally:
        os.kill(server, signal.SIGCONT)
        subprocess.run([*tmux, "kill-server"], check=True)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux missing")
@pytest.mark.usefixtures("stopped_tmux", "short_session_root_parent")
async def test_tmux_server_that_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(TmuxRuntime, "_runtime_timeout_seconds", 1)
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    async with asyncio.timeout(20):
        with pytest.raises(SessionSetupError, match="did not answer within 1 seconds") as caught:
            await diavlos.create_session("tmux", name="new", workspace=str(tmp_path))

    assert caught.value.failed_step == "preflight"
    assert diavlos.list_handles(include_incomplete=True) == []


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux missing")
@pytest.mark.skipif(shutil.which("dtach") is None, reason="dtach missing")
@pytest.mark.usefixtures("stopped_tmux", "short_session_root_parent")
async def test_next_tool_after_a_tmux_server_that_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check of the tools passes, because `tmux -V` doesn't ask the server."""
    monkeypatch.setattr(TmuxRuntime, "_runtime_timeout_seconds", 1)
    monkeypatch.setattr(ScreenRuntime, "executable", "/nonexistent")
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    async with asyncio.timeout(20):
        session = await diavlos.create_auto_session(workspace=str(tmp_path))
    try:
        assert session.session_type == "dtach"
        assert diavlos.list_handles(include_incomplete=True) == [session.handle_id]
    finally:
        await session.terminate()


class _LimitedTransport(LocalTransport):
    """Ends each command after a few seconds, as an `SSHTransport` with a `timeout` does."""

    limit = 3.0

    def call_time_limit(self) -> float:
        return self.limit

    async def run(self, command: str | Command) -> str:
        try:
            async with asyncio.timeout(self.limit):
                return await super().run(command)
        except TimeoutError:
            msg = "timed out"
            raise TransportError(msg) from None


@pytest.mark.skipif(None in map(shutil.which, ("tmux", "dtach")), reason="tmux or dtach missing")
@pytest.mark.usefixtures("stopped_tmux", "short_session_root_parent")
async def test_hung_tool_with_a_short_limit_of_the_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait for the tool ends before the transport gives up, so the next tool is tried."""
    monkeypatch.setattr(ScreenRuntime, "executable", "/nonexistent")
    diavlos = Diavlos(_LimitedTransport(), SessionFactory())

    session = await diavlos.create_auto_session(workspace=str(tmp_path))
    try:
        assert session.session_type == "dtach"
        assert diavlos.list_handles(include_incomplete=True) == [session.handle_id]
    finally:
        await session.terminate()


@pytest.mark.skipif(shutil.which("dtach") is None, reason="dtach missing")
@pytest.mark.usefixtures("short_session_root_parent")
async def test_hung_start_with_a_short_limit_of_the_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmux = tmp_path / "tmux"
    tmux.write_text(
        '#!/bin/sh\n[ "$1" != new-session ] || exec sleep 60\n'
        '[ "$1" != -V ] || { echo "tmux 3.6"; exit; }\nexit 1\n'
    )
    tmux.chmod(0o755)
    monkeypatch.setattr(TmuxRuntime, "executable", str(tmux))
    monkeypatch.setattr(ScreenRuntime, "executable", "/nonexistent")
    diavlos = Diavlos(_LimitedTransport(), SessionFactory())

    session = await diavlos.create_auto_session(workspace=str(tmp_path))
    try:
        assert session.session_type == "dtach"
        assert diavlos.list_handles(include_incomplete=True) == [session.handle_id]
    finally:
        await session.terminate()


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ReadTimeout("read timed out"),
        requests.exceptions.ConnectionError("connection aborted"),
        paramiko.SSHException("session not active"),
        EOFError(),
    ],
    ids=repr,
)
async def test_docker_daemon_lost_during_the_creation(
    docker_host: MagicMock, error: Exception
) -> None:
    """The daemon can still finish the container, so the record stays until a cleanup finds it."""
    docker_host.containers.run.side_effect = error
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    with pytest.raises(SessionSetupError) as caught:
        await diavlos.create_auto_session(workspace="/w", **ISOLATED)

    assert not isinstance(caught.value, NoUsableToolError)
    assert caught.value.failed_step == "runtime"
    assert caught.value.__cause__ is error
    assert isinstance(caught.value.cleanup_error, SessionCleanupError)
    handle_id = caught.value.handle_id
    assert handle_id is not None
    assert diavlos.list_handles(include_incomplete=True) == [handle_id]

    container = MagicMock(attrs={"Config": {"Labels": {"diavlos.handle": handle_id}}})
    container.name = f"diavlos-{handle_id}"
    docker_host.containers.get.side_effect = None
    docker_host.containers.get.return_value = container
    await diavlos.release_incomplete_session(handle_id)

    container.remove.assert_called_once()
    assert diavlos.list_handles(include_incomplete=True) == []


async def test_docker_daemon_lost_after_a_cancellation(docker_host: MagicMock) -> None:
    started, lose = threading.Event(), threading.Event()

    def run(*_args: object, **_kwargs: object) -> None:
        started.set()
        lose.wait(10)
        msg = "connection aborted"
        raise requests.exceptions.ConnectionError(msg)

    docker_host.containers.run.side_effect = run
    diavlos = Diavlos(LocalTransport(), SessionFactory())
    creation = asyncio.create_task(diavlos.create_session("docker", image="debian"))
    await asyncio.to_thread(started.wait, 10)
    creation.cancel()
    await asyncio.sleep(0)
    lose.set()

    with pytest.raises(asyncio.CancelledError):
        await creation
    assert len(diavlos.list_handles(include_incomplete=True)) == 1


async def test_docker_daemon_refuses_the_container(docker_host: MagicMock) -> None:
    docker_host.containers.run.side_effect = docker.errors.APIError("409", explanation="no space")

    with pytest.raises(NoUsableToolError) as caught:
        await Diavlos(LocalTransport(), SessionFactory()).create_auto_session(
            workspace="/w", **ISOLATED
        )

    assert "no space" in dict(caught.value.reasons)["docker"]


async def test_docker_name_taken(docker_host: MagicMock) -> None:
    docker_host.containers.run.side_effect = docker.errors.APIError(
        "409",
        response=MagicMock(status_code=409),
        explanation='Conflict. The container name "/mine" is already in use by container "1"',
    )

    with pytest.raises(SessionNameError, match="already in use"):
        await Diavlos(LocalTransport(), SessionFactory()).create_auto_session(
            workspace="/w", name="mine", **ISOLATED
        )
