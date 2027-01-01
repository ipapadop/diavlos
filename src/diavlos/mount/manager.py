# SPDX-License-Identifier: Apache-2.0
"""Provider-independent orchestration for session-owned mounts."""

import asyncio
import logging
import posixpath
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import PurePosixPath
from typing import ClassVar, NoReturn, assert_never, cast

from diavlos.concurrency import map_bounded, settled, was_abandoned
from diavlos.exceptions import (
    CleanupFailure,
    MountCleanupError,
    MountConfigurationError,
    MountRecoveryError,
    MountSetupError,
    TransportError,
)
from diavlos.mount.directories import DirectoryState, MountDirectories
from diavlos.mount.models import (
    MountHealth,
    MountSpec,
    ResolvedMount,
    SSHFSConfig,
)
from diavlos.mount.provider import MountProvider
from diavlos.mount.records import parse_mounts
from diavlos.mount.sshfs import SSHFSProvider
from diavlos.registry import SessionRegistry
from diavlos.registry.resource_lock import ResourceLock
from diavlos.registry.resources import OwnedResource, ResourceState, parse_owned_resource
from diavlos.registry.schema import stages_mounts, validate_handle_id
from diavlos.session_root import MOUNTS_DIRECTORY, recorded_session_root
from diavlos.transport import Transport
from diavlos.transport.releasing import releasing

logger = logging.getLogger(__name__)


