# SPDX-License-Identifier: Apache-2.0
"""Every program Diavlos runs is named by one class variable that can be repointed."""

from contextlib import suppress
from unittest.mock import MagicMock, patch

import pytest

from diavlos.command import Command
from diavlos.exceptions import MountConfigurationError, SessionSetupError
from diavlos.forward import ForwardManager, ForwardSpec, ResolvedForward
from diavlos.mount import MountAccess, MountSpec, ResolvedMount, SSHFSConfig
from diavlos.mount.sshfs import SSHFSProvider
from diavlos.registry import SessionRegistry
from diavlos.runtime.docker import DockerRuntime
from diavlos.runtime.dtach import DtachRuntime, DtachStartCommand
from diavlos.runtime.tmux import TmuxConnection, TmuxRuntime
from diavlos.session import DockerSession, DtachSession, TmuxSession
from diavlos.transport import SSHTransport, Transport
from tests.unit.fakes import active_record, registry_mock


def _rendered(transport: MagicMock) -> str:
    """Every command a fake transport was handed, as one searchable string."""
    calls = [*transport.run.call_args_list, *transport.interactive.call_args_list]
    return "\n".join(
        argument.render() if isinstance(argument, Command) else str(argument)
        for call in calls
        for argument in call.args
    )


def _connection(transport: MagicMock) -> TmuxConnection:
    return TmuxConnection(transport, "handle")


def _tmux_session(transport: MagicMock) -> TmuxSession:
    return TmuxSession(
        transport,
        handle_id="handle",
        host=None,
        session_name="work",
        workspace="/w",
        registry=registry_mock(),
    )


async def test_tmux_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """One assignment repoints creation, inspection, and teardown together."""
    monkeypatch.setattr(TmuxRuntime, "executable", "/opt/bin/tmux")
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "1"
    runtime = TmuxRuntime(transport, registry_mock(), session_name="w", workspace="/w")

    await runtime.preflight()
    await runtime.acquire("handle", [])
    await TmuxRuntime.kill(_connection(transport), "w")

    rendered = _rendered(transport)
    assert "/opt/bin/tmux has-session" in rendered
    assert "/opt/bin/tmux new-session" in rendered
    assert "/opt/bin/tmux kill-session" in rendered
    assert "\ntmux " not in rendered


async def test_tmux_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(TmuxRuntime, "executable", "/opt/bin/tmux")
    monkeypatch.setattr(TmuxRuntime, "timeout_executable", "/usr/bin/timeout")
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "__DIAVLOS_TMUX_PRESENT__"

    await TmuxRuntime.probe(_connection(transport), "work")

    assert "/usr/bin/timeout 5 /opt/bin/tmux -u display-message" in _rendered(transport)


async def test_tmux_session_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session runs the backend its runtime names, not a second copy of the default."""
    monkeypatch.setattr(TmuxRuntime, "executable", "/opt/bin/tmux")
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""
    session = _tmux_session(transport)

    await session.run_cmd("true")
    await session.capture_output(lines=10)
    await session.interactive_shell()

    rendered = _rendered(transport)
    assert "/opt/bin/tmux send-keys" in rendered
    assert "/opt/bin/tmux capture-pane" in rendered
    assert "/opt/bin/tmux attach" in rendered


async def test_tmux_runtime_subclass() -> None:
    """Overriding by subclass works, so one process can drive two installations."""

    class VendoredTmux(TmuxRuntime):
        executable = "/opt/vendored/tmux"

    transport = MagicMock(spec=Transport)
    await VendoredTmux.kill(_connection(transport), "work")

    assert "/opt/vendored/tmux kill-session" in _rendered(transport)
    assert TmuxRuntime.executable == "tmux"


async def test_dtach_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(DtachRuntime, "executable", "/opt/bin/dtach")
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "absent"
    runtime = DtachRuntime(transport, SessionRegistry(), workspace="/w")

    assert (
        "/opt/bin/dtach -n /tmp/s.sock"
        in DtachStartCommand(
            "/tmp/s.sock", "/tmp/s.fifo", "/bin/sh", None, runtime.executable
        ).render()
    )
    assert (
        "/opt/bin/dtach -a /tmp/diavlos-session-handle/dtach/socket"
        in await _dtach_attach_command()
    )


async def _dtach_attach_command() -> str:
    """Render the command a dtach session attaches with."""
    transport = MagicMock(spec=Transport)
    session = DtachSession(
        transport,
        handle_id="handle",
        host=None,
        workspace="/w",
        registry=registry_mock(),
    )
    await session.interactive_shell()
    return _rendered(transport)


async def test_dtach_process_pattern(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A renamed binary must still be found by the pattern that hunts its process."""
    monkeypatch.setattr(DtachRuntime, "executable", "/opt/bin/dtach2")
    monkeypatch.setattr(DtachRuntime, "pgrep_executable", "/usr/bin/pgrep")
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "__DIAVLOS_DTACH_ABSENT__"

    await DtachRuntime.probe(transport, "/tmp/s.sock")
    await DtachRuntime.kill(transport, "/tmp/s.sock")

    rendered = _rendered(transport)
    assert "/usr/bin/pgrep -f" in rendered
    assert "[d]tach2 -n" in rendered
    assert "[d]tach -n" not in rendered


