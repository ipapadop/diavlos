# SPDX-License-Identifier: Apache-2.0
"""The SSH-master lifecycle shared by every kind of session-owned tunnel.

Each tunnel is an SSH master of its own, started on the caller's machine and named by a
control socket. A later process, or one recovering from a crash, can therefore check or close
it from the registry record alone, and no recorded process ID can become stale. What a master
carries differs by kind; how it is recorded, checked, restarted, and released doesn't.

A master starts with no forwarding and with every forwarding of the caller's ssh_config
cleared, and is then asked through its control socket to carry the tunnel's own. The
`ClearAllForwardings` that drops the configured ones also drops any given on the command line,
so one command can't do both. A control client would read the configuration only
to add its forwardings to the request, so control commands read no ssh_config.
"""

import asyncio
import contextlib
import logging
import os
import shlex
import socket
import stat
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import ClassVar, Generic, Protocol, Self, TypeVar

from diavlos.concurrency import map_bounded, settled, within
from diavlos.exceptions import (
    CleanupFailure,
    ForwardCleanupError,
    ForwardConfigurationError,
    ForwardSetupError,
    TransportError,
)
from diavlos.forward.master_process import end_masters, master_options
from diavlos.forward.models import ForwardHealth
from diavlos.registry import SessionRegistry
from diavlos.registry.resource_lock import ResourceLock
from diavlos.registry.resources import ResourceState
from diavlos.registry.schema import validate_handle_id
from diavlos.transport import LocalTransport
from diavlos.transport.ssh_transport import (
    NO_FORWARDING_OPTIONS,
    SSHTransport,
    control_directory,
    control_directory_name,
    is_private,
    make_private,
    ssh_argv,
    validate_host,
)

logger = logging.getLogger(__name__)

SSH_TIMEOUT_SECONDS = 60.0
"""Seconds that each `ssh` command of a tunnel gets, so that a silent host can't block a session.

Starting a master includes the connection and the authentication, but not the time it then runs.
Module scope because the tests patch it.
"""


