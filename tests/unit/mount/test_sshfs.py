# SPDX-License-Identifier: Apache-2.0
"""Tests for destination-host SSHFS mount operations."""

import contextlib
import logging
import shutil
import signal
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from diavlos.exceptions import (
    MountCleanupError,
    MountConfigurationError,
    MountRecoveryError,
    MountSetupError,
    TransportError,
)
from diavlos.mount import MountAccess, MountHealth, MountSpec, ResolvedMount, SSHFSConfig
from diavlos.mount.sshfs import SSHFSProvider
from diavlos.transport import Transport
from tests.processes import end_session, linux_commands
from tests.unit.fakes import SHELLS

TAG = "diavlos-0123456789abcdef0123456789abcdef"
OTHER_TAG = "diavlos-fedcba9876543210fedcba9876543210"
# A remote login shell may be any of these; the ones not installed are skipped.


def _linux_part(transport: MagicMock) -> str:
    """Return the part of the last mount command that a host with `fusermount` runs."""
    return transport.run.call_args.args[0].rpartition("; else ")[2].removesuffix("; fi")


def _capabilities(*programs: str) -> str:
    return "".join(f"__DIAVLOS_CAPABILITY__:{program}\n" for program in programs)


async def test_mount_command() -> None:
    """Catch an SSHFS mount that can prompt or grants write access by default."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(
        transport,
        SSHFSConfig(
            "alice@caller",
            port=2200,
            identity_file="/keys/id",
            known_hosts_file="/keys/known_hosts",
            options=("reconnect", "ServerAliveInterval=15"),
        ),
    )

    await provider.mount(
        ResolvedMount(MountSpec("/src path", "/target path"), "/target path", tag=TAG)
    )

    assert _linux_part(transport) == (
        "sshfs -o BatchMode=yes -o StrictHostKeyChecking=yes "
        "-o NoHostAuthenticationForLocalhost=no -o VerifyHostKeyDNS=no "
        "-o IdentityFile=/keys/id -o IdentitiesOnly=yes "
        "-o UserKnownHostsFile=/keys/known_hosts -o GlobalKnownHostsFile=/dev/null -p 2200 "
        f"-o ro -o fsname={TAG} -o reconnect -o ServerAliveInterval=15 "
        "'alice@caller:/src path' '/target path'"
    )


async def test_mount_checks_host_key() -> None:
    """Catch leaving host-key trust to the destination's ssh_config, such as accept-new."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target", tag=TAG))

    assert _linux_part(transport) == (
        "sshfs -o BatchMode=yes -o StrictHostKeyChecking=yes "
        "-o NoHostAuthenticationForLocalhost=no -o VerifyHostKeyDNS=no "
        f"-p 22 -o ro -o fsname={TAG} alice@caller:/source /target"
    )


@pytest.mark.parametrize(
    ("source_host", "operand"),
    [
        ("2001:db8::5", "'[2001:db8::5]:/source'"),
        ("alice@2001:db8::5", "'alice@[2001:db8::5]:/source'"),
        ("alice@[2001:db8::5]", "'alice@[2001:db8::5]:/source'"),
    ],
)
async def test_mount_brackets_ipv6_source_host(source_host: str, operand: str) -> None:
    """Catch sshfs ending a bare IPv6 source host at its first colon."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport, SSHFSConfig(source_host))

    await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target"))

    assert _linux_part(transport).endswith(f" {operand} /target")


async def test_mount_renders_read_write_access() -> None:
    """Catch a writable mount rendered with the read-only SSHFS option."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    await provider.mount(
        ResolvedMount(
            MountSpec("/source", "/target", MountAccess.READ_WRITE),
            "/target",
        )
    )

    assert "-o rw" in transport.run.call_args.args[0]


@pytest.mark.parametrize(
    "option",
    [
        "NoHostAuthenticationForLocalhost=yes",
        "ssh_command=ssh",
        "StrictHostKeyChecking=no",
        "unrelated=yes",
    ],
)
async def test_mount_rejects_unsafe_options(
    option: str,
) -> None:
    """Catch options that bypass host checks or exceed the provider's v1 surface."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller", options=(option,)))

    with pytest.raises(MountConfigurationError):
        await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target"))

    transport.run.assert_not_called()


async def test_provider_without_configuration() -> None:
    """Release needs only the mount path, so it must not need a configuration."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport)

    await provider.unmount("/target", TAG)
    assert "fusermount3 -u -- /target" in transport.run.call_args.args[0]

    transport.reset_mock()
    with pytest.raises(MountConfigurationError, match="SSHFSConfig"):
        await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target"))
    transport.run.assert_not_called()


