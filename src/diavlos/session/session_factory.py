# SPDX-License-Identifier: Apache-2.0
"""Creation, rebuilding, and cleanup of sessions by their type."""

import importlib
import logging
from collections.abc import Callable
from functools import partial
from typing import Any, ClassVar, TypeVar

from diavlos.concurrency import call_in_thread
from diavlos.registry import SessionRegistry
from diavlos.registry.schema import validate_handle_id
from diavlos.runtime.runtime import Runtime, RuntimeStatus
from diavlos.session_type import SessionType, session_type_name
from diavlos.transport import Transport

from .ended_session import EndedSession
from .session import Session

_S = TypeVar("_S", bound=Session)

logger = logging.getLogger(__name__)

_LAZY_BACKENDS: dict[str, str] = {SessionType.DOCKER: "diavlos.session.docker_session"}
"""Built-in backends imported on first lookup, so that importing Diavlos skips their SDKs."""

_FIRST_AUTOMATIC: tuple[str, ...] = (SessionType.TMUX, SessionType.SCREEN, SessionType.DTACH)
"""The types that rank before custom types in automatic creation. Docker ranks after them."""


class SessionFactory:
    """Factory that creates, rebuilds, and cleans up sessions of the registered classes."""

    _session_classes: ClassVar[dict[str, type[Session]]] = {}

    @classmethod
    def register(cls, session_type: str, session_class: type[Session]) -> None:
        """Register a session class with the factory.

        A class registered for a session type that already has one replaces it.

        Args:
            session_type: The session type to register: a `SessionType`, or a new name that
                `session_type_name` accepts.
            session_class: The class to associate with the session type.

        Raises:
            TypeError: If the class doesn't define a valid `registry_schema`, or a `runtime_class`
                whose `session_type` is the type registered.
            ValueError: If the session type isn't a valid name.
        """
        name = session_type_name(session_type)
        schema = getattr(session_class, "registry_schema", None)
        if schema is None:
            msg = f"{session_class.__name__} must define registry_schema"
            raise TypeError(msg)
        runtime = getattr(session_class, "runtime_class", None)
        if runtime is None:
            msg = f"{session_class.__name__} must define runtime_class"
            raise TypeError(msg)
        # The runtime writes its own type into each record it creates.
        if runtime.session_type != name:
            msg = (
                f"{session_class.__name__} cannot be registered as {name!r}: its runtime_class "
                f"creates sessions of type {session_type_name(runtime.session_type)!r}"
            )
            raise TypeError(msg)
        SessionRegistry.register_schema(name, schema, stages_mounts=runtime.stages_mounts)
        cls._session_classes[name] = session_class

    @classmethod
    async def automatic_classes(cls, *, docker: bool) -> list[type[Session]]:
        """Return the classes that take part in automatic creation, the preferred one first.

        The order is tmux, screen, dtach, custom types in the order of registration, and Docker.

        Args:
            docker: If `True`, include Docker, which imports the Docker SDK.

        Returns:
            The classes that set `automatic` to `True` themselves. An inherited value doesn't count,
            so that a registered subclass takes part only if its author chose so.
        """
        if docker:
            await cls._get_session_class(SessionType.DOCKER)
        names = [name for name in _FIRST_AUTOMATIC if name in cls._session_classes]
        names += [
            name
            for name in cls._session_classes
            if name not in _FIRST_AUTOMATIC and name != SessionType.DOCKER
        ]
        if docker:
            names.append(SessionType.DOCKER)
        return [
            session_class
            for name in names
            if vars(session_class := cls._session_classes[name]).get("automatic", False)
        ]

    @classmethod
    async def rebuild(
        cls,
        session_type_val: str,
        data: dict[str, Any],
        transport: Transport,
        registry: SessionRegistry,
    ) -> Session:
        """Reconstruct a session instance from registry data.

        Args:
            session_type_val: The string value of the session type.
            data: The raw data from the session registry.
            transport: The transport instance to use for the session.
            registry: The session registry instance.

        Returns:
            A reconstructed session instance.

        Raises:
            ValueError: If no class is registered for the session type.
        """
        session_class = await cls._get_session_class(session_type_val)
        logger.debug("Rebuilding session %r from its record", data.get("handle_id"))
        return await session_class.from_registry_data(data, transport, registry)

    @classmethod
    async def runtime_class(cls, session_type: str) -> type[Runtime]:
        """Return the runtime class of a session type.

        Args:
            session_type: The name of the session type.

        Returns:
            The class.

        Raises:
            ValueError: If no class is registered for the session type.
        """
        return (await cls._get_session_class(session_type)).runtime_class

    @classmethod
    async def runtime_status(
        cls,
        record: dict[str, Any],
        transport: Transport,
    ) -> RuntimeStatus:
        """Inspect the runtime of a registry record without rebuilding its session.

        Args:
            record: The registry record.
            transport: The transport used to inspect the runtime.

        Returns:
            The observed runtime status.

        Raises:
            ValueError: If the record's session type has no registered class.
        """
        session_class = await cls._get_session_class(record["type"])
        return await session_class.record_runtime_status(record["data"], transport)

    @classmethod
    async def ended_session(
        cls, record: dict[str, Any], transport: Transport
    ) -> EndedSession | None:
        """Return what is left of a session whose runtime is gone.

        Args:
            record: The registry record.
            transport: The transport reaching the session host.

        Returns:
            The ended session, or `None` if its backend leaves no jobs.

        Raises:
            ValueError: If the record's session type has no registered class.
            SessionSetupError: If the record doesn't name a valid session root.
        """
        session_class = await cls._get_session_class(record["type"])
        job_host = session_class.record_job_host(record["data"], transport)
        return None if job_host is None else EndedSession(record["data"]["handle_id"], job_host)

    @classmethod
    async def cleanup(
        cls,
        handle_id: str,
        record: dict[str, Any],
        transport: Transport,
        registry: SessionRegistry,
        *,
        kill_children: bool = True,
    ) -> None:
        """Release the resources of a registry record and delete it.

        Args:
            handle_id: The handle of the record, in any lifecycle state.
            record: The registry record.
            transport: The transport used to release resources.
            registry: The registry holding the record.
            kill_children: If `True`, also kills the processes that outlive the runtime. If `False`,
                leaves them running.

        Raises:
            ValueError: If the record's session type has no registered class, or is Docker and
                `kill_children` is `False`.
            RegistryDataError: If the handle isn't a safe path component; nothing is released and
                the record is kept.
            SessionCleanupError: If any resource can't be released.
        """
        validate_handle_id(handle_id)
        session_class = await cls._get_session_class(record["type"])
        await session_class.cleanup_record(
            handle_id, record, transport, registry, kill_children=kill_children
        )

    @classmethod
    async def create(
        cls,
        session_type_val: SessionType | str,
        transport: Transport,
        registry: SessionRegistry,
        **kwargs: Any,
    ) -> Session:
        """Create a new session of the specified type and initialize its remote environment.

        Args:
            session_type_val: The type of session to create: a `SessionType`, or the name of
                a registered session type.
            transport: The transport instance to use for the session.
            registry: The session registry instance.
            **kwargs: The additional arguments required for session initialization. An optional
                `user_data` value is stored in the registry alongside the session.

        Returns:
            A newly created and initialized session instance.

        Raises:
            ValueError: If no class is registered for the session type.
            KeyError: If the created session didn't register itself; it is terminated.
        """
        session_class = await cls._get_session_class(session_type_val)
        user_data = kwargs.pop("user_data", None)
        session = await session_class.create(transport, registry, **kwargs)
        try:
            registry.set_user_data(session.handle_id, user_data)
        except Exception:
            try:
                await session.terminate()
            except Exception as exc:
                logger.warning(
                    "Could not terminate session %r after its user data was refused: %s",
                    session.handle_id,
                    type(exc).__name__,
                )
            raise
        return session

    @classmethod
    async def _get_session_class(cls, session_type_val: SessionType | str) -> type[Session]:
        """Return the registered class for a session type.

        Args:
            session_type_val: A `SessionType`, or the name of a registered session type.

        Returns:
            The registered session class.

        Raises:
            ValueError: If the type has no registered class.
        """
        session_class = cls._session_classes.get(session_type_val)
        if session_class is None and session_type_val in _LAZY_BACKENDS:
            # Importing the module registers its class. The Docker SDK takes long enough to import
            # that it would hold up the event loop.
            await call_in_thread(partial(importlib.import_module, _LAZY_BACKENDS[session_type_val]))
            session_class = cls._session_classes.get(session_type_val)
        if session_class is None:
            msg = f"No session class registered for type: {session_type_val}"
            raise ValueError(msg)
        return session_class


def register_session(session_type: str) -> Callable[[type[_S]], type[_S]]:
    """Return a decorator that registers a session class with `SessionFactory`.

    A new name adds a session type, which `Diavlos.create_session()` then takes and the
    registry then stores. See `docs/custom-backends.md`.

    Args:
        session_type: The session type of the decorated class: a `SessionType`, or a new
            name that `session_type_name` accepts.

    Returns:
        A decorator function that registers the class.
    """

    def decorator(cls: type[_S]) -> type[_S]:
        """Register the session class.

        Args:
            cls: The session class to register.

        Returns:
            The unmodified session class.
        """
        SessionFactory.register(session_type, cls)
        return cls

    return decorator
