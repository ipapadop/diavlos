# SPDX-License-Identifier: MIT
"""Tests for destination-host SSHFS mount operations."""

import logging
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
from tests.diavlos.fakes import SHELLS

TAG = "diavlos-0123456789abcdef0123456789abcdef"
OTHER_TAG = "diavlos-fedcba9876543210fedcba9876543210"
# A remote login shell may be any of these; the ones not installed are skipped.


async def test_mount_renders_noninteractive_read_only_command() -> None:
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

    assert transport.run.call_args.args[0] == (
        "sshfs -o BatchMode=yes -o StrictHostKeyChecking=yes "
        "-o NoHostAuthenticationForLocalhost=no -o VerifyHostKeyDNS=no "
        "-o IdentityFile=/keys/id -o IdentitiesOnly=yes "
        "-o UserKnownHostsFile=/keys/known_hosts -o GlobalKnownHostsFile=/dev/null -p 2200 "
        f"-o ro -o fsname={TAG} -o reconnect -o ServerAliveInterval=15 "
        "'alice@caller:/src path' '/target path'"
    )


async def test_mount_enforces_host_key_checking_without_file_options() -> None:
    """Catch leaving host-key trust to the destination's ssh_config, such as accept-new."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target", tag=TAG))

    assert transport.run.call_args.args[0] == (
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

    assert transport.run.call_args.args[0].endswith(f" {operand} /target")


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
async def test_mount_rejects_unsafe_or_unsupported_sshfs_options_before_execution(
    option: str,
) -> None:
    """Catch options that bypass host checks or exceed the provider's v1 surface."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller", options=(option,)))

    with pytest.raises(MountConfigurationError):
        await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target"))

    transport.run.assert_not_called()