async def test_mount_options_ignore_case() -> None:
    """Catch rejecting a safe option merely because its name uses a different case."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(
        transport,
        SSHFSConfig("alice@caller", options=("serveraliveinterval=15", "KERNEL_CACHE")),
    )

    await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target"))

    assert "-o serveraliveinterval=15 -o KERNEL_CACHE" in transport.run.call_args.args[0]


@pytest.mark.parametrize("timeout", [0, -1, 1.5, True])
def test_stat_timeout_validation(timeout) -> None:
    """Catch a health timeout that cannot form a safe timeout command argument."""
    with pytest.raises(MountConfigurationError, match="positive integer"):
        SSHFSProvider(
            MagicMock(spec=Transport), SSHFSConfig("alice@caller"), stat_timeout_seconds=timeout
        )


async def test_required_capabilities() -> None:
    """Catch accepting a destination that lacks a required SSHFS prerequisite."""
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "__DIAVLOS_CAPABILITY__:sshfs\n__DIAVLOS_CAPABILITY__:findmnt\n"
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    with pytest.raises(MountSetupError, match="timeout"):
        await provider.check_capabilities()

    assert "command -v" in transport.run.call_args.args[0]
    assert "__DIAVLOS_CAPABILITY__" in transport.run.call_args.args[0]


async def test_mount_without_fusermount_needs_consent() -> None:
    """Every user of a Mac can read a FUSE-T mount, even a file that only its owner can read."""
    transport = MagicMock(spec=Transport)
    transport.run.return_value = _capabilities(
        "sshfs", "timeout", "findmnt", "stat", "/sbin/umount"
    )
    config = SSHFSConfig("alice@caller", options=("allow_root",))

    with pytest.raises(MountSetupError, match="allow_other"):
        await SSHFSProvider(transport, config).check_capabilities()


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("system", "programs", "missing"),
    [
        ("Darwin", ["sshfs"], None),
        ("Darwin", [], "sshfs"),
        ("Linux", ["sshfs", "findmnt", "fusermount"], None),
        ("Linux", ["sshfs", "fusermount"], "findmnt"),
        # Only on macOS can a user unmount with `umount`.
        ("Linux", ["sshfs", "findmnt"], "unmount"),
    ],
)
async def test_capabilities_have_replacements(
    tmp_path: Path, shell: str, system: str, programs: list[str], missing: str | None
) -> None:
    """A program can be missing only if its replacement works on that host."""
    (tmp_path / "uname").write_text(f"#!/bin/sh\necho {system}\n")
    for name in ("uname", "stat", "timeout", *programs):
        (tmp_path / name).touch()
        (tmp_path / name).chmod(0o700)
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = lambda command: (
        subprocess.run(
            [str(shutil.which(shell)), "-c", command],
            check=True,
            capture_output=True,
            text=True,
            env={"PATH": str(tmp_path)},
        ).stdout
    )
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller", options=("allow_other",)))

    with pytest.raises(MountSetupError, match=missing) if missing else contextlib.nullcontext():
        await provider.check_capabilities()


async def test_mount_without_fusermount() -> None:
    """FUSE-T names a mount by its volume name, and its sshfs hangs if it can't connect."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target", tag=TAG))

    command = transport.run.call_args.args[0]
    assert "; timeout 30 sshfs -o BatchMode=yes " in command
    assert f" -o volname={TAG} alice@caller:/source /target && if [ " in command


async def test_unmount_without_fusermount_retries_while_busy() -> None:
    transport = MagicMock(spec=Transport)
    busy = TransportError("umount(/target): Resource busy -- try 'diskutil unmount'")
    transport.run.side_effect = [busy, ""]

    await SSHFSProvider(transport).unmount("/target", TAG)

    assert transport.run.call_count == 2
    assert "else /sbin/umount -- /target; fi" in transport.run.call_args.args[0]


