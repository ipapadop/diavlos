# SPDX-License-Identifier: Apache-2.0
import contextlib
import shlex
import shutil
import uuid
from pathlib import Path

import pytest

from diavlos.exceptions import SessionTimeoutError, TransportError
from diavlos.registry import SessionRegistry
from diavlos.runtime import RuntimeStatus
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.session import SessionFactory, TmuxSession
from diavlos.session_root import session_root_path
from diavlos.session_type import SessionType
from diavlos.transport import SSHTransport, Transport
from tests import waiting

from .. import support

pytestmark = [pytest.mark.integration, pytest.mark.tmux]


@pytest.mark.parametrize(
    "transport_fixture",
    [
        pytest.param("local_tmux_transport", marks=pytest.mark.local, id="local"),
        pytest.param("ssh_tmux_transport", marks=pytest.mark.ssh, id="ssh"),
    ],
)
async def test_tmux_lifecycle(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    host = transport.host if isinstance(transport, SSHTransport) else None
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    workspace = f"/tmp/diavlos-integration-{token}"
    result_path = f"{workspace}/result.txt"
    baseline_registry_ids = set(isolated_registry.list_sessions())

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await transport.run(f"tmux kill-session -t {shlex.quote(session_name)}")
        with contextlib.suppress(Exception):
            new_handle_ids = set(isolated_registry.list_sessions()) - baseline_registry_ids
            for handle_id in new_handle_ids:
                isolated_registry.delete_session(handle_id)
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    created = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=host,
        session_name=session_name,
        workspace=workspace,
    )
    assert isinstance(created, TmuxSession)
    assert await transport.run(f"tmux has-session -t {shlex.quote(session_name)}") == ""
    assert created.handle_id in isolated_registry.list_sessions()

    await created.run_cmd(f"printf {token} > {result_path}")

    async def wrote_result() -> bool:
        return await transport.run(f"test -f {shlex.quote(result_path)} && printf yes") == "yes"

    await waiting.wait_until(wrote_result, description="tmux command output")
    assert await transport.run(f"cat {shlex.quote(result_path)}") == token
    assert (await created.get_context())["home"] == (await transport.run("cd && pwd")).strip()

    stored = isolated_registry.get_session(created.handle_id)
    assert stored is not None
    assert stored["data"]["host"] == host
    rebuilt = await SessionFactory().rebuild(
        stored["type"], stored["data"], transport, isolated_registry
    )
    assert isinstance(rebuilt, TmuxSession)
    assert rebuilt.session_name == session_name
    assert rebuilt.host == host

    await rebuilt.terminate()
    assert rebuilt.handle_id not in isolated_registry.list_sessions()
    with pytest.raises(TransportError):
        await transport.run(f"tmux has-session -t {shlex.quote(session_name)}")


@pytest.mark.local
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        pytest.param("report semicolon;", "semicolon", id="trailing-semicolon"),
        pytest.param("report escaped\\;", "escaped;", id="trailing-escaped-semicolon"),
        pytest.param("Enter", "ran", id="key-name"),
        pytest.param("-l", "ran", id="option"),
    ],
)
async def test_run_cmd_is_verbatim(
    local_tmux_transport: Transport,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
    command: str,
    expected: str,
) -> None:
    """A command reaches the shell even if tmux has its own meaning for the text."""
    result = tmp_path / "result"
    for name in ("report", "Enter", "-l"):
        program = tmp_path / name
        program.write_text(f'#!/bin/sh\nprintf %s "${{1:-ran}}" > {shlex.quote(str(result))}\n')
        program.chmod(0o755)
    session = await TmuxSession.create(
        local_tmux_transport,
        isolated_registry,
        session_name=f"diavlos-{uuid.uuid4().hex}",
        workspace=str(tmp_path),
    )
    try:
        await session.run_cmd(f"PATH={shlex.quote(str(tmp_path))}:$PATH")
        await session.run_cmd(command)
        await waiting.wait_until(
            lambda: result.exists() and result.read_text() == expected,
            description=f"output of {command!r}",
        )
    finally:
        await session.terminate()