async def test_provider_without_configuration_unmounts_but_cannot_mount() -> None:
    """Release needs only the mount path, so it must not need a configuration."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(transport)

    await provider.unmount("/target", TAG)
    assert "fusermount3 -u -- /target" in transport.run.call_args.args[0]

    transport.reset_mock()
    with pytest.raises(MountConfigurationError, match="SSHFSConfig"):
        await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target"))
    transport.run.assert_not_called()


async def test_mount_allows_case_insensitive_v1_sshfs_options() -> None:
    """Catch rejecting a safe option merely because its name uses a different case."""
    transport = MagicMock(spec=Transport)
    provider = SSHFSProvider(
        transport,
        SSHFSConfig("alice@caller", options=("serveraliveinterval=15", "KERNEL_CACHE")),
    )

    await provider.mount(ResolvedMount(MountSpec("/source", "/target"), "/target"))

    assert "-o serveraliveinterval=15 -o KERNEL_CACHE" in transport.run.call_args.args[0]


@pytest.mark.parametrize("timeout", [0, -1, 1.5, True])
def test_provider_rejects_non_positive_or_non_integer_stat_timeout(timeout) -> None:
    """Catch a health timeout that cannot form a safe timeout command argument."""
    with pytest.raises(MountConfigurationError, match="positive integer"):
        SSHFSProvider(
            MagicMock(spec=Transport), SSHFSConfig("alice@caller"), stat_timeout_seconds=timeout
        )


async def test_capabilities_require_sshfs_timeout_and_mount_inspection() -> None:
    """Catch accepting a destination that lacks a required SSHFS prerequisite."""
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "__DIAVLOS_CAPABILITY__:sshfs\n__DIAVLOS_CAPABILITY__:findmnt\n"
    provider = SSHFSProvider(transport, SSHFSConfig("alice@caller"))

    with pytest.raises(MountSetupError, match="timeout"):
        await provider.check_capabilities()

    assert "command -v" in transport.run.call_args.args[0]
    assert "__DIAVLOS_CAPABILITY__" in transport.run.call_args.args[0]


async def test_capabilities_prefer_fusermount3_for_unmount() -> None:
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

    assert "; then fusermount3 -u -- '/target path'; else " in transport.run.call_args.args[0]


async def test_capabilities_accept_fusermount3_without_legacy_fusermount() -> None:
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
    assert "; then fusermount3 -u -- /target; else " in transport.run.call_args.args[0]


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


async def test_capabilities_require_stat_used_by_every_health_check() -> None:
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
async def test_health_reports_a_mount_without_the_tag_as_foreign_without_probing_it(
    sources: str, tag: str | None, expected: MountHealth
) -> None:
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = [
        f"__DIAVLOS_MOUNT_PRESENT__\n{sources}\n",
        "__DIAVLOS_STAT_HEALTHY__\n",
    ]
    provider = SSHFSProvider(transport)

    assert await provider.health("/target", tag) is expected
    assert transport.run.call_count == (1 if expected is MountHealth.FOREIGN else 2)


@pytest.mark.parametrize("tag", [None, TAG])
async def test_a_source_named_like_a_sentinel_cannot_make_a_mount_look_absent(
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


async def test_health_refuses_a_tagged_mount_stacked_with_another() -> None:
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


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("findmnt_output", "findmnt_exit", "unmounted"),
    [(TAG, 0, True), (OTHER_TAG, 0, False), ("", 1, False), (f"{TAG}' '{OTHER_TAG}", 0, False)],
)
def test_a_tagged_unmount_checks_the_tag_in_the_same_shell_command(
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


async def test_unmount_retries_while_another_process_uses_the_mount(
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


async def test_unmount_gives_up_on_a_mount_that_stays_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SSHFSProvider, "_BUSY_POLL_SECONDS", 0.001)
    monkeypatch.setattr(SSHFSProvider, "busy_timeout_seconds", 0.02)
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = _BUSY

    with pytest.raises(MountCleanupError) as raised:
        await SSHFSProvider(transport).unmount("/target", "tag")

    assert raised.value.__cause__ is _BUSY
    assert transport.run.call_count > 1


async def test_unmount_does_not_retry_another_failure() -> None:
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = TransportError("does not hold the mount named tag")

    with pytest.raises(MountCleanupError):
        await SSHFSProvider(transport).unmount("/target", "tag")

    assert transport.run.call_count == 1


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("findmnt_output", "findmnt_exit", "expected"),
    [(TAG, 0, f"__DIAVLOS_MOUNT_PRESENT__\n{TAG}\n"), ("", 1, "__DIAVLOS_MOUNT_ABSENT__\n")],
)
def test_the_mount_state_command_prints_each_source_after_the_present_sentinel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shell: str,
    findmnt_output: str,
    findmnt_exit: int,
    expected: str,
) -> None:
    _fake_programs(tmp_path, findmnt_output, findmnt_exit)
    monkeypatch.setattr(SSHFSProvider, "findmnt_executable", str(tmp_path / "findmnt"))
    command = SSHFSProvider(MagicMock(spec=Transport))._mount_state_command("/target")

    result = subprocess.run([shell, "-c", command], capture_output=True, text=True, check=True)

    assert result.stdout == expected


@pytest.mark.parametrize("shell", SHELLS)
def test_stopping_an_unfinished_mount_ends_only_its_own_processes(shell: str) -> None:
    """Even one that ignores SIGTERM: left running, it could still make the mount."""

    def start(script: str, name: str, tag: str) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            ["sh", "-c", f"{script}; echo; while :; do sleep 0.05; done", name, f"fsname={tag}"],
            stdout=subprocess.PIPE,
        )
        assert process.stdout is not None
        process.stdout.readline()
        return process

    stopped = [start("trap '' TERM", "sshfs", TAG), start(":", "sshfs", TAG)]
    other = start(":", "sshfs", OTHER_TAG)
    try:
        result = subprocess.run(
            [shell, "-c", SSHFSProvider(MagicMock(spec=Transport))._stop_command(TAG)],
            check=False,
            timeout=20,
        )

        assert result.returncode == 0
        assert [process.wait(5) for process in stopped] == [-signal.SIGKILL, -signal.SIGTERM]
        assert other.poll() is None
    finally:
        for process in [*stopped, other]:
            process.kill()
            process.communicate()