async def test_prefers_fusermount3() -> None:
    """Catch choosing the legacy unmount tool when fusermount3 is available."""
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = [
        (
            "__DIAVLOS_CAPABILITY__:sshfs\n"
            "__DIAVLOS_CAPABILITY__:timeout\n"
            "__DIAVLOS_CAPABILITY__:findmnt\n"
            "__DIAVLOS_CAPABILITY__:stat\n"
            "__DIAVLOS_CAPABILITY__:fusermount3\n"
            "__DIAVLOS_CAPABILITY__:fusermount"
        ),
        "",
    ]
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    await provider.check_capabilities()
    await provider.unmount("/target path", TAG)

    assert (
        "]; then fusermount3 -u -- '/target path'; else printf" in transport.run.call_args.args[0]
    )


async def test_fusermount3_alone_is_enough() -> None:
    """Catch a successful preferred-tool probe made to fail by the missing fallback."""
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = [
        (
            "__DIAVLOS_CAPABILITY__:sshfs\n"
            "__DIAVLOS_CAPABILITY__:timeout\n"
            "__DIAVLOS_CAPABILITY__:findmnt\n"
            "__DIAVLOS_CAPABILITY__:stat\n"
            "__DIAVLOS_CAPABILITY__:fusermount3"
        ),
        "",
    ]
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    await provider.check_capabilities()
    await provider.unmount("/target", TAG)

    assert transport.run.call_args_list[0].args[0].endswith("; :")
    assert "]; then fusermount3 -u -- /target; else printf" in transport.run.call_args.args[0]


@pytest.mark.parametrize(
    ("mount_state", "probe_state", "expected"),
    [
        ("absent", None, MountHealth.ABSENT),
        ("mounted", "ok", MountHealth.HEALTHY),
        ("mounted", "stale", MountHealth.STALE),
    ],
)
async def test_health_classifies_mounts(
    mount_state: str,
    probe_state: str | None,
    expected: MountHealth,
) -> None:
    """Catch mount health that confuses absence, accessible mounts, and stale mounts."""
    transport = MagicMock(spec=Transport)
    mount_output = (
        "__DIAVLOS_MOUNT_ABSENT__\n" if mount_state == "absent" else "__DIAVLOS_MOUNT_PRESENT__\n"
    )
    transport.run.side_effect = [
        mount_output,
        "__DIAVLOS_STAT_HEALTHY__\n" if probe_state == "ok" else "__DIAVLOS_STAT_STALE__\n",
    ]
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"), stat_timeout_seconds=7)

    assert await provider.health("/target path") is expected
    state_command = transport.run.call_args_list[0].args[0]
    assert "findmnt -rn -o SOURCE --mountpoint '/target path'" in state_command
    assert "__DIAVLOS_MOUNT_PRESENT__" in transport.run.call_args_list[0].args[0]
    assert 'exit "$findmnt_status"' in transport.run.call_args_list[0].args[0]
    if mount_state == "absent":
        assert transport.run.call_count == 1
    else:
        assert "timeout 7 stat -- '/target path'" in transport.run.call_args_list[1].args[0]


@pytest.mark.parametrize(
    ("method", "error", "exception_type"),
    [
        ("check_capabilities", TransportError("offline"), MountSetupError),
        ("mount", TransportError("offline"), MountSetupError),
        ("health", TransportError("offline"), MountRecoveryError),
        ("stop_unfinished", TransportError("offline"), MountCleanupError),
        ("unmount", TransportError("offline"), MountCleanupError),
    ],
)
async def test_operations_wrap_transport_failures(
    method: str,
    error: TransportError,
    exception_type: type[Exception],
) -> None:
    """Catch a provider operation that leaks transport-specific failures to callers."""
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = error
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    with pytest.raises(exception_type) as excinfo:
        if method == "check_capabilities":
            await provider.check_capabilities()
        elif method == "mount":
            await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target"))
        elif method == "health":
            await provider.health("/target")
        elif method == "stop_unfinished":
            await provider.stop_unfinished(TAG)
        else:
            await provider.unmount("/target", TAG)

    assert excinfo.value.__cause__ is error


async def test_stat_is_required() -> None:
    """Without stat, health checks would report every healthy mount as stale."""
    transport = MagicMock(spec=Transport)
    transport.run.return_value = (
        "__DIAVLOS_CAPABILITY__:sshfs\n"
        "__DIAVLOS_CAPABILITY__:timeout\n"
        "__DIAVLOS_CAPABILITY__:findmnt\n"
        "__DIAVLOS_CAPABILITY__:fusermount3"
    )
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    with pytest.raises(MountSetupError, match="stat"):
        await provider.check_capabilities()


async def test_a_tagged_mount_is_named_by_its_tag() -> None:
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target", tag=TAG))

    assert (
        f"-o ro -o fsname={TAG} alice@caller:/source /target" in (transport.run.call_args.args[0])
    )


