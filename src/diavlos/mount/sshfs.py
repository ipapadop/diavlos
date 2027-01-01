# SPDX-License-Identifier: Apache-2.0
"""SSHFS implementation of the destination-host mount provider interface."""

import asyncio
import logging
import shlex
import time
from typing import ClassVar

from diavlos.exceptions import (
    MountCleanupError,
    MountConfigurationError,
    MountRecoveryError,
    MountSetupError,
    TransportError,
)
from diavlos.host_fallbacks import (
    IS_MACOS,
    has_mount_sources,
    has_program,
    has_timeout,
    mount_sources_command,
    proc_or,
    timeout_fallback,
)
from diavlos.transport import Transport
from diavlos.transport.ssh_transport import operand_host

from .models import MountHealth, ResolvedMount, SSHFSConfig
from .provider import MountProvider

logger = logging.getLogger(__name__)


class SSHFSProvider(MountProvider):
    """SSHFS mount provider that runs its commands through a destination-side transport.

    A class variable names each program. If a program has an unusual path on the
    destination, override its variable.

    The FUSE of Linux comes with an unmount program, and the kernel keeps other users out of a
    mount. A destination without that program, such as macOS with FUSE-T, unmounts with
    `/sbin/umount`. Nothing is known there about who can read a mount, so the configuration must
    accept that all can.

    Attributes:
        executable: The sshfs program.
        timeout_executable: The program bounding the mounted-path health probe.
        findmnt_executable: The program querying the mount table.
        stat_executable: The program probing a mounted path.
        unmount_executables: The FUSE unmount programs, in order of preference.
        connect_timeout_seconds: The number of seconds in which sshfs must connect on a destination
            without a FUSE unmount program. The sshfs of FUSE-T doesn't exit if it can't connect.
        busy_timeout_seconds: The number of seconds to keep trying to unmount a mount that is in
            use.
    """

    executable: ClassVar[str] = "sshfs"
    timeout_executable: ClassVar[str] = "timeout"
    findmnt_executable: ClassVar[str] = "findmnt"
    stat_executable: ClassVar[str] = "stat"
    unmount_executables: ClassVar[tuple[str, ...]] = ("fusermount3", "fusermount")
    connect_timeout_seconds: ClassVar[int] = 30
    busy_timeout_seconds: ClassVar[float] = 3.0

    _BUSY_POLL_SECONDS: ClassVar[float] = 0.1

    _UMOUNT: ClassVar[str] = "/sbin/umount"
    _CAPABILITY_SENTINEL: ClassVar[str] = "__DIAVLOS_CAPABILITY__:"
    _MOUNT_PRESENT_SENTINEL: ClassVar[str] = "__DIAVLOS_MOUNT_PRESENT__"
    _MOUNT_ABSENT_SENTINEL: ClassVar[str] = "__DIAVLOS_MOUNT_ABSENT__"
    _STAT_HEALTHY_SENTINEL: ClassVar[str] = "__DIAVLOS_STAT_HEALTHY__"
    _STAT_STALE_SENTINEL: ClassVar[str] = "__DIAVLOS_STAT_STALE__"
    _ALLOWED_SSHFS_OPTIONS: ClassVar[frozenset[str]] = frozenset(
        {
            "allow_other",
            "allow_root",
            "reconnect",
            "serveraliveinterval",
            "serveralivecountmax",
            "cache",
            "kernel_cache",
            "auto_cache",
            "entry_timeout",
            "attr_timeout",
            "negative_timeout",
        }
    )

    def __init__(
        self,
        transport: Transport,
        config: SSHFSConfig | None = None,
        *,
        stat_timeout_seconds: int = 5,
    ) -> None:
        """Initialize the provider with destination-side SSHFS configuration.

        Args:
            transport: The command transport connected to the destination host.
            config: The SSH endpoint and destination-side SSH file configuration. Needed only to
                mount: a provider without one can still probe and unmount.
            stat_timeout_seconds: A positive time limit for a mounted-path health probe.

        Raises:
            MountConfigurationError: If `stat_timeout_seconds` isn't a positive integer.
        """
        if (
            isinstance(stat_timeout_seconds, bool)
            # The annotation can't stop a caller passing something else.
            or not isinstance(stat_timeout_seconds, int)  # pyright: ignore[reportUnnecessaryIsInstance]
            or stat_timeout_seconds <= 0
        ):
            msg = "stat_timeout_seconds must be a positive integer"
            raise MountConfigurationError(msg)
        self._transport = transport
        self._config = config
        self._stat_timeout_seconds = stat_timeout_seconds
        self._unmount_command: str | None = None

    async def check_capabilities(self) -> None:
        """Verify required destination commands and select an unmount utility.

        Raises:
            MountSetupError: If a command is missing, or capability inspection fails, or the
                destination has no FUSE unmount program and the configuration no `allow_other`.
        """
        try:
            output = await self._transport.run(self._capability_command())
        except TransportError as exc:
            msg = "Could not inspect SSHFS mount capabilities"
            raise MountSetupError(msg) from exc

        available = {
            line.removeprefix(self._CAPABILITY_SENTINEL)
            for line in output.splitlines()
            if line.startswith(self._CAPABILITY_SENTINEL)
        }
        missing = [command for command in self._required_commands() if command not in available]
        if missing:
            msg = f"Destination is missing required SSHFS capability: {', '.join(missing)}"
            raise MountSetupError(msg)

        self._unmount_command = next(
            (command for command in self.unmount_executables if command in available),
            None,
        )
        if self._unmount_command is None and self._UMOUNT in available:
            self._require_shared_mount()
        elif self._unmount_command is None:
            msg = "Destination is missing required SSHFS unmount capability"
            raise MountSetupError(msg)

    async def health(self, mount_path: str, tag: str | None = None) -> MountHealth:
        """Return whether a mount is absent, responsive, stale, or not the tagged one.

        The mount-table query uses `findmnt --mountpoint` rather than target
        traversal, so an absent path is distinguishable without touching a
        potentially stale filesystem. A mount with another source name than `tag` is
        reported foreign without being probed.

        Args:
            mount_path: The destination host path that is expected to be a mountpoint.
            tag: The source name the mount was made with, or `None` to accept any mount.

        Returns:
            The observed health: an absent path, a responsive mount, a stale mount, or a mount
            without `tag`.

        Raises:
            MountRecoveryError: If destination-side health inspection fails, or the path
                holds the mount named `tag` stacked with another one.
        """
        try:
            mount_state = await self._transport.run(self._mount_state_command(mount_path))
        except TransportError as exc:
            msg = f"Could not inspect mount state for {mount_path!r}"
            raise MountRecoveryError(msg) from exc

        # Source names follow the sentinel, and any user who makes a mount can choose its
        # source name. A later line that looks like a sentinel can therefore be a source
        # name, so only the first sentinel line counts.
        lines = mount_state.splitlines()
        sentinels = (self._MOUNT_PRESENT_SENTINEL, self._MOUNT_ABSENT_SENTINEL)
        first = next((i for i, line in enumerate(lines) if line in sentinels), None)
        if first is None:
            msg = f"Unexpected mount inspection result for {mount_path!r}"
            raise MountRecoveryError(msg)
        if lines[first] == self._MOUNT_ABSENT_SENTINEL:
            return MountHealth.ABSENT
        sources = lines[first + 1 :]
        if tag is not None and tag not in sources:
            return MountHealth.FOREIGN
        if tag is not None and sources != [tag]:
            msg = f"{mount_path!r} holds another mount stacked with the one named {tag}"
            raise MountRecoveryError(msg)

        try:
            probe_state = await self._transport.run(self._stat_command(mount_path))
        except TransportError as exc:
            msg = f"Could not probe mounted path {mount_path!r}"
            raise MountRecoveryError(msg) from exc

        if self._STAT_HEALTHY_SENTINEL in probe_state:
            return MountHealth.HEALTHY
        if self._STAT_STALE_SENTINEL in probe_state:
            return MountHealth.STALE
        msg = f"Unexpected mounted-path probe result for {mount_path!r}"
        raise MountRecoveryError(msg)

    async def mount(self, mount: ResolvedMount) -> None:
        """Create the SSHFS mount represented by `mount`, named by its tag.

        Args:
            mount: The source specification and resolved destination host path.

        Raises:
            MountConfigurationError: If the provider has no configuration, or a configured SSHFS
                option isn't supported.
            MountSetupError: If the SSHFS operation can't be completed.
        """
        try:
            await self._transport.run(self._mount_command(mount))
        except TransportError as exc:
            msg = f"Could not mount {mount.spec.source_path!r} at {mount.host_path!r}"
            raise MountSetupError(msg) from exc

    async def stop_unfinished(self, tag: str) -> None:
        """End each process of the session's user that was started to make the tagged mount.

        A connecting sshfs can't be unmounted: `fusermount` reports it busy. `SIGTERM` makes
        it remove its mount point from the mount table and exit.

        Args:
            tag: The source name of the mount.

        Raises:
            MountCleanupError: If a process can't be ended, or the destination can't be reached.
        """
        try:
            await self._transport.run(self._stop_command(tag))
        except TransportError as exc:
            msg = f"Could not stop the unfinished mount named {tag}"
            raise MountCleanupError(msg, []) from exc

    async def unmount(self, mount_path: str, tag: str) -> None:
        """Unmount `mount_path` without force or lazy options.

        The kernel refuses to unmount while any process uses the mount, even for one
        `statfs` call. The command is therefore repeated until `busy_timeout_seconds`
        elapses. Other failures are reported at once.

        One shell command reads the path's source name and unmounts only if it is `tag`, so
        a mount that another process has since made there is left alone. The check and the
        unmount are separate programs that the shell runs in sequence. If another mount
        replaces this one between them, the command unmounts the replacement.

        Args:
            mount_path: The destination host mountpoint to release.
            tag: The source name the mount was made with.

        Raises:
            MountCleanupError: If unmounting can't be completed, or the path holds no mount named
                `tag`.
            MountConfigurationError: If no unmount program is configured.
        """
        command = self._unmount_command_line(mount_path, tag)
        deadline = time.monotonic() + self.busy_timeout_seconds
        attempts = 0
        while True:
            attempts += 1
            try:
                await self._transport.run(command)
            except TransportError as exc:
                if "resource busy" not in str(exc).lower() or time.monotonic() >= deadline:
                    msg = f"Could not unmount {mount_path!r}"
                    raise MountCleanupError(msg, []) from exc
                await asyncio.sleep(self._BUSY_POLL_SECONDS)
            else:
                if attempts > 1:
                    logger.debug(
                        "Unmounted %r after %d attempts; it was in use", mount_path, attempts
                    )
                return

    def _require_shared_mount(self) -> None:
        """Require the option that accepts that every local user can read the mount.

        FUSE-T serves a mount over NFS on the loopback, so every user of the Mac can read the files
        of the caller through it, also a file that only its owner can read. The sshfs program
        doesn't tell whether FUSE-T serves its mounts, because any sshfs can load its library.

        Raises:
            MountSetupError: If the configuration has no `allow_other`.
        """
        options = self._config.options if self._config is not None else ()
        if "allow_other" not in {option.casefold() for option in options}:
            msg = (
                "The session host has no fusermount, as with FUSE-T on macOS, so every local user "
                "may read an SSHFS mount; add `allow_other` to the options of SSHFSConfig to "
                "accept that"
            )
            raise MountSetupError(msg)

    def _capability_command(self) -> str:
        """Render a sentinel-producing command-presence inspection.

        Returns:
            A shell command printing one sentinel per command that the destination has, or has a
            replacement for.
        """
        commands = (*self._required_commands(), *self.unmount_executables)
        tests = {command: has_program(command) for command in commands} | {
            self.timeout_executable: has_timeout(self.timeout_executable),
            self.findmnt_executable: has_mount_sources(self.findmnt_executable),
            # Elsewhere, only root can unmount with it.
            self._UMOUNT: IS_MACOS,
        }
        checks: list[str] = []
        for command, test in tests.items():
            sentinel = shlex.quote(f"{self._CAPABILITY_SENTINEL}{command}\\n")
            checks.append(f"if {test}; then printf {sentinel}; fi")
        return "; ".join((*checks, ":"))

    def _mount_state_command(self, mount_path: str) -> str:
        """Render a non-traversing mountpoint presence inspection.

        Args:
            mount_path: The destination path to inspect.

        Returns:
            A shell command printing an absent sentinel, or a present sentinel followed by
            the source name of each mount at the path.
        """
        command = self._source_query(mount_path)
        present = shlex.quote(f"{self._MOUNT_PRESENT_SENTINEL}\\n")
        absent = shlex.quote(f"{self._MOUNT_ABSENT_SENTINEL}\\n")
        return (
            f"mounted_sources=$({command} 2>/dev/null); findmnt_status=$?; "
            f'if [ "$findmnt_status" -eq 0 ]; then printf {present}; '
            "printf '%s\\n' \"$mounted_sources\"; "
            f'elif [ "$findmnt_status" -eq 1 ]; then printf {absent}; '
            'else exit "$findmnt_status"; fi'
        )

    def _stat_command(self, mount_path: str) -> str:
        """Render a bounded stat probe that returns a stale sentinel on failure.

        Args:
            mount_path: The destination path to probe.

        Returns:
            A shell command printing a healthy or stale sentinel.
        """
        command = shlex.join(
            [
                self.timeout_executable,
                str(self._stat_timeout_seconds),
                self.stat_executable,
                "--",
                mount_path,
            ]
        )
        healthy = shlex.quote(f"{self._STAT_HEALTHY_SENTINEL}\\n")
        stale = shlex.quote(f"{self._STAT_STALE_SENTINEL}\\n")
        return (
            f"{timeout_fallback(self.timeout_executable)}"
            f"if {command} >/dev/null 2>&1; then printf {healthy}; else printf {stale}; fi"
        )

    def _mount_command(self, mount: ResolvedMount) -> str:
        """Render making a mount, and the check that it is at its path afterwards.

        Args:
            mount: The resolved mount to create.

        Returns:
            The sshfs shell command string.

        Raises:
            MountConfigurationError: If the provider has no configuration, or a configured SSHFS
                option isn't supported.
        """
        config = self._config
        if config is None:
            msg = "An SSHFS provider needs an SSHFSConfig to mount"
            raise MountConfigurationError(msg)
        arguments = self._sshfs_arguments(config, mount)
        source = f"{operand_host(config.source_host)}:{mount.spec.source_path}"
        operands = [source, mount.host_path]
        # FUSE-T names the mount by its volume name, and ignores `fsname`.
        bounded = shlex.join(
            [
                self.timeout_executable,
                str(self.connect_timeout_seconds),
                *arguments,
                "-o",
                f"volname={mount.tag}",
                *operands,
            ]
        )
        # Two targets can be one directory, as on a volume that ignores case. Mounts stacked there
        # couldn't be told apart again.
        occupied = shlex.quote(f"diavlos: {mount.host_path} holds a mount or can't be inspected")
        # A mount that can't be found again couldn't be released, so it is reported now.
        failure = shlex.quote(f"diavlos: the mount named {mount.tag} isn't at {mount.host_path}")
        no_fusermount = " && ".join(f"! {has_program(name)}" for name in self._fuse_unmounters())
        return (
            f"if {no_fusermount}; then {self._source_query(mount.host_path)} >/dev/null; "
            f"if [ $? -ne 1 ]; then printf '%s\\n' {occupied} >&2; exit 1; fi; "
            f"{timeout_fallback(self.timeout_executable)}{bounded} && "
            f'if [ "$({self._source_query(mount.host_path)})" != {shlex.quote(mount.tag)} ]; '
            f"then printf '%s\\n' {failure} >&2; exit 1; fi; "
            f"else {shlex.join([*arguments, *operands])}; fi"
        )

    def _sshfs_arguments(self, config: SSHFSConfig, mount: ResolvedMount) -> list[str]:
        """Return the sshfs program and options, with noninteractive, strict host-key checking.

        The option allowlist keeps configured options from naming the host-key options. The
        destination's ssh_config can't relax them either, because ssh keeps the first value
        it reads for an option and reads the command line before any config file. A
        `KnownHostsCommand` or `HostKeyAlias` in that config still applies: sshfs doesn't
        forward `KnownHostsCommand`, and `HostKeyAlias` has no neutral value.

        Args:
            config: The SSHFS configuration.
            mount: The resolved mount to create.

        Returns:
            The arguments, without the source and the mount point.

        Raises:
            MountConfigurationError: If a configured SSHFS option isn't supported.
        """
        arguments = [
            self.executable,
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "NoHostAuthenticationForLocalhost=no",
            "-o",
            "VerifyHostKeyDNS=no",
        ]
        if config.identity_file is not None:
            arguments.extend(
                ("-o", f"IdentityFile={config.identity_file}", "-o", "IdentitiesOnly=yes")
            )
        if config.known_hosts_file is not None:
            arguments.extend(
                (
                    "-o",
                    f"UserKnownHostsFile={config.known_hosts_file}",
                    "-o",
                    "GlobalKnownHostsFile=/dev/null",
                )
            )
        arguments.extend(("-p", str(config.port)))
        arguments.extend(("-o", mount.spec.access.value, "-o", f"fsname={mount.tag}"))
        for option in self._validated_sshfs_options(config):
            arguments.extend(("-o", option))
        return arguments

    @staticmethod
    def _stop_command(tag: str) -> str:
        """Render ending the processes whose arguments name a mount's tag.

        That is sshfs, the NFS server of FUSE-T, and a shell that has yet to start them. An
        `ssh` that carries the command on the same machine is left alone, because it can be a
        shared connection. `/proc` is read directly, so the destination needs no `pgrep`.

        Args:
            tag: The source name of the mount.

        Returns:
            A shell command that sends `SIGTERM` twice, then `SIGKILL` after two seconds, and fails
            if a process is left after four.
        """
        # Bracketed, so that the pattern doesn't match the processes of this command itself.
        pattern = f"(fsname=|volname[= ])[{tag[0]}]{tag[1:]}"
        from_proc = (
            f"for stop_file in $(grep -lsE -- {shlex.quote(pattern)} /proc/[0-9]*/cmdline "
            "2>/dev/null); do "
            'stop_process="${stop_file%/cmdline}"; if [ -O "$stop_process" ] && '
            '[ "$(cat "$stop_process/comm" 2>/dev/null)" != ssh ]; then '
            'echo "${stop_process#/proc/}"; fi; done'
        )
        # The list has at least this shell, so an empty one is a failure. In the C locale, sed
        # accepts any bytes.
        select = shlex.quote(rf"/{pattern}/s/^ *([0-9]+) .*/\1/p")
        from_ps = (
            'stop_table=$(/bin/ps -xww -U "$(id -u)" -o pid= -o command=) && '
            '[ -n "$stop_table" ] || exit 1; printf \'%s\\n\' "$stop_table" | '
            rf"LC_ALL=C sed -nE -e '/^ *[0-9]+ +([^ ]*\/)?ssh /d' -e {select}"
        )
        failure = shlex.quote(f"diavlos: a process still tries to make the mount named {tag}")
        return (
            "stop_polls=0; while :; do "
            'case "$stop_polls" in 0|10) stop_signal=TERM;; [23]?) stop_signal=KILL;; '
            "40) break;; *) stop_signal=0;; esac; "
            f"stop_left=$({proc_or(from_proc, from_ps)}) || exit 1; "
            'if [ -z "$stop_left" ]; then exit 0; fi; '
            # zsh splits the output of a command, but not a variable.
            'for stop_process in $(echo "$stop_left"); do '
            'kill -s "$stop_signal" "$stop_process" 2>/dev/null; done; '
            "sleep 0.1; stop_polls=$((stop_polls + 1)); done; "
            f"printf '%s\\n' {failure} >&2; exit 1"
        )

    def _fuse_unmounters(self) -> tuple[str, ...]:
        """Return the configured unmount programs.

        Raises:
            MountConfigurationError: If there is none.
        """
        if not self.unmount_executables:
            msg = "No FUSE unmount program is configured"
            raise MountConfigurationError(msg)
        return self.unmount_executables

    def _unmount_command_line(self, mount_path: str, tag: str) -> str:
        """Render FUSE unmounting with the first configured program that is available.

        If `check_capabilities` has selected a program, the command uses that program. A
        provider built only to release a session never runs that check. Its command looks for
        each configured program in order of preference, and runs `umount` if there is none.

        Args:
            mount_path: The destination path to unmount.
            tag: The source name the mount must have.

        Returns:
            The unmount shell command string.

        Raises:
            MountConfigurationError: If no unmount program is configured.
        """
        if self._unmount_command is not None:
            unmount = shlex.join([self._unmount_command, "-u", "--", mount_path])
        else:
            unmount = shlex.join([self._UMOUNT, "--", mount_path])
            for command in reversed(self._fuse_unmounters()):
                primary = shlex.join([command, "-u", "--", mount_path])
                unmount = f"if {has_program(command)}; then {primary}; else {unmount}; fi"
        message = shlex.quote(
            f"diavlos: {mount_path} does not hold the mount named {tag}: it is unmounted, "
            "holds another mount, or could not be inspected"
        )
        return (
            f'if [ "$({self._source_query(mount_path)})" = {shlex.quote(tag)} ]; '
            f"then {unmount}; else printf '%s\\n' {message} >&2; exit 1; fi"
        )

    def _source_query(self, mount_path: str) -> str:
        """Render a mount-table query printing the source name of each mount at a path.

        Args:
            mount_path: The destination path to query.

        Returns:
            A shell command that exits 1 if nothing is mounted at the path.
        """
        return mount_sources_command(mount_path, findmnt=self.findmnt_executable)

    def _validated_sshfs_options(self, config: SSHFSConfig) -> tuple[str, ...]:
        """Return the configured options after checking that the provider supports each one.

        Args:
            config: The configuration whose options to check.

        Returns:
            The configured SSHFS options.

        Raises:
            MountConfigurationError: If an option is outside the supported set.
        """
        for option in config.options:
            option_name = option.partition("=")[0].casefold()
            if option_name not in self._ALLOWED_SSHFS_OPTIONS:
                msg = f"SSHFS option is not supported by this provider: {option!r}"
                raise MountConfigurationError(msg)
        return config.options

    @classmethod
    def _required_commands(cls) -> tuple[str, ...]:
        """Return the programs the destination must provide, except an unmount program.

        The destination also needs one of `unmount_executables`, which
        `check_capabilities` checks separately.

        Returns:
            The program names, as passed to `command -v`.
        """
        return (
            cls.executable,
            cls.timeout_executable,
            cls.findmnt_executable,
            cls.stat_executable,
        )
