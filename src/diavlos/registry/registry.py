# SPDX-License-Identifier: Apache-2.0
"""In-memory registry of session metadata."""

from collections.abc import Callable
from typing import Any, ClassVar, NamedTuple

from diavlos.exceptions import RegistryDataError, SessionStateError
from diavlos.registry.resource_lock import ResourceLock
from diavlos.registry.schema import (
    SCHEMA_VERSION,
    SessionRecordState,
    register_schema,
    validate_registry_data,
    validate_session_data,
    validate_state_transition,
)
from diavlos.session_type import session_type_name


class UnreadableRecord(NamedTuple):
    """A stored record that this version can't read.

    Attributes:
        reason: Why the record can't be read.
        record: The record as it is stored, which can have any shape.
    """

    reason: str
    record: object


class SessionRegistry:
    """In-memory store of session metadata.

    Persistence is the caller's responsibility: `data` is a plain, JSON-compatible dictionary
    that can be serialized and passed back to the constructor. Pass `on_change` to persist it
    after every mutation. Session lifecycles need each step to be durable before they act.
    `FileSessionRegistry` is a ready-made alternative that saves to a JSON file.

    Each entry holds a `schema_version`, the session `type`, its lifecycle `state`, the
    Diavlos-managed session `data`, and an opaque `user_data` value that Diavlos stores but
    never reads or validates. `diavlos.registry.schema` owns that shape.

    Attributes:
        data: The registry contents, shaped as `{"sessions": {handle_id: {"schema_version", "type",
            "state", "data", "user_data"}}}`.
        unreadable: The stored records that this version can't read, by handle. `data` doesn't hold
            them, and the methods that read or change one record raise `RegistryDataError` for
            them. Only `FileSessionRegistry` has any, because this class refuses them.
    """

    _UNSET: ClassVar[Any] = object()
    """Sentinel for an omitted `user_data` argument, because `None` is a valid value."""

    data: dict[str, Any]
    unreadable: dict[str, UnreadableRecord]

    def __init__(
        self,
        data: dict[str, Any] | None = None,
        *,
        on_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Initialize the session registry.

        Args:
            data: The previously exported registry contents. Used by reference. Defaults to
                an empty registry.
            on_change: An optional callback invoked with `data` after every mutation. It should
                durably persist the data before returning. If it raises, the mutation is rolled back
                in memory and the exception propagates to the caller.

        Raises:
            RegistryDataError: If `data` isn't valid registry data.
        """
        if data is None:
            data = {"sessions": {}}
        else:
            validate_registry_data(data)
        self.data = data
        self.unreadable = {}
        self._on_change = on_change
        self._resource_locks: dict[str, ResourceLock] = {}

    @classmethod
    def register_schema(cls, session_type: str, schema: type, *, stages_mounts: bool) -> None:
        """Register the session-data schema for a session type.

        Args:
            session_type: The name of the session type the schema applies to.
            schema: The TypedDict describing that type's session data, with a required `handle_id:
                str` and `host: str | None`.
            stages_mounts: `True` if sessions of this type stage their mounts in the session root;
                `False` otherwise. Must match the `stages_mounts` of their runtime.

        Raises:
            TypeError: If the schema can't describe registry data.
            ValueError: If the session type isn't a valid name.
        """
        register_schema(session_type, schema, stages_mounts=stages_mounts)

    @staticmethod
    def validate(data: object) -> None:
        """Check that `data` is valid registry contents.

        Args:
            data: The candidate registry contents, typically deserialized by the caller.

        Raises:
            RegistryDataError: If the structure or any session entry is invalid.
        """
        validate_registry_data(data)

    @staticmethod
    def validate_session(handle_id: str, session_type: object, session_data: object) -> None:
        """Check one session's data against the schema for its type.

        Args:
            handle_id: The registry key for the session.
            session_type: The session type value.
            session_data: The session data to check.

        Raises:
            RegistryDataError: If the handle is unsafe, the type is unknown, or the data doesn't
                match its schema.
        """
        validate_session_data(handle_id, session_type, session_data)

    def set_record(
        self,
        handle_id: str,
        session_data: dict[str, Any],
        session_type: str,
        user_data: object = _UNSET,
        *,
        state: SessionRecordState = SessionRecordState.ACTIVE,
    ) -> None:
        """Store or update a session.

        Args:
            handle_id: The unique handle identifier for the session.
            session_data: The session data matching the schema for `session_type`.
            session_type: The registered type of session, such as `SessionType.DOCKER`.
            user_data: The opaque caller data associated with the session. If omitted, an existing
                session keeps its current value and a new session gets `None`.
            state: The lifecycle state for the session record.

        Raises:
            RegistryDataError: If the handle isn't a safe path component or the session data doesn't
                match its schema.
            SessionStateError: If replacing a record would make an illegal transition.
        """
        validate_session_data(handle_id, session_type, session_data)
        if (current := self.get_record(handle_id)) is not None:
            current_state = SessionRecordState(current["state"])
            if state != current_state:
                validate_state_transition(handle_id, current_state, state)
        if user_data is self._UNSET:
            user_data = current.get("user_data") if current is not None else None
        self._commit(
            handle_id,
            {
                "schema_version": SCHEMA_VERSION,
                "type": session_type_name(session_type),
                "state": state.value,
                "data": session_data,
                "user_data": user_data,
            },
        )

    def get_record(self, handle_id: str) -> dict[str, Any] | None:
        """Retrieve the registry record of a session.

        Args:
            handle_id: The unique handle identifier for the session.

        Returns:
            The stored record, not a copy, or `None` if the handle isn't registered. Its `data` key
            holds the session data.

        Raises:
            RegistryDataError: If the handle is in `unreadable`.
        """
        if handle_id in self.unreadable:
            msg = f"Can't read the record: {self.unreadable[handle_id].reason}"
            raise RegistryDataError(msg)
        sessions: dict[str, dict[str, Any]] = self.data["sessions"]
        return sessions.get(handle_id)

    def resource_lock(self, handle_id: str) -> ResourceLock:
        """Return the lock serializing changes to one session's owned resources.

        Each change rewrites the session's whole recorded list of a resource, so every
        object built for the session must share one lock. The lock serializes only the
        tasks of one event loop, not separate processes that share serialized registry data.

        Args:
            handle_id: The unique handle identifier for the session.

        Returns:
            The session's re-entrant lock, created on first use.
        """
        return self._resource_locks.setdefault(handle_id, ResourceLock())

    def get_user_data(self, handle_id: str) -> Any:  # noqa: ANN401 - only the caller knows the type
        """Retrieve the caller data associated with a session.

        Args:
            handle_id: The unique handle identifier for the session.

        Returns:
            The stored user data (`None` if unset).

        Raises:
            KeyError: If the session isn't in the registry.
        """
        if (record := self.get_record(handle_id)) is None:
            raise KeyError(handle_id)
        return record["user_data"]

    def set_user_data(self, handle_id: str, user_data: object) -> None:
        """Replace the caller data associated with a session.

        Args:
            handle_id: The unique handle identifier for the session.
            user_data: The opaque caller data to store.

        Raises:
            KeyError: If the session isn't in the registry.
        """
        if (record := self.get_record(handle_id)) is None:
            raise KeyError(handle_id)
        self._commit(handle_id, {**record, "user_data": user_data})

    def delete_record(self, handle_id: str) -> None:
        """Remove a session from the registry, if it is registered.

        Args:
            handle_id: The unique handle identifier for the session.
        """
        if self.get_record(handle_id) is not None:
            self._commit(handle_id, None)
        self._resource_locks.pop(handle_id, None)

    def transition_state(
        self, handle_id: str, state: SessionRecordState, updates: dict[str, Any] | None = None
    ) -> None:
        """Advance a session record through its legal lifecycle.

        Args:
            handle_id: The unique handle identifier for the session.
            state: The target lifecycle state.
            updates: The values to merge into the record's data dictionary in the same change.

        Raises:
            SessionStateError: If the handle is missing or the transition is illegal.
            RegistryDataError: If the merged data doesn't match the session schema.
        """
        record = self._require_record(handle_id)
        validate_state_transition(handle_id, SessionRecordState(record["state"]), state)
        if updates:
            record = {**record, "data": {**record["data"], **updates}}
            validate_session_data(handle_id, record["type"], record["data"])
        self._commit(handle_id, {**record, "state": state.value})

    def update_session_data(self, handle_id: str, updates: dict[str, Any]) -> None:
        """Merge backend or ownership data into a session record.

        Args:
            handle_id: The unique handle identifier for the session.
            updates: The values to merge into the record's data dictionary.

        Raises:
            SessionStateError: If the handle isn't registered.
            RegistryDataError: If the merged data doesn't match the session schema.
        """
        record = self._require_record(handle_id)
        merged = {**record["data"], **updates}
        validate_session_data(handle_id, record["type"], merged)
        self._commit(handle_id, {**record, "data": merged})

    def list_handles(self, *, include_incomplete: bool = False) -> list[str]:
        """List stored session handle IDs.

        Args:
            include_incomplete: If `True`, also lists creating and cleanup-pending records.

        Returns:
            A list of session handle IDs.
        """
        if include_incomplete:
            return list(self.data["sessions"])
        return [
            handle_id
            for handle_id, record in self.data["sessions"].items()
            if record["state"] == SessionRecordState.ACTIVE
        ]

    def _commit(self, handle_id: str, record: dict[str, Any] | None) -> None:
        """Replace or remove one record, then notify `on_change`, rolling back on failure.

        Args:
            handle_id: The unique handle identifier for the session.
            record: The new record, or `None` to remove the session.
        """
        sessions = self.data["sessions"]
        previous = sessions.get(handle_id)
        # A removed record loses its position, so a rollback restores the whole mapping.
        snapshot = list(sessions.items()) if record is None and self._on_change else None
        if record is None:
            del sessions[handle_id]
        else:
            sessions[handle_id] = record
        if self._on_change is None:
            return
        try:
            self._on_change(self.data)
        except BaseException:
            if snapshot is not None:
                sessions.clear()
                sessions.update(snapshot)
            elif previous is None:
                del sessions[handle_id]
            else:
                sessions[handle_id] = previous
            raise

    def _require_record(self, handle_id: str) -> dict[str, Any]:
        """Return a registered record or raise a lifecycle error.

        Args:
            handle_id: The unique handle identifier for the session.

        Returns:
            The registry record for the session.

        Raises:
            SessionStateError: If the handle isn't registered.
        """
        record = self.get_record(handle_id)
        if record is None:
            message = f"Session {handle_id!r} is not registered"
            raise SessionStateError(message)
        return record