@pytest.mark.parametrize(
    ("sources", "tag", "expected"),
    [
        (TAG, TAG, MountHealth.HEALTHY),
        (OTHER_TAG, TAG, MountHealth.FOREIGN),
        ("alice@caller:/source", TAG, MountHealth.FOREIGN),
        ("alice@caller:/source", None, MountHealth.HEALTHY),
    ],
)
async def test_untagged_mount_is_foreign(
    sources: str, tag: str | None, expected: MountHealth
) -> None:
    """Health reports a mount without the tag as foreign without probing it."""
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = [
        f"__DIAVLOS_MOUNT_PRESENT__\n{sources}\n",
        "__DIAVLOS_STAT_HEALTHY__\n",
    ]
    provider = SSHFSProvider(transport)

    assert await provider.health("/target", tag) is expected
    assert transport.run.call_count == (1 if expected is MountHealth.FOREIGN else 2)


@pytest.mark.parametrize("tag", [None, TAG])
async def test_sentinel_like_source(
    tag: str | None,
) -> None:
    """Whoever makes a mount names its source, so sources are never read as sentinels."""
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = [
        "__DIAVLOS_MOUNT_PRESENT__\n__DIAVLOS_MOUNT_ABSENT__\n",
        "__DIAVLOS_STAT_HEALTHY__\n",
    ]

    health = await SSHFSProvider(transport).health("/target", tag)

    assert health is (MountHealth.HEALTHY if tag is None else MountHealth.FOREIGN)


async def test_stacked_mount_is_refused() -> None:
    """The tagged mount is still there, so it is neither absent nor foreign."""
    transport = MagicMock(spec=Transport)
    transport.run.return_value = f"__DIAVLOS_MOUNT_PRESENT__\n{TAG}\n{OTHER_TAG}\n"

    with pytest.raises(MountRecoveryError, match="stacked"):
        await SSHFSProvider(transport).health("/target", TAG)


def _fake_programs(tmp_path: Path, findmnt_output: str, findmnt_exit: int) -> Path:
    """Write a findmnt that reports one mount table answer, and a fusermount that logs."""
    log = tmp_path / "unmounted"
    findmnt = tmp_path / "findmnt"
    findmnt.write_text(f"#!/bin/sh\nprintf '%s\\n' '{findmnt_output}'\nexit {findmnt_exit}\n")
    fusermount = tmp_path / "fusermount3"
    fusermount.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {log}\n")
    findmnt.chmod(0o755)
    fusermount.chmod(0o755)
    return log


@linux_commands
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("findmnt_output", "findmnt_exit", "unmounted"),
    [(TAG, 0, True), (OTHER_TAG, 0, False), ("", 1, False), (f"{TAG}' '{OTHER_TAG}", 0, False)],
)
def test_unmount_checks_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shell: str,
    findmnt_output: str,
    findmnt_exit: int,
    unmounted: bool,  # noqa: FBT001 - a parametrized expectation
) -> None:
    """Only the mount still named by the tag is unmounted, in bash, dash, and zsh alike."""
    log = _fake_programs(tmp_path, findmnt_output, findmnt_exit)
    monkeypatch.setattr(SSHFSProvider, "findmnt_executable", str(tmp_path / "findmnt"))
    monkeypatch.setattr(SSHFSProvider, "unmount_executables", (str(tmp_path / "fusermount3"),))
    command = SSHFSProvider(MagicMock(spec=Transport))._unmount_command_line("/target", TAG)

    result = subprocess.run([shell, "-c", command], capture_output=True, text=True, check=False)

    assert (result.returncode == 0) is unmounted
    assert log.exists() is unmounted
    if unmounted:
        assert log.read_text() == "-u -- /target\n"
    else:
        assert result.stderr


_BUSY = TransportError("fusermount3: failed to unmount /target: Device or resource busy")