class Tunnel(Protocol):
    """What the shared lifecycle needs of one recorded tunnel."""

    @property
    def caller_port(self) -> int:
        """The caller's port the tunnel serves, unique within one session's kind."""
        ...

    @property
    def control_path(self) -> str:
        """The control socket of the SSH master carrying the tunnel, empty when none."""
        ...

    @property
    def state(self) -> ResourceState:
        """How far acquisition of the tunnel got."""
        ...

    @property
    def tunnelled(self) -> bool:
        """Whether the tunnel is carried by an SSH master of its own."""
        ...

    def in_state(self, state: ResourceState) -> Self:
        """Return the same tunnel recorded in another acquisition state.

        Args:
            state: The acquisition state of the copy.
        """
        ...

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible record of the tunnel."""
        ...


_T = TypeVar("_T", bound=Tunnel)


class TunnelManager(ABC, Generic[_T]):
    """The tunnels of one kind that one session owns on the caller's machine.

    The session record, not this object, holds the tunnels: every method reads them from
    the record under the session's resource lock, so several objects built for one session
    see each other's changes.
    """

    DEFAULT_HEALTH_WORKERS = 4
    """The maximum number of tunnels whose health is checked at once."""

    _record_key: ClassVar[str]
    """Key of the session data the tunnels are recorded under."""

    _noun: ClassVar[str]
    """What one tunnel of this kind is called in messages."""

    _resource_type: ClassVar[str]
    """Phase and resource type a cleanup failure of this kind is reported under."""

    _socket_prefix: ClassVar[str]
    """Prefix of the control socket name of a tunnel of this kind."""

    def __init__(
        self,
        host: str | None,
        registry: SessionRegistry,
        handle_id: str,
        runner: LocalTransport | None = None,
    ) -> None:
        """Initialize the manager for one session's tunnels.

        Args:
            host: The host string the session runs on, or `None` for the local machine.
            registry: The registry holding the session record.
            handle_id: The handle of the session whose tunnels this manages.
            runner: The transport running SSH on the caller's machine. Defaults to a local one; a
                tunnel is established from here, not on the destination.

        Raises:
            RegistryDataError: If the handle isn't a safe path component.
        """
        self.host = host
        self.registry = registry
        self.handle_id = validate_handle_id(handle_id)
        self.runner = runner if runner is not None else LocalTransport()

    @property
    def items(self) -> list[_T]:
        """The tunnels the session record names, empty without a record.

        Returns:
            The recorded tunnels.

        Raises:
            ForwardConfigurationError: If the recorded tunnels are malformed, or one names a control
                socket this manager wouldn't have named.
        """
        record = self.registry.get_record(self.handle_id)
        if record is None:
            return []
        tunnels = self._parse(record["data"].get(self._record_key))
        for tunnel in tunnels:
            self._check_control_path(tunnel)
        return tunnels

    async def start(self, tunnels: Sequence[_T]) -> list[_T]:
        """Establish resolved tunnels, recording each one before it is started.

        The new tunnels are recorded after the ones the session already owns. A recorded
        entry on the same local port, such as one planned at creation, is replaced.

        Args:
            tunnels: The tunnels returned by `resolve`, possibly retargeted since.

        Returns:
            The new tunnels, owned.

        Raises:
            ForwardSetupError: If any tunnel can't be established; the ones this call already
                started are released first, and the tunnels the session already owned are left
                alone. An error from the registry has the same effect, and propagates unchanged.
        """
        async with self._lock:
            ports = {tunnel.caller_port for tunnel in tunnels}
            existing = [tunnel for tunnel in self.items if tunnel.caller_port not in ports]
            established: list[_T] = []
            opening: _T | None = None
            try:
                for index, tunnel in enumerate(tunnels):
                    if not tunnel.tunnelled:
                        established.append(tunnel.in_state(ResourceState.OWNED))
                        continue
                    acquiring = tunnel.in_state(ResourceState.ACQUIRING)
                    self._persist([*existing, *established, acquiring, *tunnels[index + 1 :]])
                    opening = acquiring
                    opened = await self._open(tunnel)
                    opening = None
                    established.append(opened.in_state(ResourceState.OWNED))
                self._persist([*existing, *established])
            except (Exception, asyncio.CancelledError) as exc:
                # The tunnel that failed is released rather than assumed absent: an `ssh -f` that
                # reports failure isn't proof that no master survived it.
                started = established if opening is None else [*established, opening]
                if started:
                    await settled(self._rollback(existing, started))
                if opening is None or isinstance(exc, asyncio.CancelledError):
                    raise  # If no tunnel failed, the record couldn't be saved.
                raise ForwardSetupError(self._start_failure(opening)) from exc
            for tunnel in established:
                if tunnel.tunnelled:
                    logger.info(
                        "Session %r: opened the %s of local port %d",
                        self.handle_id,
                        self._noun,
                        tunnel.caller_port,
                    )
            return established

    async def health_all(self, tunnels: Sequence[_T]) -> list[ForwardHealth]:
        """Check the tunnels concurrently, since each check runs its own ssh process.

        At most `DEFAULT_HEALTH_WORKERS` checks run at once.

        Args:
            tunnels: The tunnels to check.

        Returns:
            The health of each tunnel, in order.
        """
        return await map_bounded(self.DEFAULT_HEALTH_WORKERS, self._health_of, tunnels)

    async def reconcile(self, retarget: Callable[[_T], _T] | None = None) -> list[_T]:
        """Restart any recorded tunnel whose master is gone or whose endpoint has moved.

        A tunnel holds no state, so restarting one is safe in a way remounting isn't. A
        tunnel still planned was never started, and one released was being removed when
        its removal was interrupted, so both are dropped rather than restarted. A live
        master whose record doesn't prove it carries its tunnel is closed and started
        afresh. So is one whose endpoint on the session's host has changed: it is fixed when the
        master starts, and a master to a stale endpoint still answers a health check.

        One tunnel that can't be restarted doesn't keep the others from it. It stays recorded,
        so the next call tries again and `remove` can drop it. It is no longer recorded owned,
        unless its master still runs to an endpoint that isn't known to have moved: one failed
        check must not have the next call close a tunnel that works.

        Args:
            retarget: A function that returns a recorded tunnel pointed at its current endpoint, or
                `None` if endpoints don't move. It may raise for a tunnel that has none.

        Returns:
            The tunnels, all owned.

        Raises:
            ForwardSetupError: If any tunnel can't be restarted. The cause is the first failure.
        """
        async with self._lock:
            recorded = self.items
            if not recorded:
                return []
            current = [tunnel for tunnel in recorded if tunnel.state.needs_release]
            healths = await self.health_all(current)
            failed: list[tuple[int, Exception]] = []
            for index, (tunnel, health) in enumerate(zip(list(current), healths, strict=True)):
                failure = await self._restore(current, index, health, retarget)
                if failure is not None:
                    failed.append((tunnel.caller_port, failure))
            self._persist(current)
            if len(current) != len(recorded):
                logger.debug(
                    "Session %r: dropped %d interrupted %s records",
                    self.handle_id,
                    len(recorded) - len(current),
                    self._noun,
                )
            if failed:
                ports = ", ".join(str(caller_port) for caller_port, _ in failed)
                plural = "s" if len(failed) > 1 else ""
                msg = f"Could not restore the {self._noun}{plural} of local port{plural} {ports}"
                raise ForwardSetupError(msg) from failed[0][1]
            return current

    async def release_all(self) -> None:
        """Close every recorded tunnel, one at a time.

        Raises:
            ForwardCleanupError: If any tunnel couldn't be closed; the ones that were are recorded
                released, so a retry doesn't repeat them.
        """
        async with self._lock:
            current = self.items
            if not current:
                return
            failures = await self._release(current, range(len(current)))
            self._persist(current)
            if failures:
                msg = f"{len(failures)} {self._noun}s could not be released"
                raise ForwardCleanupError(msg, failures)

    async def remove(self, caller_port: int) -> list[_T]:
        """Close one tunnel and stop recording it, leaving the others running.

        Args:
            caller_port: The local port of the tunnel to close.

        Returns:
            The tunnels the session still owns.

        Raises:
            ForwardConfigurationError: If no tunnel serves `caller_port`.
            ForwardCleanupError: If the tunnel couldn't be closed; it stays recorded.
        """
        async with self._lock:
            current = self.items
            index = next(
                (i for i, tunnel in enumerate(current) if tunnel.caller_port == caller_port),
                None,
            )
            if index is None:
                raise ForwardConfigurationError(self._unknown_port_message(caller_port))
            remaining = [*current[:index], *current[index + 1 :]]

            async def release() -> None:
                """Close the tunnel and stop recording it."""
                # Changes nothing, but fails now rather than after the tunnel is closed if the
                # record can't be saved, as when another process changed the session.
                self._persist(current)
                if failures := await self._release(current, [index]):
                    msg = f"The {self._noun} of local port {caller_port} could not be released"
                    raise ForwardCleanupError(msg, failures)
                self._persist(remaining)
                logger.info(
                    "Session %r: removed the %s of local port %d",
                    self.handle_id,
                    self._noun,
                    caller_port,
                )

            # One step: a tunnel that is closed but still recorded would be opened again.
            await settled(release())
            return remaining

    @abstractmethod
    def _parse(self, raw: object) -> list[_T]:
        """Decode the recorded tunnels.

        Args:
            raw: The serialized collection, or `None` for an unrecorded collection.

        Returns:
            The recorded tunnels.
        """

    @abstractmethod
    async def _add_forwarding(self, tunnel: _T) -> _T:
        """Ask a started master to carry the tunnel's forwarding.

        Args:
            tunnel: The tunnel whose master is running.

        Returns:
            The tunnel, updated with anything learned while opening it.
        """

    @abstractmethod
    def _endpoint(self, tunnel: _T) -> object:
        """Return what fixes a tunnel's endpoint on the session's host when it starts.

        Args:
            tunnel: A recorded tunnel.

        Returns:
            A value that compares equal for two tunnels with the same endpoint.
        """

    @abstractmethod
    def _start_failure(self, tunnel: _T) -> str:
        """Describe a tunnel that couldn't be established.

        Args:
            tunnel: The tunnel.

        Returns:
            The error message.
        """

    async def _open(self, tunnel: _T) -> _T:
        """Start one tunnel's SSH master, then add its forwarding.

        Args:
            tunnel: The tunnel to establish.

        Returns:
            The tunnel, updated with anything learned while starting it.

        Raises:
            ForwardSetupError: If the directory of the control socket can't be made or isn't
                private.
            BaseException: Whatever starting the master or adding its forwarding raised. A
                failure or a cancellation after the master starts closes the master first,
                since a master left without its forwarding would still answer a health check.
                A failure to close it is logged, not raised.
        """
        logger.debug(
            "Session %r: starting the SSH master of the %s of local port %d",
            self.handle_id,
            self._noun,
            tunnel.caller_port,
        )
        self._require_private_directory(tunnel)
        try:
            # A start that a cancellation stopped waiting for could still leave a master,
            # after a release has looked for its socket.
            await settled(self._run_ssh(self._master_command(tunnel)))
        except asyncio.CancelledError:
            await self._close_unopened(tunnel)
            # Not marked as abandoned: a start given up is killed on this machine, so it
            # can't take effect later.
            raise asyncio.CancelledError from None
        try:
            return await self._add_forwarding(tunnel)
        # A cancellation too: the forwarding may be open and not yet checked.
        except BaseException:
            await self._close_unopened(tunnel)
            raise

    async def _restore(
        self,
        current: list[_T],
        index: int,
        health: ForwardHealth,
        retarget: Callable[[_T], _T] | None,
    ) -> Exception | None:
        """Restart one recorded tunnel for `reconcile()`, unless it works.

        Args:
            current: The recorded tunnels, updated in place.
            index: The position of the tunnel.
            health: The health of its master.
            retarget: The function that `reconcile()` got.

        Returns:
            The reason the tunnel couldn't be restarted, or `None` if it is open.
        """
        tunnel = current[index]
        moved = False
        try:
            target = tunnel if retarget is None else retarget(tunnel)
            moved = self._endpoint(target) != self._endpoint(tunnel)
            healthy = health is ForwardHealth.HEALTHY and self._proven_open(tunnel)
            if not tunnel.tunnelled or (healthy and not moved):
                current[index] = target.in_state(ResourceState.OWNED)
                return None
            # First: without the directory, no master could start, so the tunnel stays open.
            # If ssh can't connect again, the tunnel is lost. The old master can't stay
            # until the new one runs, because it removes the new socket when it ends.
            self._require_private_directory(tunnel)
            # Also if no master answered: one that hangs would keep the socket, and the new
            # master would run without one, where ssh couldn't close it.
            await self._close(tunnel, absent=health is ForwardHealth.ABSENT)
            # A master that starts but never gets its forwarding must not stay
            # recorded owned, or the next reconcile trusts it.
            current[index] = target.in_state(ResourceState.ACQUIRING)
            self._persist(current)
            opened = await self._open(current[index])
        except Exception as exc:
            if moved or not self._still_runs(tunnel, health):
                current[index] = current[index].in_state(ResourceState.ACQUIRING)
            return exc
        # Saved with the next change: until then the record only causes another restart.
        current[index] = opened.in_state(ResourceState.OWNED)
        logger.info(
            "Session %r: %s the %s of local port %d",
            self.handle_id,
            "moved" if moved else "restored",
            self._noun,
            tunnel.caller_port,
        )
        return None

    def _require_private_directory(self, tunnel: _T) -> None:
        """Make the directory of a tunnel's control socket if it is gone.

        A recorded tunnel can outlive it: a restart of this machine empties `/tmp`.

        Args:
            tunnel: The tunnel.

        Raises:
            ForwardSetupError: If the directory can't be made or isn't private.
        """
        directory = Path(tunnel.control_path).parent
        if not make_private(directory):
            msg = f"SSH control directory {str(directory)!r} is not a private directory"
            raise ForwardSetupError(msg)

    async def _close_unopened(self, tunnel: _T) -> None:
        """Close the master of a tunnel that couldn't be opened, logging a failure to.

        Args:
            tunnel: The tunnel.
        """
        try:
            await self._close(tunnel)
        except Exception as close_error:
            logger.warning(
                "Session %r: could not close the SSH master of the %s of local port %d "
                "after it failed to open: %s",
                self.handle_id,
                self._noun,
                tunnel.caller_port,
                type(close_error).__name__,
            )

    def _proven_open(self, tunnel: _T) -> bool:
        """Return whether a live master is known to carry its tunnel.

        A master answers a health check whether or not its forwarding was added, so only a
        tunnel recorded owned is known to have one. Any other was interrupted between
        starting its master and recording the tunnel owned.

        Args:
            tunnel: A recorded tunnel whose master answers a health check.

        Returns:
            `True` if the master needs no restart; `False` otherwise.
        """
        return tunnel.state is ResourceState.OWNED

    def _unknown_port_message(self, caller_port: int) -> str:
        """Describe a local port no tunnel of this session serves.

        Args:
            caller_port: The port asked for.

        Returns:
            The error message.
        """
        return f"No {self._noun} of this session is offered on local port {caller_port}"

    @property
    def _lock(self) -> ResourceLock:
        """The session's resource lock, shared by every object built for it.

        Returns:
            The re-entrant lock.
        """
        return self.registry.resource_lock(self.handle_id)

    def _control_directory(self) -> Path | None:
        """Return the directory control sockets live in, `None` for a local session.

        Returns:
            The private control directory, or `None` when the session owns no tunnel.

        Raises:
            ForwardSetupError: If a remote session has nowhere private for its sockets.
        """
        if self.host is None:
            return None
        directory = control_directory()
        if directory is None:
            msg = "No private directory is available for forward control sockets"
            raise ForwardSetupError(msg)
        return directory

    def _control_path(self, directory: Path, caller_port: int) -> str:
        """Return the control socket path of this session's tunnel serving one local port.

        Args:
            directory: The private control directory.
            caller_port: The caller's port the tunnel serves.

        Returns:
            The control socket path.
        """
        return str(directory / self._socket_name(caller_port))

    def _socket_name(self, caller_port: int) -> str:
        """Name the control socket of this session's tunnel serving one local port.

        Args:
            caller_port: The caller's port the tunnel serves.

        Returns:
            The socket's file name.
        """
        return f"{self._socket_prefix}-{self.handle_id}-{caller_port}"

    def _check_control_path(self, tunnel: _T) -> None:
        """Reject a recorded control socket this manager wouldn't have named.

        The socket is closed and, once nothing answers on it, removed, so a record naming
        another file or another SSH master's socket must not be acted on. The directory is
        recognized by its name, not compared with `control_directory()`, whose parent
        follows `XDG_RUNTIME_DIR` and the temporary directory: a record written by a
        process with another environment stays releasable.

        Args:
            tunnel: A recorded tunnel.

        Raises:
            ForwardConfigurationError: If the tunnel names a control socket that isn't
                `<prefix>-<handle>-<local port>` in a directory named by `control_directory_name()`,
                or a local session's tunnel names one at all.
        """
        path = tunnel.control_path
        if not path:
            return
        expected = self._socket_name(tunnel.caller_port)
        parsed = Path(path)
        if (
            self.host is None
            or not parsed.is_absolute()
            or os.path.normpath(path) != path
            or parsed.name != expected
            or parsed.parent.name != control_directory_name()
        ):
            msg = (
                f"Recorded {self._noun} control_path {path!r} is not {expected!r} in a "
                f"{control_directory_name()!r} directory"
            )
            raise ForwardConfigurationError(msg)

    async def _release(self, current: list[_T], indices: Iterable[int]) -> list[CleanupFailure]:
        """Close the chosen tunnels, recording each one released as it closes.

        Args:
            current: The list of every tunnel in the record, updated in place.
            indices: The positions in `current` of the tunnels to close.

        Returns:
            A failure record for each tunnel that couldn't be closed.
        """
        failures: list[CleanupFailure] = []
        for index in indices:
            tunnel = current[index]
            if not (tunnel.tunnelled and tunnel.state.needs_release):
                current[index] = tunnel.in_state(ResourceState.RELEASED)
                continue
            try:
                await self._close(tunnel)
            except Exception as exc:
                failures.append(
                    CleanupFailure(
                        self._resource_type, self._resource_type, str(tunnel.caller_port), exc
                    )
                )
                continue
            current[index] = tunnel.in_state(ResourceState.RELEASED)
            self._persist(current)
        return failures

    async def _health_of(self, tunnel: _T) -> ForwardHealth:
        """Check one tunnel's master.

        Args:
            tunnel: The tunnel to check.

        Returns:
            The observed health. A tunnel that owns no master is always healthy. One whose control
            socket isn't in a private directory is absent, since another user could answer there.
        """
        if not tunnel.tunnelled:
            return ForwardHealth.HEALTHY
        if not is_private(Path(tunnel.control_path).parent):
            return ForwardHealth.ABSENT
        try:
            await self._run_ssh(self._control_command(tunnel, "check"))
        except TransportError as exc:
            logger.debug(
                "Session %r: no SSH master answers for the %s of local port %d: %s",
                self.handle_id,
                self._noun,
                tunnel.caller_port,
                type(exc).__name__,
            )
            return ForwardHealth.ABSENT
        return ForwardHealth.HEALTHY

    async def _close(self, tunnel: _T, *, absent: bool = False) -> None:
        """Ask one tunnel's master to exit, accepting a master that is already gone.

        The control socket is on the caller's machine, where this process runs, so it is
        inspected and removed directly rather than through `runner`. A master that runs without
        its socket is found by its arguments and ended by a signal, also if another one answers.

        Args:
            tunnel: The tunnel to close.
            absent: `True` if a check just found no master, so that a hanging one isn't waited for
                twice.

        Raises:
            ForwardConfigurationError: If something other than a socket of this user is
                at the control path.
            ForwardSetupError: If ssh could read the session's host as something else.
            TransportError: If the master can't be checked although it still runs, doesn't
                accept the exit request, or runs without its socket and can't be ended.
        """
        path = tunnel.control_path
        # Checked first: a master isn't asked to exit through anything but its own socket.
        present = _own_socket_at(path)
        if absent or await self._health_of(tunnel) is ForwardHealth.ABSENT:
            if present and _answers(path):
                # Its socket stays: without it, ssh could never ask the master to exit.
                msg = f"The SSH master at {path!r} still runs, but ssh can't check it"
                raise TransportError(msg)
            # Nothing listens there, but a master that lost its socket may still run.
            if await end_masters(path):
                logger.info(
                    "Session %r: ended the SSH master of the %s of local port %d, whose control "
                    "socket was gone",
                    self.handle_id,
                    self._noun,
                    tunnel.caller_port,
                )
            if present:
                # One local system call; a worker thread would cost more than it frees.
                Path(path).unlink(missing_ok=True)  # noqa: ASYNC240
            return
        await self._run_ssh(self._control_command(tunnel, "exit"))
        # An earlier master can have lost this path to the one that answered.
        await end_masters(path)

    def _still_runs(self, tunnel: _T, health: ForwardHealth) -> bool:
        """Return whether a tunnel's master runs, although ssh may have failed to check it.

        Args:
            tunnel: The tunnel, whose control socket is inspected.
            health: The health that ssh reported.
        """
        path = tunnel.control_path
        try:
            return health is ForwardHealth.HEALTHY or (_own_socket_at(path) and _answers(path))
        except ForwardConfigurationError:
            return False

    async def _run_ssh(self, command: str) -> str:
        """Run one `ssh` command on the caller's machine for a limited time.

        Args:
            command: The command.

        Returns:
            The standard output of the command.

        Raises:
            TransportError: If the command fails, or doesn't end in time. It is then killed.
        """
        try:
            return await within(self.runner.run(command), SSH_TIMEOUT_SECONDS)
        except TimeoutError:
            msg = f"ssh did not end within {SSH_TIMEOUT_SECONDS:g} seconds"
            raise TransportError(msg) from None

    def _require_host(self) -> str:
        """Return the host a tunnel runs to.

        The host is checked here, where ssh is about to read it, rather than when the
        manager is built. A session with no running tunnel can then still be released when
        ssh would misread its recorded host.

        Returns:
            The session's host.

        Raises:
            ForwardSetupError: If the session runs on the local machine, or ssh could read
                its host as something else.
        """
        if self.host is None:
            msg = "A session on the local machine has no host to forward from"
            raise ForwardSetupError(msg)
        try:
            validate_host(self.host)
        except ValueError as exc:
            raise ForwardSetupError(str(exc)) from exc
        return self.host

    def _master_command(self, tunnel: _T) -> str:
        """Build the command starting one tunnel's SSH master in the background.

        The master carries nothing until `_add_forwarding` asks it to; see the module
        docstring. It also refuses agent and X11 forwarding and a configured
        `LocalCommand`, none of which a tunnel needs.

        Args:
            tunnel: The tunnel to establish.

        Returns:
            The SSH command string.

        Raises:
            ForwardSetupError: If the session has no host to forward from, or ssh could
                read its host as something else.
        """
        host = self._require_host()
        return shlex.join(
            ssh_argv(
                # One ssh program serves the whole library, so a tunnel follows whatever
                # the SSH transport was pointed at. This reads the base class, not the
                # transport instance the session holds, so a subclass that overrides it
                # doesn't carry over here: repoint SSHTransport by assignment.
                SSHTransport.executable,
                [
                    *master_options(tunnel.control_path),
                    "-f",
                    "-N",
                    "-o",
                    "BatchMode=yes",
                    # Without it, a ProxyCommand or ProxyJump process keeps the standard
                    # error of this command open for as long as the master runs, and
                    # reading it would never end. It also overrides a configured time
                    # after which an idle master exits.
                    "-o",
                    "ControlPersist=yes",
                    *NO_FORWARDING_OPTIONS,
                ],
                host,
            )
        )

    def _control_command(self, tunnel: _T, action: str, *arguments: str) -> str:
        """Build a command addressing one tunnel's master.

        The command reads no ssh_config, for the reason in the module docstring; it only
        talks to the control socket.

        Args:
            tunnel: The tunnel to address.
            action: A multiplexing command such as `check`, `exit`, or `forward`.
            *arguments: The further arguments for the action, such as a forwarding.

        Returns:
            The SSH command string.

        Raises:
            ForwardSetupError: If ssh could read the session's host as something else.
        """
        return shlex.join(
            ssh_argv(
                SSHTransport.executable,
                ["-F", "/dev/null", "-S", tunnel.control_path, "-O", action, *arguments],
                self._require_host(),
            )
        )

    def _persist(self, tunnels: Sequence[_T]) -> None:
        """Record the current ownership of every tunnel, if the session has a record.

        Args:
            tunnels: The tunnels to record.
        """
        if self.registry.get_record(self.handle_id) is None:
            return
        self.registry.update_session_data(
            self.handle_id, {self._record_key: [tunnel.to_dict() for tunnel in tunnels]}
        )

    async def _rollback(
        self,
        existing: Sequence[_T],
        started: Sequence[_T],
    ) -> None:
        """Release the tunnels a failed `start` call started.

        The record it leaves keeps `existing` and any tunnel that couldn't be closed, so
        the session still owns, and later releases, everything that may be running. No
        failure is raised, since the caller raises the one that caused the rollback; each is
        logged instead.

        Args:
            existing: The tunnels the session owned before the `start` call.
            started: The tunnels of that call that may run.
        """
        current = [*existing, *started]
        failures: list[CleanupFailure] = []
        outcome = ""
        for index in range(len(existing), len(current)):
            # A record that can't be saved must not keep the other tunnels open. The last save below
            # has every change, and reports the error.
            with contextlib.suppress(Exception):
                failures += await self._release(current, [index])
        try:
            self._persist(
                [
                    tunnel
                    for index, tunnel in enumerate(current)
                    if index < len(existing) or tunnel.state is not ResourceState.RELEASED
                ],
            )
            outcome = "; it stays recorded"
        except Exception as exc:
            logger.warning(
                "Session %r: could not finish rolling back its %ss: %s",
                self.handle_id,
                self._noun,
                type(exc).__name__,
            )
        for failure in failures:
            logger.warning(
                "Session %r: could not close the %s of local port %s during rollback%s: %s",
                self.handle_id,
                self._noun,
                failure.locator,
                outcome,
                type(failure.error).__name__,
            )


def _own_socket_at(path: str) -> bool:
    """Return whether a socket of this user is at a path, without following a symlink.

    A directory of another user holds none. That user made it after the one of the master was gone.

    Args:
        path: A control socket path.

    Returns:
        `True` if this user's socket is there; `False` if nothing is.

    Raises:
        ForwardConfigurationError: If anything else is there.
    """
    try:
        if Path(path).parent.lstat().st_uid != os.getuid():
            return False
        info = Path(path).lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        msg = f"Control path {path!r} is not a socket of this user, so it is left alone"
        raise ForwardConfigurationError(msg)
    return True


def _answers(path: str) -> bool:
    """Return whether a process listens on a control socket.

    A failed `ssh -O check` doesn't tell: ssh also fails if it can't run.

    Args:
        path: A control socket path.

    Returns:
        `False` if the socket is gone, or no process listens on it; `True` otherwise.
    """
    with socket.socket(socket.AF_UNIX) as client:
        # A listener whose queue is full fails the call at once, and still listens.
        client.settimeout(0)
        try:
            client.connect(path)
        except (ConnectionRefusedError, FileNotFoundError):
            return False
        except OSError:
            return True
    return True