def test_bare_name_pattern() -> None:
    """The default stays byte-identical, so a session started earlier is still found."""
    assert DtachRuntime._process_pattern("/tmp/s.sock") == (
        r"(^|/)[d]tach -n /tmp/s\.sock([[:space:]]|$)"
    )


async def test_docker_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK drives the daemon, but the session still shells out for exec and cp."""
    monkeypatch.setattr(DockerRuntime, "executable", "/opt/bin/docker")
    transport = MagicMock(spec=Transport)
    session = DockerSession(
        transport,
        handle_id="handle",
        host=None,
        container_id="abc",
        image="alpine",
        docker_client=MagicMock(),
        registry=registry_mock(**{"get_session.return_value": active_record("handle")}),
    )

    await session.interactive_shell()
    await session.sync_local_to_remote("/tmp/file", "/inside")

    rendered = _rendered(transport)
    assert "/opt/bin/docker exec -it abc" in rendered
    assert "/opt/bin/docker cp" in rendered


async def test_ssh_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SSHTransport, "executable", "/opt/bin/ssh")
    monkeypatch.setattr(SSHTransport, "scp_executable", "/opt/bin/scp")
    transport = SSHTransport("user@host", multiplex=False)

    with patch("diavlos.transport.ssh_transport.run_process") as run:
        run.return_value = MagicMock(stdout="")
        await transport.run("true")
        await transport.interactive("true")
        await transport.push("/tmp/file", "/remote")

    invoked = [call.args[0][0] for call in run.call_args_list]
    assert invoked == ["/opt/bin/ssh", "/opt/bin/ssh", "/opt/bin/scp"]


async def test_port_forwards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One ssh serves the library, so a forward needs no override of its own."""
    monkeypatch.setattr(SSHTransport, "executable", "/opt/bin/ssh")
    runner = MagicMock(spec=Transport)
    runner.run.return_value = ""
    manager = ForwardManager("user@host", SessionRegistry(), "missing-handle", runner)
    forward = ResolvedForward(ForwardSpec(remote_port=80), 8080, "/run/fwd")

    await manager.start([forward])
    await manager.health_all([forward])

    rendered = _rendered(runner)
    assert "/opt/bin/ssh -M -S /run/fwd" in rendered
    assert "/opt/bin/ssh -F /dev/null -S /run/fwd -O check" in rendered


async def test_sshfs_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SSHFSProvider, "executable", "/opt/bin/sshfs")
    monkeypatch.setattr(SSHFSProvider, "findmnt_executable", "/opt/bin/findmnt")
    monkeypatch.setattr(SSHFSProvider, "timeout_executable", "/opt/bin/timeout")
    monkeypatch.setattr(SSHFSProvider, "stat_executable", "/opt/bin/stat")
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "__DIAVLOS_MOUNT_ABSENT__"
    provider = SSHFSProvider(transport, SSHFSConfig("caller"))
    mount = ResolvedMount(MountSpec("/src", "/dst", MountAccess.READ_ONLY), "/dst")

    await provider.mount(mount)
    await provider.health("/dst")

    rendered = _rendered(transport)
    assert "/opt/bin/sshfs -o BatchMode=yes" in rendered
    assert "/opt/bin/findmnt -rn -o SOURCE --mountpoint /dst" in rendered