async def test_unmount_retries_while_busy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Even one `statfs` call by another process makes the kernel refuse to unmount."""
    caplog.set_level(logging.DEBUG, logger="diavlos")
    monkeypatch.setattr(SSHFSProvider, "_BUSY_POLL_SECONDS", 0)
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = [_BUSY, _BUSY, ""]

    await SSHFSProvider(transport).unmount("/target", "tag")

    commands = [call.args[0] for call in transport.run.call_args_list]
    assert len(commands) == 3
    assert all("findmnt" in command and "= tag ]" in command for command in commands)
    assert caplog.messages == ["Unmounted '/target' after 3 attempts; it was in use"]


async def test_unmount_gives_up_when_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SSHFSProvider, "_BUSY_POLL_SECONDS", 0.001)
    monkeypatch.setattr(SSHFSProvider, "busy_timeout_seconds", 0.02)
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = _BUSY

    with pytest.raises(MountCleanupError) as raised:
        await SSHFSProvider(transport).unmount("/target", "tag")

    assert raised.value.__cause__ is _BUSY
    assert transport.run.call_count > 1


async def test_unmount_other_failure() -> None:
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = TransportError("does not hold the mount named tag")

    with pytest.raises(MountCleanupError):
        await SSHFSProvider(transport).unmount("/target", "tag")

    assert transport.run.call_count == 1


@linux_commands
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("findmnt_output", "findmnt_exit", "expected"),
    [(TAG, 0, f"__DIAVLOS_MOUNT_PRESENT__\n{TAG}\n"), ("", 1, "__DIAVLOS_MOUNT_ABSENT__\n")],
)
def test_state_command_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shell: str,
    findmnt_output: str,
    findmnt_exit: int,
    expected: str,
) -> None:
    """The mount state command prints each source after the present sentinel."""
    _fake_programs(tmp_path, findmnt_output, findmnt_exit)
    monkeypatch.setattr(SSHFSProvider, "findmnt_executable", str(tmp_path / "findmnt"))
    command = SSHFSProvider(MagicMock(spec=Transport))._mount_state_command("/target")

    result = subprocess.run([shell, "-c", command], capture_output=True, text=True, check=True)

    assert result.stdout == expected


@linux_commands
@pytest.mark.parametrize("shell", SHELLS)
def test_stop_ends_own_processes(tmp_path: Path, shell: str) -> None:
    """Even one that ignores SIGTERM: left running, it could still make the mount."""
    # Of this run only: the command ends the processes of any test run on this machine.
    tag, other_tag = ResolvedMount.new_tag(), ResolvedMount.new_tag()

    # A shell that the kernel knows as ssh, which can carry the commands of other sessions.
    ssh = shutil.copy(Path("/bin/sh").resolve(), tmp_path / "ssh")

    def start(script: str, name: str, tag: str, sh: str = "sh") -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sh, "-c", f"{script}; echo; while :; do sleep 0.05; done", name, f"fsname={tag}"],
            stdout=subprocess.PIPE,
        )
        assert process.stdout is not None
        process.stdout.readline()
        return process

    stopped = [start("trap '' TERM", "sshfs", tag), start(":", "sshfs", tag)]
    others = [start(":", "sshfs", other_tag), start(":", "sshfs", tag, str(ssh))]
    try:
        result = subprocess.run(
            [shell, "-c", SSHFSProvider(MagicMock(spec=Transport))._stop_command(tag)],
            check=False,
            timeout=20,
        )

        assert result.returncode == 0
        assert [process.wait(5) for process in stopped] == [-signal.SIGKILL, -signal.SIGTERM]
        assert [process.poll() for process in others] == [None, None]
    finally:
        for process in [*stopped, *others]:
            process.kill()
            process.communicate()


@pytest.mark.parametrize("shell", SHELLS)
def test_stop_without_proc(tmp_path: Path, shell: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A process that only names the tag, as in a path, isn't one that makes the mount."""
    monkeypatch.setattr("diavlos.host_fallbacks.HAS_PROC", "false")
    ssh = shutil.copy(Path("/bin/sh").resolve(), tmp_path / "ssh")
    tag = ResolvedMount.new_tag()
    commands = [
        ("/bin/sh", f"fsname={tag}"),
        ("/bin/sh", f"--volname {tag}"),
        ("/bin/sh", f"/mounts/{tag}"),
        (str(ssh), f"fsname={tag}"),
    ]
    processes = [
        subprocess.Popen([program, "-c", f"sleep 30; : {text}"], start_new_session=True)
        for program, text in commands
    ]
    try:
        subprocess.run(
            [shell, "-c", SSHFSProvider(MagicMock(spec=Transport))._stop_command(tag)],
            check=True,
            timeout=20,
        )

        stopped = [-signal.SIGTERM, -signal.SIGTERM, None, None]
        assert [process.poll() for process in processes] == stopped
    finally:
        for process in processes:
            end_session(process.pid)
            process.wait()