class MountManager:
    """The mounts of one session: their setup, health checks, reconciliation, and release.

    The session record, not this object, holds the mounts and the SSHFS configuration they
    are made with. Each method that changes the mounts holds the session's resource lock
    while it reads and rewrites the record, so several objects built for one session see
    each other's changes.
    """

    _HEALTH_PROBE_WORKERS: ClassVar[int] = 8
    _HANDLE_DIRECTORY_FIELD: ClassVar[str] = "mount_handle_directory"
    _LATE_DIRECTORY_FIELD: ClassVar[str] = "mount_late_directory"

    def __init__(
        self,
        transport: Transport,
        registry: SessionRegistry,
        handle_id: str,
        *,
        provider: MountProvider | None = None,
    ) -> None:
        """Initialize mount orchestration for one session.

        Args:
            transport: The destination-host command transport.
            registry: The persistent session ownership registry.
            handle_id: The handle of the session whose mounts this manages.
            provider: The destination-host mount implementation. Defaults to SSHFS, configured from
                the recorded `mount_config` when this manager first makes mounts or checks their
                health. Releasing a mount never reads that configuration.

        Raises:
            RegistryDataError: If the handle isn't a safe path component.
        """
        self.transport = transport
        self.registry = registry
        self.handle_id = validate_handle_id(handle_id)
        self._given_provider = provider
        self._built_provider: tuple[SSHFSConfig, SSHFSProvider] | None = None
        self._directories = MountDirectories(transport)

    @staticmethod
    def validate_specs(specs: Sequence[MountSpec]) -> None:
        """Reject untyped, duplicate, and nested public mount targets.

        Args:
            specs: The complete declared mount sequence.

        Raises:
            MountConfigurationError: If an item isn't a `MountSpec` or two targets overlap.
        """
        targets: list[PurePosixPath] = []
        for spec in specs:
            # The annotation can't stop a caller passing something else.
            if not isinstance(spec, MountSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
                msg = f"Mount declarations must contain only MountSpec values: {spec!r}"
                raise MountConfigurationError(msg)
            target = PurePosixPath(posixpath.normpath(spec.target_path))
            for prior in targets:
                if target == prior:
                    msg = f"Mount declarations contain duplicate target {spec.target_path!r}"
                    raise MountConfigurationError(msg)
                if target.is_relative_to(prior) or prior.is_relative_to(target):
                    msg = (
                        "Mount declarations contain nested targets "
                        f"{str(prior)!r} and {spec.target_path!r}"
                    )
                    raise MountConfigurationError(msg)
            targets.append(target)

    @property
    def items(self) -> list[ResolvedMount]:
        """The mounts the session record names, empty without a record.

        Returns:
            The recorded mounts.

        Raises:
            MountConfigurationError: If the recorded mounts are malformed, or one names a host path
                this manager wouldn't have resolved.
        """
        record = self.registry.get_session(self.handle_id)
        if record is None:
            return []
        mounts = parse_mounts(record["data"].get("mounts"))
        staged = stages_mounts(record["type"])
        for mount in mounts:
            self._check_host_path(mount, staged=staged)
        return mounts

    @property
    def late_directory(self) -> str:
        """The staged directory that mounts added to a running container go under.

        A container binds it with `rslave` propagation, so a mount made beneath it on the
        host after the container starts still appears inside.

        Returns:
            The directory path on the destination host.
        """
        return str(PurePosixPath(self._handle_root(), "late"))

    def late_host_path(self, spec: MountSpec) -> str:
        """Return where a mount added to a running container is made on the host.

        Args:
            spec: The mount, whose target is a direct child of the container's late-mount
                root.

        Returns:
            The path under `late_directory` named after the target.
        """
        name = PurePosixPath(posixpath.normpath(spec.target_path)).name
        return str(PurePosixPath(self.late_directory, name))

    async def prepare(
        self,
        specs: Sequence[MountSpec],
        *,
        staged: bool,
        late: bool = False,
    ) -> list[ResolvedMount]:
        """Prepare a new session's declared mounts transactionally, in declaration order.

        The record must already hold the session's `mount_config`.

        Args:
            specs: The complete mount declaration sequence.
            staged: If `True`, mounts under the session's private staging directory. If `False`,
                mounts at each declared target. Runtimes with their own mount namespace, such as
                Docker containers, bind the staged paths to the declared targets instead.
            late: If `True`, also creates `late_directory`, for mounts added once the runtime runs.
                Requires `staged`, and is prepared even when `specs` is empty.

        Returns:
            The resolved owned mounts in declaration order.

        Raises:
            MountConfigurationError: If an item isn't a `MountSpec`, two targets overlap, or `late`
                is `True` without `staged`.
            MountSetupError: If setup fails. The mounts this call made are released first;
                `cleanup_error` holds any release failure.
        """
        if late and not staged:
            msg = "A late mount directory exists only in the staging directory"
            raise MountConfigurationError(msg)
        self.validate_specs(specs)
        mounts = self._resolve(specs, staged=staged)
        if not mounts and not late:
            return []

        async with self._lock:
            processed: list[int] = []
            handle_directory_claimed = False
            try:
                self._persist_mounts(mounts)
                if staged:
                    self._persist_handle_directory(
                        ResourceState.PLANNED,
                        directory_created=False,
                    )
                await self._mount_provider().check_capabilities()
                if staged:
                    await self._require_new_handle_directory()

                if staged:
                    # Every target is inside the directory just found absent.
                    mounts[:] = [replace(mount, directory_created=True) for mount in mounts]
                else:
                    await self._claim_targets(mounts, range(len(mounts)))
                self._persist_mounts(mounts)

                if staged:
                    self._persist_handle_directory(
                        ResourceState.ACQUIRING,
                        directory_created=True,
                    )
                    handle_directory_claimed = True
                    await self._create_directory(self._handle_root())
                    self._persist_handle_directory(
                        ResourceState.OWNED,
                        directory_created=True,
                    )
                if late:
                    await self._claim_late_directory()

                await self._mount_each(mounts, range(len(mounts)), processed)
            except (Exception, asyncio.CancelledError) as exc:

                async def roll_back(failures: list[CleanupFailure]) -> None:
                    """Release the mounts, then the directories they were made in."""
                    await self._rollback_prepare(mounts, processed, failures)
                    if late:
                        await self._release_late_directory(failures)
                    if handle_directory_claimed:
                        await self._release_handle_directory(failures)

                msg = f"Could not prepare mounts for session {self.handle_id!r}: {exc}"
                raise await self._rolled_back(exc, roll_back, msg) from exc
            self._log_mounted(mounts)
            return mounts

    async def add(
        self,
        specs: Sequence[MountSpec],
        config: SSHFSConfig | None = None,
        *,
        resolve: Callable[[Sequence[MountSpec]], list[ResolvedMount]] | None = None,
    ) -> list[ResolvedMount]:
        """Mount more sources for a running session, after the ones it already owns.

        A session mounts everything with one configuration. The first mount records `config`;
        later calls may omit it. A session that has no mounts, such as after a first mount that
        failed, takes a new one.

        Args:
            specs: The mounts to add.
            config: The SSHFS configuration, required only if the record holds none yet.
            resolve: A function that resolves the new mounts to their destination-host paths.
                Defaults to making each one at its declared target.

        Returns:
            The new mounts, owned.

        Raises:
            MountConfigurationError: If a new target duplicates or nests with another, or
                the configuration is missing or differs from the recorded one.
            MountSetupError: If setup fails. The mounts this call made are released first, and the
                ones the session already owned are left alone. `cleanup_error` holds any release
                failure; a mount that couldn't be released stays recorded.
        """
        async with self._lock:
            self.validate_specs(specs)
            if not specs:
                return []
            recorded = self._recorded_config()
            first_config = None
            if recorded is None or (config is not None and config != recorded):
                if recorded is not None and self.items:
                    msg = "This session already mounts with a different SSHFSConfig"
                    raise MountConfigurationError(msg)
                # The annotation can't stop a caller passing something else.
                if not isinstance(config, SSHFSConfig):
                    msg = "A session's first mount requires a typed SSHFSConfig"
                    raise MountConfigurationError(msg)
                first_config = config
            mounts = resolve(specs) if resolve is not None else self._resolve(specs, staged=False)
            if first_config is not None:
                # Recorded only once the mounts are accepted, so a refused first mount
                # leaves no configuration behind.
                self.registry.update_session_data(
                    self.handle_id, {"mount_config": first_config.to_dict()}
                )
            return await self._add_resolved(mounts)

    async def health_all(self, mounts: Sequence[ResolvedMount]) -> list[MountHealth]:
        """Probe every mount's health concurrently, in declaration order.

        A probe only reads from the destination host, so probes can safely overlap.

        Args:
            mounts: The resolved mounts to inspect.

        Returns:
            The health of each mount, in declaration order.

        Raises:
            MountConfigurationError: If the record holds no SSHFS configuration to probe
                with, or a malformed one.
            MountRecoveryError: If a mount can't be inspected. The first failure in declaration
                order is raised, whichever probe finished first.
        """
        if not mounts:
            return []
        # The provider is built here, not in the probes, so that a malformed configuration is
        # reported as such and not as a mount that couldn't be inspected. Unlike release,
        # this method validates the configuration, because reconciliation calls it and may
        # then mount again.
        provider = self._mount_provider()
        return await map_bounded(
            self._HEALTH_PROBE_WORKERS, partial(self._health_of, provider), mounts
        )

    async def reconcile(self) -> list[ResolvedMount]:
        """Verify or safely restore every recorded mount.

        The recorded state and the observed health decide what happens to a mount:

        - A planned mount was recorded by an addition that was interrupted before it changed
          the destination. Its record is dropped.
        - A released mount was being removed when the removal was interrupted. Its record is
          dropped, unless the mount with its tag is still at its path. That mount is an
          error, because the session no longer owns it.
        - An acquiring mount that isn't healthy was being added when the addition was
          interrupted. It is released, and its record is dropped. A healthy one is kept.
        - An owned mount that is missing or stale is made again under a new tag. It is
          recorded as restoring meanwhile, so that an attempt that was interrupted is stopped
          before the next one.
        - An owned mount replaced by one without its tag is an error. The replacement is never
          unmounted or mounted over.

        A staged mount whose point is named by its tag is never made again. A new mount needs
        a new tag and so a new point, which the container that binds the old point wouldn't
        see.

        Returns:
            The reconciled owned mounts.

        Raises:
            MountConfigurationError: If recorded public targets overlap, or the recorded
                SSHFS configuration is malformed or missing for recorded mounts.
            MountRecoveryError: If a mount can't be inspected or safely restored, or its path holds
                a mount Diavlos didn't make.
        """
        async with self._lock:
            # A session that takes late mounts holds a configuration from creation. Reading it
            # here reports a malformed one at rebuild, even before any mount is recorded.
            self._recorded_config()
            mounts = self.items
            if not mounts:
                return []
            self.validate_specs([mount.spec for mount in mounts])
            provider = self._mount_provider()
            kept = await self._drop_interrupted(mounts)
            reconciled = [mount for mount, _ in kept]
            for index, (mount, probed) in enumerate(kept):
                if probed in {MountHealth.ABSENT, MountHealth.STALE} and self._named_by_tag(mount):
                    msg = (
                        f"Staged mount at {mount.host_path!r} is {probed.value}; its point "
                        "is named by its tag, so it cannot be made again"
                    )
                    raise MountRecoveryError(msg)
                await self._recover(provider, reconciled, index, probed)
            self._log_reconciled(kept, dropped=len(mounts) - len(kept))
            return reconciled

    async def release_all(self) -> None:
        """Attempt every recorded mount release in reverse declaration order.

        The late-mount and handle directories, if recorded, are removed last.

        Raises:
            MountCleanupError: If one or more mounts or directories remain unreleased.
            MountConfigurationError: If the recorded mounts are malformed, or one names a host path
                this manager wouldn't have resolved.
        """
        async with self._lock:
            released = self.items
            failures: list[CleanupFailure] = []
            for index in range(len(released) - 1, -1, -1):
                try:
                    await self._release_at(released, index)
                except Exception as exc:
                    mount = released[index]
                    failures.append(
                        CleanupFailure("mount", mount.provider_type, mount.host_path, exc)
                    )

            await self._release_late_directory(failures)
            await self._release_handle_directory(failures)
            if failures:
                msg = "One or more mounts could not be released"
                raise MountCleanupError(msg, failures)

    async def remove(self, target_path: str) -> list[ResolvedMount]:
        """Unmount one mount and stop recording it, leaving the others in place.

        Args:
            target_path: The declared target of the mount to release.

        Returns:
            The mounts the session still owns.

        Raises:
            MountConfigurationError: If no mount has `target_path` as its target, or the
                recorded mounts are malformed.
            MountCleanupError: If the mount couldn't be released; it stays recorded.
        """
        async with self._lock:
            current = self.items
            wanted = posixpath.normpath(target_path)
            index = next(
                (
                    i
                    for i, mount in enumerate(current)
                    if posixpath.normpath(mount.spec.target_path) == wanted
                ),
                None,
            )
            if index is None:
                msg = f"No mount of this session has target {target_path!r}"
                raise MountConfigurationError(msg)
            remaining = [*current[:index], *current[index + 1 :]]

            async def release() -> None:
                """Release the mount and stop recording it."""
                # Changes nothing, but fails now rather than after the mount is gone if the
                # record can't be saved, as when another process changed the session.
                self._persist_mounts(current)
                await self._release_at(current, index)
                self._persist_mounts(remaining)
                logger.info(
                    "Session %r: no longer owns a mount at %r",
                    self.handle_id,
                    current[index].spec.target_path,
                )

            try:
                # One step: a mount that is gone but still recorded would be made again.
                await settled(releasing(release()))
            except Exception as exc:
                mount = current[index]
                failure = CleanupFailure("mount", mount.provider_type, mount.host_path, exc)
                msg = f"Mount at {target_path!r} could not be released"
                raise MountCleanupError(msg, [failure]) from exc
            return remaining

    @property
    def _lock(self) -> ResourceLock:
        """The session's resource lock, shared by every object built for it.

        Returns:
            The re-entrant lock.
        """
        return self.registry.resource_lock(self.handle_id)

    def _recorded(self, field: str) -> object:
        """Return one field of the session's data, or `None` if it isn't recorded."""
        record = self.registry.get_session(self.handle_id)
        return None if record is None else record["data"].get(field)

    def _recorded_config(self) -> SSHFSConfig | None:
        """Return the SSHFS configuration the record holds, if any.

        Returns:
            The configuration, or `None` if the session has none yet.

        Raises:
            MountConfigurationError: If the recorded configuration is malformed.
        """
        config_data = self._recorded("mount_config")
        if config_data is None:
            return None
        if not isinstance(config_data, Mapping):
            msg = "Mounted registry data requires serialized SSHFSConfig"
            raise MountConfigurationError(msg)
        return SSHFSConfig.from_dict(cast("Mapping[str, object]", config_data))

    def _mount_provider(self) -> MountProvider:
        """Return the provider making this session's mounts.

        Returns:
            The provider given at construction, or SSHFS with the recorded configuration.

        Raises:
            MountConfigurationError: If no provider was given and the record holds no
                configuration, or a malformed one.
        """
        if self._given_provider is not None:
            return self._given_provider
        config = self._require_config()
        # Another manager of this session can have recorded a new configuration.
        if self._built_provider is None or self._built_provider[0] != config:
            self._built_provider = config, SSHFSProvider(self.transport, config)
        return self._built_provider[1]

    def _probe_provider(self) -> MountProvider:
        """Return a provider that can probe and unmount this session's mounts.

        Probing and unmounting act on the recorded host path and tag alone, so they don't
        read the recorded configuration, and a malformed or missing one never blocks release.

        Returns:
            The provider making this session's mounts, or SSHFS without a configuration.
        """
        if self._given_provider is not None:
            return self._given_provider
        if self._built_provider is not None:
            return self._built_provider[1]
        # Not kept, so a later mount still builds its provider from the configuration.
        return SSHFSProvider(self.transport)

    def _require_config(self) -> SSHFSConfig:
        """Return the SSHFS configuration the record must hold once it names mounts.

        Returns:
            The recorded configuration.

        Raises:
            MountConfigurationError: If the record holds no configuration, or a malformed
                one.
        """
        config = self._recorded_config()
        if config is None:
            msg = "Recorded mounts require a serialized SSHFSConfig"
            raise MountConfigurationError(msg)
        return config

    async def _add_resolved(self, mounts: Sequence[ResolvedMount]) -> list[ResolvedMount]:
        """Mount resolved sources after the ones the record already holds.

        Args:
            mounts: The new mounts, already resolved to their destination-host paths.

        Returns:
            The new mounts, owned.

        Raises:
            MountConfigurationError: If a new target duplicates or nests with another.
            MountSetupError: If setup fails; the mounts this call made are released first.
        """
        existing = self.items
        self.validate_specs([mount.spec for mount in [*existing, *mounts]])
        current = [*existing, *mounts]
        first = len(existing)
        processed: list[int] = []
        try:
            self._persist_mounts(current)
            await self._mount_provider().check_capabilities()
            await self._claim_targets(current, range(first, len(current)))
            self._persist_mounts(current)
            await self._mount_each(current, range(first, len(current)), processed)
        except (Exception, asyncio.CancelledError) as exc:

            async def roll_back(failures: list[CleanupFailure]) -> None:
                """Release the new mounts, and stop recording the ones that are gone."""
                await self._rollback_prepare(current, processed, failures)
                # A mount whose release failed stays recorded, so the session still owns it.
                self._persist_mounts(
                    [
                        mount
                        for index, mount in enumerate(current)
                        if index < first or mount.state.needs_release
                    ],
                )

            msg = f"Could not add mounts to session {self.handle_id!r}: {exc}"
            raise await self._rolled_back(exc, roll_back, msg) from exc
        self._log_mounted(current[first:])
        return current[first:]

    async def _rolled_back(
        self,
        error: BaseException,
        roll_back: Callable[[list[CleanupFailure]], Awaitable[None]],
        message: str,
    ) -> MountSetupError:
        """Roll back a failed setup to its end, and return the error that reports it.

        If the setup or this rollback is cancelled, what the rollback couldn't release is
        logged, because the cancellation that is raised doesn't tell.

        Args:
            error: The exception that ended the setup. A cancellation is raised again, without a
                rollback if the step it interrupted may still take effect.
            roll_back: A function that releases what the setup made, and appends a cleanup failure
                record to its argument for anything that couldn't be released.
            message: The message of the error.

        Returns:
            The error for the caller to raise, with any failure of the rollback.
        """
        if was_abandoned(error):
            self._log_abandoned()
            raise error
        failures: list[CleanupFailure] = []
        cancelled = isinstance(error, asyncio.CancelledError)
        try:
            await settled(releasing(roll_back(failures)))
        except asyncio.CancelledError as exc:
            cancelled = True
            if was_abandoned(exc):
                self._log_abandoned()
            raise
        except Exception as exc:
            if cancelled:
                logger.warning(
                    "Session %r: could not finish rolling back its mounts: %s",
                    self.handle_id,
                    type(exc).__name__,
                )
            else:
                # Raised alone, it would hide why the setup failed and what is still mounted.
                failures.append(CleanupFailure("registry", "registry", self.handle_id, exc))
        finally:
            for failure in failures if cancelled else ():
                logger.warning(
                    "Session %r: could not release the %s at %r: %s",
                    self.handle_id,
                    failure.resource_type,
                    failure.locator,
                    type(failure.error).__name__,
                )
        if cancelled:
            raise error
        cleanup_error = (
            MountCleanupError("Mount setup rollback was incomplete", failures) if failures else None
        )
        return MountSetupError(message, cleanup_error=cleanup_error)

    def _log_abandoned(self) -> None:
        """Log that a cancelled setup leaves its records, since a step wasn't waited for."""
        logger.warning(
            "Session %r: a mount setup was cancelled during a step that may still take "
            "effect; its mounts stay recorded, since one may still be made",
            self.handle_id,
        )

    def _log_mounted(self, mounts: Sequence[ResolvedMount]) -> None:
        """Log each mount of a setup that succeeded as a whole.

        Args:
            mounts: The mounts it made.
        """
        for mount in mounts:
            logger.info(
                "Session %r: mounted %r at %r",
                self.handle_id,
                mount.spec.source_path,
                mount.spec.target_path,
            )

    def _log_reconciled(
        self, probed: Sequence[tuple[ResolvedMount, MountHealth]], *, dropped: int
    ) -> None:
        """Log what a successful reconciliation dropped and which mounts it made again.

        Args:
            probed: The list of every reconciled mount, with the health it had before.
            dropped: The number of records of interrupted additions and removals that it dropped.
        """
        if dropped:
            logger.debug(
                "Session %r: dropped %d interrupted mount records", self.handle_id, dropped
            )
        for mount, health in probed:
            if health is not MountHealth.HEALTHY:
                logger.info(
                    "Session %r: restored the mount at %r, which was %s",
                    self.handle_id,
                    mount.host_path,
                    health.value,
                )

    async def _recover(
        self,
        provider: MountProvider,
        mounts: list[ResolvedMount],
        index: int,
        probed: MountHealth,
    ) -> None:
        """Make one recorded mount again for `reconcile()`, unless it is healthy.

        Args:
            provider: The provider of the mounts.
            mounts: The recorded mounts, updated in place.
            index: The position of the mount.
            probed: The health of the mount.

        Raises:
            MountRecoveryError: If the mount can't be inspected or safely restored, or its path
                holds a mount Diavlos didn't make.
        """
        mount = mounts[index]
        try:
            health = await self._without_unfinished(provider, mount, probed)
            if health is MountHealth.HEALTHY:
                self._reconcile_healthy(mounts, index)
                return
            if health is MountHealth.ABSENT:
                await self._require_recovery_target(mount)
            elif health is MountHealth.STALE:
                await provider.unmount(mount.host_path, mount.tag)
                await self._require_recovery_empty(mount.host_path)
            elif health is MountHealth.FOREIGN:
                self._refuse_foreign(mount)
            else:
                assert_never(health)

            mounts[index] = replace(
                mount, state=ResourceState.RESTORING, tag=ResolvedMount.new_tag()
            )
            self._persist_mounts(mounts)
            await settled(provider.mount(mounts[index]))
            mounts[index] = replace(mounts[index], state=ResourceState.OWNED)
            self._persist_mounts(mounts)
        except MountRecoveryError:
            raise
        except Exception as exc:
            msg = f"Could not recover mount at {mount.host_path!r}"
            raise MountRecoveryError(msg) from exc

    async def _drop_interrupted(
        self, mounts: Sequence[ResolvedMount]
    ) -> list[tuple[ResolvedMount, MountHealth]]:
        """Stop recording the mounts of interrupted additions and removals.

        Args:
            mounts: The list of every mount in the record.

        Returns:
            The mounts to keep, with their health.

        Raises:
            MountRecoveryError: If a mount can't be inspected, an unfinished one can't be released,
                or a released one is still at its path.
        """
        candidates = [mount for mount in mounts if mount.state is not ResourceState.PLANNED]
        kept: list[tuple[ResolvedMount, MountHealth]] = []
        for mount, health in zip(candidates, await self.health_all(candidates), strict=True):
            if mount.state is ResourceState.ACQUIRING and health is not MountHealth.HEALTHY:
                try:
                    await self._release_mount(self._probe_provider(), mount, known_mounted=False)
                except Exception as exc:
                    msg = f"Could not give up the unfinished mount at {mount.host_path!r}"
                    raise MountRecoveryError(msg) from exc
            elif mount.state is not ResourceState.RELEASED:
                kept.append((mount, health))
            elif health in {MountHealth.HEALTHY, MountHealth.STALE}:
                msg = (
                    f"{health.value.capitalize()} mount at {mount.host_path!r} conflicts "
                    f"with {mount.state.value!r} ownership state"
                )
                raise MountRecoveryError(msg)
        if len(kept) != len(mounts):
            self._persist_mounts([mount for mount, _ in kept])
        return kept

    async def _claim_targets(self, mounts: list[ResolvedMount], indices: Iterable[int]) -> None:
        """Check that each target is free, and mark the ones this call must create.

        Args:
            mounts: The mounts being prepared, updated in place.
            indices: The positions in `mounts` to check.

        Raises:
            MountSetupError: If a target is mounted, or exists and isn't an empty directory.
        """
        for index in indices:
            directory_state = await self._available_target_state(mounts[index].host_path)
            mounts[index] = replace(
                mounts[index],
                directory_created=directory_state is DirectoryState.ABSENT,
            )

    async def _mount_each(
        self,
        mounts: list[ResolvedMount],
        indices: Iterable[int],
        processed: list[int],
    ) -> None:
        """Mount each chosen mount in order, recording it before and after.

        Args:
            mounts: The list of every mount in the record, updated in place.
            indices: The positions in `mounts` to mount.
            processed: The positions this call started on, appended to for rollback.
        """
        for index in indices:
            mounts[index] = self._next_attempt(mounts[index])
            self._persist_mounts(mounts)
            processed.append(index)
            if mounts[index].directory_created:
                try:
                    await self._create_directory(mounts[index].host_path)
                except MountSetupError as exc:
                    cause = exc.__cause__
                    if isinstance(cause, TransportError) and cause.exit_code is not None:
                        # The host refused, for example because someone else has made the directory
                        # since it was seen absent. Then a release must not remove it.
                        mounts[index] = replace(mounts[index], directory_created=False)
                        self._persist_mounts(mounts)
                    raise
            # A mount that a cancellation stopped waiting for could still be made on the
            # destination, after a release has looked for it.
            await settled(self._mount_provider().mount(mounts[index]))
            mounts[index] = replace(mounts[index], state=ResourceState.OWNED)
            self._persist_mounts(mounts)

    async def _release_at(self, mounts: list[ResolvedMount], index: int) -> None:
        """Unmount one recorded mount and remove the directory Diavlos made for it.

        If the path holds a mount without the recorded tag, the recorded mount is gone and
        another one replaced it. The replacement and the directory under it are left alone,
        and the recorded mount is marked released with a warning.

        Args:
            mounts: The list of every mount in the record, updated in place.
            index: The position in `mounts` to release.
        """
        mount = mounts[index]
        if mount.state is ResourceState.RELEASED:
            return
        if mount.state is not ResourceState.PLANNED:
            await self._release_mount(self._probe_provider(), mount, known_mounted=False)
        mounts[index] = replace(mount, state=ResourceState.RELEASED)
        self._persist_mounts(mounts)

    def _next_attempt(self, mount: ResolvedMount) -> ResolvedMount:
        """Return a mount marked as acquiring, with the tag for its next mount attempt.

        The caller records the tag before it makes the mount, so a crash between the two
        steps leaves a record that still tells this mount from any other at the path. A
        planned mount staged at the point its tag names keeps that tag for its one attempt;
        `reconcile` never makes such a mount again.

        Args:
            mount: The mount to make.

        Returns:
            The mount, acquiring, with a fresh tag or the one its point is named by.
        """
        first = mount.state is ResourceState.PLANNED and self._named_by_tag(mount)
        tag = mount.tag if first else ResolvedMount.new_tag()
        return replace(mount, state=ResourceState.ACQUIRING, tag=tag)

    @staticmethod
    def _refuse_foreign(mount: ResolvedMount) -> NoReturn:
        """Refuse to recover a mount whose path holds a mount Diavlos didn't make.

        Args:
            mount: The recorded mount.

        Raises:
            MountRecoveryError: Always.
        """
        msg = (
            f"Mount at {mount.host_path!r} is not the one Diavlos made; the session no "
            "longer owns a mount there"
        )
        raise MountRecoveryError(msg)

    async def _release_mount(
        self, provider: MountProvider, mount: ResolvedMount, *, known_mounted: bool
    ) -> None:
        """Unmount a mount and remove its directory, unless another mount replaced it.

        Args:
            provider: The provider that can probe and unmount the mount.
            mount: The recorded mount.
            known_mounted: `True` if this process just made the mount, so it needs no probe; `False`
                otherwise.
        """
        health = None
        if not known_mounted:
            health = await provider.health(mount.host_path, mount.tag)
            health = await self._without_unfinished(provider, mount, health)
        if health is MountHealth.FOREIGN:
            logger.warning(
                "Session %r: %s does not hold the recorded mount %s; "
                "leaving that mount and its directory",
                self.handle_id,
                mount.host_path,
                mount.tag,
            )
            return
        if health is not MountHealth.ABSENT:
            await provider.unmount(mount.host_path, mount.tag)
        if mount.directory_created:
            await self._directories.remove_owned(mount.host_path)

    @staticmethod
    async def _without_unfinished(
        provider: MountProvider, mount: ResolvedMount, health: MountHealth
    ) -> MountHealth:
        """Return a mount's health once nothing can change it by still making the mount.

        Args:
            provider: The provider that can probe the mount.
            mount: The recorded mount.
            health: The health just observed.

        Returns:
            The same health, or a new observation if an unfinished attempt was stopped.
        """
        if not mount.state.unfinished or health is MountHealth.HEALTHY:
            return health
        await provider.stop_unfinished(mount.tag)
        return await provider.health(mount.host_path, mount.tag)

    @staticmethod
    async def _health_of(provider: MountProvider, mount: ResolvedMount) -> MountHealth:
        """Probe one mount, naming it in any failure the provider doesn't already name.

        Args:
            provider: The provider that can probe the mount.
            mount: The resolved mount to inspect.

        Returns:
            The observed mount health.

        Raises:
            MountRecoveryError: If the mount can't be inspected.
        """
        try:
            return await provider.health(mount.host_path, mount.tag)
        except MountRecoveryError:
            raise
        except Exception as exc:
            msg = f"Could not recover mount at {mount.host_path!r}"
            raise MountRecoveryError(msg) from exc

    def _resolve(
        self,
        specs: Sequence[MountSpec],
        *,
        staged: bool,
    ) -> list[ResolvedMount]:
        """Resolve public targets to destination-host paths.

        Args:
            specs: The public mount declarations.
            staged: `True` if targets resolve under the session's handle directory; `False`
                otherwise.

        Returns:
            The resolved mounts in declaration order.

        """
        if not staged:
            return [ResolvedMount(spec, spec.target_path) for spec in specs]
        return [self._staged(spec) for spec in specs]

    def _staged(self, spec: MountSpec) -> ResolvedMount:
        """Resolve a declared mount to its staged point, under the session's handle directory.

        The point is named by the mount's tag, chosen here, so no other mount ever uses it. No
        other user can create anything in the session root. The mount at the point can
        therefore only be this one.

        Args:
            spec: The declared mount.

        Returns:
            The mount, planned at its staged point.
        """
        tag = ResolvedMount.new_tag()
        return ResolvedMount(spec, str(PurePosixPath(self._handle_root(), tag)), tag=tag)

    def _named_by_tag(self, mount: ResolvedMount) -> bool:
        """Return whether a mount is staged at the point its tag names.

        Args:
            mount: A recorded mount.

        Returns:
            `True` if the mount is staged; `False` otherwise.
        """
        return PurePosixPath(mount.host_path) == PurePosixPath(self._handle_root(), mount.tag)

    def _check_host_path(self, mount: ResolvedMount, *, staged: bool) -> None:
        """Reject a recorded host path this manager wouldn't have resolved.

        Release and recovery unmount, create, and remove the host path, so a record naming
        any other directory must not be acted on. A mount made at its declared target
        records that target as given, a late one `<handle directory>/late/<target name>`, and
        a staged one `<handle directory>/<tag>`.

        Args:
            mount: A recorded mount.
            staged: `True` if the session stages every mount, so none may be at its target; `False`
                otherwise.

        Raises:
            MountConfigurationError: If the host path is none of these.
        """
        if not staged and mount.host_path == mount.spec.target_path:
            return
        if self._named_by_tag(mount):
            return
        late = PurePosixPath(self.late_host_path(mount.spec))
        if late != PurePosixPath(self.late_directory) and PurePosixPath(mount.host_path) == late:
            return
        msg = (
            f"Recorded host_path {mount.host_path!r} is neither the mount's target nor a path "
            f"Diavlos stages under {self._handle_root()!r}"
        )
        raise MountConfigurationError(msg)

    async def _require_new_handle_directory(self) -> None:
        """Require that the session's handle directory doesn't exist yet.

        Raises:
            MountSetupError: If the handle directory already exists.
        """
        handle_root = self._handle_root()
        if await self._directories.state(handle_root) is not DirectoryState.ABSENT:
            msg = f"Handle directory {handle_root!r} already exists"
            raise MountSetupError(msg)

    async def _available_target_state(self, mount_path: str) -> DirectoryState:
        """Return absent or empty state for an unoccupied setup target.

        Args:
            mount_path: The destination path the mount uses.

        Returns:
            The state of the target, which is absent or an empty directory.

        Raises:
            MountSetupError: If the target is mounted, or exists and isn't an empty directory.
        """
        if await self._probe_provider().health(mount_path) is not MountHealth.ABSENT:
            msg = f"Target {mount_path!r} is already mounted"
            raise MountSetupError(msg)
        directory_state = await self._directories.state(mount_path)
        if directory_state not in {DirectoryState.ABSENT, DirectoryState.EMPTY}:
            msg = f"Target {mount_path!r} is not an empty directory"
            raise MountSetupError(msg)
        return directory_state

    async def _rollback_prepare(
        self,
        mounts: list[ResolvedMount],
        processed: Sequence[int],
        failures: list[CleanupFailure],
    ) -> None:
        """Release the mounts that a failed setup attempt started to make.

        Args:
            mounts: The mounts being set up, updated in place as they are released.
            processed: The indices of mounts the attempt started on, in order.
            failures: The cleanup failure records, appended to for each mount that couldn't be
                released.
        """
        provider = self._probe_provider()
        for index in reversed(processed):
            mount = mounts[index]
            try:
                await self._release_mount(
                    provider, mount, known_mounted=mount.state is ResourceState.OWNED
                )
                mounts[index] = replace(mount, state=ResourceState.RELEASED)
                self._persist_mounts(mounts)
            except Exception as exc:
                failures.append(CleanupFailure("mount", mount.provider_type, mount.host_path, exc))

    async def _require_recovery_empty(self, mount_path: str) -> None:
        """Require an existing empty directory before a recovery mount.

        Args:
            mount_path: The destination path to remount.

        Raises:
            MountRecoveryError: If the path isn't an empty directory.
        """
        if await self._directories.state(mount_path) is not DirectoryState.EMPTY:
            msg = f"Recovery at {mount_path!r} would hide files or replace an unsafe target"
            raise MountRecoveryError(msg)

    async def _require_recovery_target(self, mount: ResolvedMount) -> None:
        """Prepare a target for a recovery mount, recreating one Diavlos owns.

        A directory the record proves Diavlos created can vanish with its mount, for example
        when the destination reboots and the target was under `/tmp`. Recreating it restores
        exactly what this session made. Any other target must already be an empty directory.

        Args:
            mount: The mount being recovered.

        Raises:
            MountRecoveryError: If the target can't be used safely.
            MountSetupError: If the directory can't be recreated.
        """
        if mount.directory_created and await self._directories.state(mount.host_path) is (
            DirectoryState.ABSENT
        ):
            await self._create_directory(mount.host_path)
            return
        await self._require_recovery_empty(mount.host_path)

    def _reconcile_healthy(self, mounts: list[ResolvedMount], index: int) -> None:
        """Record a healthy mount as owned, if an interrupted setup left it unfinished.

        Args:
            mounts: The mounts being reconciled, updated in place. Each is owned or unfinished,
                because `_drop_interrupted` keeps no other.
            index: The index of the healthy mount.
        """
        mount = mounts[index]
        if mount.state is ResourceState.OWNED:
            return
        mounts[index] = replace(mount, state=ResourceState.OWNED)
        self._persist_mounts(mounts)
        logger.debug(
            "Session %r: adopted the healthy mount at %r left by an interrupted setup",
            self.handle_id,
            mount.host_path,
        )

    def _persist_mounts(self, mounts: Sequence[ResolvedMount]) -> None:
        """Persist the complete mount state sequence atomically through the registry.

        Args:
            mounts: The complete mount sequence to record.
        """
        self.registry.update_session_data(
            self.handle_id,
            {"mounts": [mount.to_dict() for mount in mounts]},
        )

    def _persist_handle_directory(
        self,
        state: ResourceState,
        *,
        directory_created: bool,
    ) -> None:
        """Persist ownership of the session's handle directory.

        Args:
            state: The ownership state to record.
            directory_created: `True` if Diavlos created the directory; `False` otherwise.
        """
        self.registry.update_session_data(
            self.handle_id,
            {
                self._HANDLE_DIRECTORY_FIELD: {
                    "path": self._handle_root(),
                    "state": state.value,
                    "directory_created": directory_created,
                }
            },
        )

    async def _claim_late_directory(self) -> None:
        """Create the late-mount directory, recording it before and after.

        The handle directory it lives in must already be owned.
        """
        self._persist_late_directory(ResourceState.ACQUIRING)
        await self._create_directory(self.late_directory)
        self._persist_late_directory(ResourceState.OWNED)

    def _persist_late_directory(self, state: ResourceState) -> None:
        """Persist ownership of the late-mount directory, which Diavlos always creates.

        Args:
            state: The ownership state to record.
        """
        resource = OwnedResource(self.late_directory, state)
        self.registry.update_session_data(
            self.handle_id, {self._LATE_DIRECTORY_FIELD: resource.to_dict("path")}
        )

    async def _release_late_directory(self, failures: list[CleanupFailure]) -> None:
        """Remove the late-mount directory if the record proves Diavlos claimed it.

        The caller releases the mounts in it first. A directory that still holds one is
        reported as a failure.

        Args:
            failures: The cleanup failure records, appended to on failure.
        """
        raw_late = self._recorded(self._LATE_DIRECTORY_FIELD)
        if raw_late is None:
            return
        path = self.late_directory
        try:
            resource = self._validated_directory(raw_late, "late mount directory", path)
            if resource.needs_release:
                await self._directories.remove_owned(path)
                self._persist_late_directory(ResourceState.RELEASED)
        except Exception as exc:
            failures.append(CleanupFailure("mount", "directory", path, exc))

    def _handle_root(self) -> str:
        """Return the session's handle directory, `<session root>/mounts`.

        This directory is the private staging directory that `prepare` describes.

        Returns:
            The handle directory path.
        """
        return str(self._session_root() / MOUNTS_DIRECTORY)

    def _session_root(self) -> PurePosixPath:
        """Return the root that the record of the session names.

        Raises:
            MountConfigurationError: If the session has no record, or its root is malformed or not
                one of this session.
        """
        record = self.registry.get_session(self.handle_id)
        data: dict[str, object] = {} if record is None else record["data"]
        return recorded_session_root(data, self.handle_id, MountConfigurationError)

    async def _create_directory(self, path: str) -> None:
        """Create a directory for a mount, in the verified session root if it belongs there."""
        await settled(self._directories.create(path, self._session_root()))

    async def _release_handle_directory(
        self,
        failures: list[CleanupFailure],
    ) -> None:
        """Remove the handle directory if the record proves Diavlos claimed it.

        Args:
            failures: The cleanup failure records, appended to on failure.
        """
        raw_handle = self._recorded(self._HANDLE_DIRECTORY_FIELD)
        if raw_handle is None:
            return

        handle_root = self._handle_root()
        try:
            state, directory_created = self._validated_handle_directory(raw_handle, handle_root)
            if state is ResourceState.RELEASED:
                return
            if self._handle_directory_requires_removal(
                state,
                directory_created=directory_created,
            ):
                await self._directories.remove_owned(handle_root)
            self._persist_handle_directory(
                ResourceState.RELEASED,
                directory_created=directory_created,
            )
        except Exception as exc:
            failures.append(CleanupFailure("mount", "directory", handle_root, exc))

    @staticmethod
    def _validated_directory(raw: object, what: str, expected_path: str) -> OwnedResource:
        """Validate persisted ownership of a directory mounts are made in.

        Args:
            raw: The persisted directory record.
            what: The noun for the directory in error messages.
            expected_path: The directory the record must describe.

        Returns:
            The recorded ownership.

        Raises:
            MountConfigurationError: If the record is malformed or names another path.
        """
        resource = parse_owned_resource(raw, "path", what, MountConfigurationError)
        if resource.locator != expected_path:
            msg = f"Persisted {what} has an unexpected locator"
            raise MountConfigurationError(msg)
        return resource

    @classmethod
    def _validated_handle_directory(
        cls,
        raw_handle: object,
        expected_path: str,
    ) -> tuple[ResourceState, bool]:
        """Validate persisted handle-directory ownership metadata.

        Args:
            raw_handle: The persisted handle-directory metadata.
            expected_path: The handle directory the record must describe.

        Returns:
            The recorded ownership state and whether Diavlos created the directory.

        Raises:
            MountConfigurationError: If the metadata is malformed or unexpected.
        """
        resource = cls._validated_directory(raw_handle, "mount handle directory", expected_path)
        directory_created = cast("Mapping[str, object]", raw_handle).get("directory_created")
        if not isinstance(directory_created, bool):
            msg = "Persisted mount handle directory ownership must be boolean"
            raise MountConfigurationError(msg)
        return resource.state, directory_created

    @staticmethod
    def _handle_directory_requires_removal(
        state: ResourceState,
        *,
        directory_created: bool,
    ) -> bool:
        """Return whether persisted state proves Diavlos claimed the directory.

        Args:
            state: The recorded ownership state.
            directory_created: `True` if Diavlos created the directory; `False` otherwise.

        Returns:
            `True` if the directory must be removed during cleanup; `False` otherwise.

        Raises:
            MountConfigurationError: If state and ownership disagree.
        """
        if state.needs_release:
            if not directory_created:
                msg = "Persisted mount handle state lacks directory ownership"
                raise MountConfigurationError(msg)
            return True
        if directory_created:
            msg = "Planned mount handle directory cannot already be Diavlos-created"
            raise MountConfigurationError(msg)
        return False