async def test_sshfs_capability_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A destination is checked for the programs Diavlos will actually run."""
    monkeypatch.setattr(SSHFSProvider, "executable", "/opt/bin/sshfs")
    monkeypatch.setattr(SSHFSProvider, "unmount_executables", ("/opt/bin/fusermount3",))
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""
    provider = SSHFSProvider(transport, SSHFSConfig("caller"))

    with pytest.raises(Exception, match="missing required SSHFS capability"):
        await provider.check_capabilities()

    rendered = _rendered(transport)
    assert "command -v /opt/bin/sshfs" in rendered
    assert "command -v /opt/bin/fusermount3" in rendered


async def test_sshfs_unmount_prefers_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        SSHFSProvider, "unmount_executables", ("/opt/bin/fusermount3", "/opt/bin/fusermount")
    )
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""
    provider = SSHFSProvider(transport, SSHFSConfig("caller"))

    await provider.unmount("/dst", "diavlos-" + "0" * 32)

    rendered = _rendered(transport)
    assert "command -v /opt/bin/fusermount3" in rendered
    assert "/opt/bin/fusermount3 -u -- /dst" in rendered
    assert "/opt/bin/fusermount -u -- /dst" in rendered


async def test_sshfs_unmount_single_program(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A destination with one FUSE unmount program must still be releasable."""
    monkeypatch.setattr(SSHFSProvider, "unmount_executables", ("/opt/bin/fusermount3",))
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""
    provider = SSHFSProvider(transport, SSHFSConfig("caller"))

    await provider.unmount("/dst", "diavlos-" + "0" * 32)

    rendered = _rendered(transport)
    assert "; then /opt/bin/fusermount3 -u -- /dst; else /sbin/umount -- /dst; fi" in rendered


async def test_sshfs_unmount_falls_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More than two programs must all be tried, in the order they are configured."""
    monkeypatch.setattr(SSHFSProvider, "unmount_executables", ("first", "second", "third"))
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""
    provider = SSHFSProvider(transport, SSHFSConfig("caller"))

    await provider.unmount("/dst", "diavlos-" + "0" * 32)

    rendered = _rendered(transport)
    programs = ("first", "second", "third")
    looked_for = [rendered.index(f"command -v {name}") for name in programs]
    assert looked_for == sorted(looked_for)
    assert "then third -u -- /dst; else /sbin/umount -- /dst; fi" in rendered


async def test_sshfs_mount_without_unmount_program(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mount that no program can release must not be made."""
    monkeypatch.setattr(SSHFSProvider, "unmount_executables", ())
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport, SSHFSConfig("caller"))

    with pytest.raises(MountConfigurationError, match="No FUSE unmount program is configured"):
        await provider.mount(ResolvedMount(MountSpec("/src", "/dst"), "/dst"))
    transport.run.assert_not_called()


async def test_sshfs_unmount_without_program(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty configuration must be reported, not rendered as a broken snippet."""
    monkeypatch.setattr(SSHFSProvider, "unmount_executables", ())
    provider = SSHFSProvider(MagicMock(spec=Transport), SSHFSConfig("caller"))

    with pytest.raises(MountConfigurationError, match="No FUSE unmount program is configured"):
        await provider.unmount("/dst", "diavlos-" + "0" * 32)


@pytest.mark.parametrize(
    ("target", "attribute", "invoke"),
    [
        (TmuxRuntime, "executable", lambda t: TmuxRuntime.kill(_connection(t), "work")),
        (TmuxRuntime, "executable", lambda t: TmuxRuntime.probe(_connection(t), "work")),
        (
            TmuxRuntime,
            "timeout_executable",
            lambda t: TmuxRuntime.probe(_connection(t), "work"),
        ),
        (
            DtachRuntime,
            "pkill_executable",
            lambda t: DtachRuntime.kill_process_sessions(t, [1]),
        ),
        (DtachRuntime, "pgrep_executable", lambda t: DtachRuntime.probe(t, "/s.sock")),
        (DtachRuntime, "timeout_executable", lambda t: DtachRuntime.probe(t, "/s.sock")),
    ],
)
async def test_paths_with_spaces_are_quoted(
    monkeypatch: pytest.MonkeyPatch,
    target: type,
    attribute: str,
    invoke: object,
) -> None:
    """A program at a path with a space must not be split into program and argument."""
    monkeypatch.setattr(target, attribute, "/opt/dev tools/bin/prog")
    transport = MagicMock(spec=Transport)
    transport.run.return_value = ""
    with suppress(SessionSetupError):
        await invoke(transport)  # type: ignore[operator]

    rendered = _rendered(transport)
    assert "'/opt/dev tools/bin/prog'" in rendered
    assert "/opt/dev tools/bin/prog " not in rendered