@pytest.mark.local
@pytest.mark.parametrize("name", ["a#(touch marker)", "b#{session_name}", "c;", "d#[fg=red]"])
async def test_workspace_is_verbatim(
    local_tmux_transport: Transport,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    """A path that tmux expanded as a format could run a command."""
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / name
    workspace.mkdir()
    session = await TmuxSession.create(
        local_tmux_transport,
        isolated_registry,
        session_name=f"diavlos-{uuid.uuid4().hex}",
        workspace=str(workspace),
    )
    try:
        result = await session.exec_cmd("pwd", timeout=10)
    finally:
        await session.terminate()

    assert result.stdout.strip() == str(workspace)
    assert [path.name for path in tmp_path.rglob("*")] == [name]


@pytest.mark.parametrize(
    "transport_fixture",
    [
        pytest.param("local_tmux_transport", marks=pytest.mark.local, id="local"),
        pytest.param("ssh_tmux_transport", marks=pytest.mark.ssh, id="ssh"),
    ],
)
async def test_exec_cmd(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    isolated_registry: SessionRegistry,
) -> None:
    transport: Transport = request.getfixturevalue(transport_fixture)
    host = transport.host if isinstance(transport, SSHTransport) else None
    session_name, workspace = support.tmux_names(request, transport)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        host=host,
        session_name=session_name,
        workspace=workspace,
    )
    assert isinstance(session, TmuxSession)
    session_root = shlex.quote(str(session_root_path(session.handle_id)))

    async def remove_root() -> None:
        # The session root of this test holds no mount.
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf -- {session_root}")

    support.add_finalizer(request, remove_root)
    assert (
        await transport.run(f'find {session_root} -prune -type d -user "$(id -u)" -perm 700')
    ).strip() == str(session_root_path(session.handle_id))

    # `exit` in a sourced command would end the session's shell, as typing it would,
    # so a subshell is how a test asks for a specific non-zero status.
    result = await session.exec_cmd("printf out; printf err >&2; (exit 3)")
    assert (result.exit_code, result.stdout, result.stderr) == (3, "out", "err")

    # Sourcing the script keeps the command in the session's own shell, so what it
    # changes is still there for the next one.
    await session.exec_cmd(f"cd {shlex.quote(workspace)}")
    assert (await session.exec_cmd("pwd")).stdout.strip() == workspace

    # A directory or environment of its own is the command's alone, and so is its `exit`.
    scoped = await session.exec_cmd('pwd; echo "$A"; exit 3', cwd="/", env={"A": "it's $HOME"})
    assert (scoped.exit_code, scoped.stdout) == (3, "/\nit's $HOME\n")
    assert (await session.exec_cmd('pwd; echo "${A-unset}"')).stdout == f"{workspace}\nunset\n"
    missing = await session.exec_cmd("echo ran", cwd=f"{workspace}/missing")
    assert (missing.ok, missing.stdout) == (False, "")

    # A command that asks for input gets none, so it can't take the next command as its answer.
    prompt = await session.exec_cmd('read answer; echo "[$answer]"', timeout=10)
    assert prompt.stdout == "[]\n"
    assert (await session.exec_cmd("echo next", timeout=10)).stdout == "next\n"

    await session.run_cmd(f"printf 'captured-{session_name}\\n'")
    assert f"captured-{session_name}" in await session.capture_output()

    with pytest.raises(SessionTimeoutError):
        await session.exec_cmd("sleep 30", timeout=0.5)

    await session.interrupt()
    # Before 4.0, as on macOS, bash goes on with the rest of a list after Ctrl+C.
    version = (await session.exec_cmd('echo "${BASH_VERSION-}"', timeout=10)).stdout
    await support.check_interrupt(session, workspace, stops_lists=not version.startswith("3."))

    await session.terminate()
    with pytest.raises(TransportError):
        await transport.run(f"test -e {session_root}")


@pytest.mark.local
async def test_absolute_executable_path(
    request: pytest.FixtureRequest,
    local_tmux_transport: Transport,
    isolated_registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pointing the runtime at a known path drives the real binary end to end."""
    resolved = shutil.which("tmux")
    assert resolved is not None
    monkeypatch.setattr(TmuxRuntime, "executable", resolved)

    transport = local_tmux_transport
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    workspace = f"/tmp/diavlos-integration-{token}"

    async def cleanup() -> None:
        with contextlib.suppress(Exception):
            await transport.run(
                f"{shlex.quote(resolved)} kill-session -t {shlex.quote(session_name)}"
            )
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        session_name=session_name,
        workspace=workspace,
    )
    assert isinstance(session, TmuxSession)

    assert (await session.exec_cmd("printf marker")).stdout == "marker"
    assert await session.runtime_status() is RuntimeStatus.PRESENT

    # exec_cmd captures its output instead of leaving it on the pane, so the scrollback is
    # asserted through a command that writes to the terminal.
    await session.run_cmd("printf 'in-pane\\n'")

    async def in_pane() -> bool:
        return "in-pane" in await session.capture_output()

    await waiting.wait_until(in_pane, description="the pane showing a sent command's output")

    await session.terminate()
    assert isolated_registry.get_session(session.handle_id) is None


@pytest.mark.local
async def test_name_prefix_is_not_targeted(
    request: pytest.FixtureRequest,
    local_tmux_transport: Transport,
    isolated_registry: SessionRegistry,
) -> None:
    """Once its session exits, Diavlos must not reach a caller session its name prefixes."""
    transport = local_tmux_transport
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    decoy_name = f"{session_name}shop"
    workspace = f"/tmp/diavlos-integration-{token}"

    async def tmux(subcommand: str, name: str) -> str:
        return await transport.run(f"tmux {subcommand} {shlex.quote('=' + name)}")

    async def cleanup() -> None:
        for name in (session_name, decoy_name):
            with contextlib.suppress(Exception):
                await tmux("kill-session -t", name)
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        session_name=session_name,
        workspace=workspace,
    )
    assert isinstance(session, TmuxSession)
    # The decoy goes first: killing the server's last session makes it exit, and a
    # new-session racing that exit fails with "server exited unexpectedly".
    await transport.run(f"tmux new-session -d -s {shlex.quote(decoy_name)}")
    await tmux("kill-session -t", session_name)

    assert await session.runtime_status() is RuntimeStatus.ABSENT
    with pytest.raises(TransportError):
        await session.run_cmd("true")
    with pytest.raises(TransportError):
        await session.capture_output()
    await session.terminate()

    assert await tmux("has-session -t", decoy_name) == ""


@pytest.mark.local
@pytest.mark.parametrize("other_tag", ["", "other-handle"], ids=["untagged", "other-handle"])
async def test_untagged_session_is_spared(
    request: pytest.FixtureRequest,
    local_tmux_transport: Transport,
    isolated_registry: SessionRegistry,
    other_tag: str,
) -> None:
    """Once its session exits, Diavlos must not reach a new session that took its name."""
    transport = local_tmux_transport
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    keeper_name = f"diavlos-keeper-{token}"
    workspace = f"/tmp/diavlos-integration-{token}"

    async def tmux(subcommand: str, name: str, *args: str) -> str:
        rest = f" {shlex.join(args)}" if args else ""
        return await transport.run(f"tmux {subcommand} {shlex.quote('=' + name)}{rest}")

    async def cleanup() -> None:
        for name in (session_name, keeper_name):
            with contextlib.suppress(Exception):
                await tmux("kill-session -t", name)
        with contextlib.suppress(Exception):
            await transport.run(f"rm -rf {shlex.quote(workspace)}")

    support.add_finalizer(request, cleanup)
    await transport.run(f"mkdir -p {shlex.quote(workspace)}")
    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        isolated_registry,
        session_name=session_name,
        workspace=workspace,
    )
    assert isinstance(session, TmuxSession)
    assert (
        await tmux("display-message -p -t", f"{session_name}:", "#{@diavlos-handle}")
    ).strip() == (session.handle_id)
    # The keeper goes first: killing the server's last session makes it exit, and a
    # new-session racing that exit fails with "server exited unexpectedly".
    await transport.run(f"tmux new-session -d -s {shlex.quote(keeper_name)}")
    await tmux("kill-session -t", session_name)
    await transport.run(f"tmux new-session -d -s {shlex.quote(session_name)}")
    if other_tag:
        await tmux("set-option -t", f"{session_name}:", "@diavlos-handle", other_tag)
    stored = isolated_registry.get_session(session.handle_id)
    assert stored is not None
    rebuilt = await SessionFactory().rebuild(
        stored["type"], stored["data"], transport, isolated_registry
    )

    assert await rebuilt.runtime_status() is RuntimeStatus.ABSENT
    with pytest.raises(TransportError):
        await rebuilt.run_cmd("true")
    with pytest.raises(TransportError):
        await rebuilt.capture_output()
    await rebuilt.terminate()

    assert await tmux("has-session -t", session_name) == ""
    assert isolated_registry.get_session(session.handle_id) is None
