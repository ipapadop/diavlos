# SPDX-License-Identifier: Apache-2.0
import json
import uuid
from typing import Any

import pytest

from diavlos import RegistryDataError, SessionStateError, SessionType
from diavlos.registry import SessionRecordState, SessionRegistry
from diavlos.registry.schema import MAX_HANDLE_ID_LENGTH, validate_handle_id

DOCKER = {
    "handle_id": "h",
    "host": "user@host",
    "container_id": "123",
    "image": "python:3.12",
    "stop_timeout": 1,
    "session_root": {"path": "/tmp/diavlos-session-h", "state": "planned"},
}
TMUX = {
    "handle_id": "h",
    "host": None,
    "session_name": "s",
    "workspace": "/w",
    "session_root": {"path": "/tmp/diavlos-session-h", "state": "planned"},
}
DTACH = {
    "handle_id": "h",
    "host": None,
    "workspace": "/w",
    "stop_timeout": 2,
    "session_root": {"path": "/tmp/diavlos-session-h", "state": "planned"},
}


def _registry_data(session_type: str, data: Any) -> dict[str, Any]:
    return {"sessions": {"h": _entry(session_type, data)}}


def _entry(session_type: str, data: Any, user_data: Any = None, state: str = "active") -> Any:
    return {
        "schema_version": 1,
        "type": session_type,
        "state": state,
        "data": data,
        "user_data": user_data,
    }


def test_round_trip() -> None:
    """Exported registry data can be serialized by the caller and restored."""
    registry = SessionRegistry()
    registry.set_session("h", DOCKER, session_type=SessionType.DOCKER)

    new_registry = SessionRegistry(json.loads(json.dumps(registry.data)))
    stored = new_registry.get_session("h")
    assert stored == _entry("docker", DOCKER)
    assert new_registry.list_sessions() == ["h"]


def test_registry_defaults_to_empty() -> None:
    registry = SessionRegistry()

    assert registry.data == {"sessions": {}}
    assert registry.list_sessions() == []


def test_supplied_data_is_referenced() -> None:
    data = _registry_data("tmux", TMUX)
    registry = SessionRegistry(data)

    registry.set_session("h2", {**TMUX, "handle_id": "h2"}, SessionType.TMUX)

    assert registry.data is data
    assert registry.list_sessions() == ["h", "h2"]


def test_registry_delete() -> None:
    registry = SessionRegistry()
    registry.set_session("h", DOCKER, SessionType.DOCKER)
    registry.delete_session("h")
    registry.delete_session("missing")
    assert registry.get_session("h") is None


@pytest.mark.parametrize(
    ("session_type", "data"),
    [
        (SessionType.DOCKER, DOCKER),
        (SessionType.TMUX, TMUX),
        (SessionType.DTACH, DTACH),
        ("tmux", TMUX),
    ],
)
def test_registry_stores_each_session_type(session_type: SessionType | str, data: Any) -> None:
    registry = SessionRegistry()
    registry.set_session("h", data, session_type=session_type)

    assert registry.get_session("h") == _entry(SessionType(session_type).value, data)
    SessionRegistry.validate(registry.data)


def test_session_type_is_required() -> None:
    registry = SessionRegistry()
    registry.set_session("h", DOCKER, SessionType.DOCKER)

    stored = registry.get_session("h")
    assert stored is not None
    assert stored["type"] == SessionType.DOCKER.value

    with pytest.raises(TypeError):
        registry.set_session("h2", DOCKER)


@pytest.mark.parametrize(
    ("data", "match"),
    [
        ([], "must be a dict, got list"),
        ({}, "'sessions' dict"),
        ({"sessions": []}, "'sessions' dict"),
        ({"sessions": {1: {"type": "docker", "data": DOCKER}}}, "handle 1 must be a str"),
        ({"sessions": {"h": "docker"}}, "must have exactly"),
        ({"sessions": {"h": {"type": "docker", "data": DOCKER}}}, "must have exactly"),
        ({"sessions": {"h": {**_entry("docker", DOCKER), "x": 1}}}, "must have exactly"),
        (_registry_data("custom", DOCKER), "unknown type 'custom'"),
        (_registry_data("docker", []), "data must be a dict"),
        (_registry_data("docker", TMUX), "missing fields: container_id, image"),
        (_registry_data("tmux", {**TMUX, "extra": 1}), "unknown fields: extra"),
        (_registry_data("dtach", {**DTACH, "keep_log": None}), "'keep_log' must be bool"),
        (
            _registry_data("tmux", {k: v for k, v in TMUX.items() if k != "session_root"}),
            "missing fields: session_root",
        ),
        (_registry_data("tmux", {**TMUX, "tagged": True}), "unknown fields: tagged"),
        (
            _registry_data("dtach", {**DTACH, "socket_path": "/tmp/s"}),
            "unknown fields: socket_path",
        ),
        (_registry_data("tmux", {**TMUX, "host": 1}), "'host' must be str | NoneType"),
        (_registry_data("docker", {**DOCKER, "handle_id": "other"}), "mismatched handle_id"),
    ],
)
def test_registry_rejects_invalid_data(data: Any, match: str) -> None:
    with pytest.raises(RegistryDataError, match=match):
        SessionRegistry(data)


def test_set_session_rejects_invalid_data() -> None:
    registry = SessionRegistry()

    with pytest.raises(RegistryDataError, match="missing fields"):
        registry.set_session("h", {"handle_id": "h"}, SessionType.TMUX)
    with pytest.raises(RegistryDataError, match="unknown type"):
        registry.set_session("h", DOCKER, "custom")

    assert registry.list_sessions() == []


@pytest.mark.parametrize(("session_type", "data"), [("docker", DOCKER), ("dtach", DTACH)])
@pytest.mark.parametrize("stop_timeout", [-1, True, 1.5, "3", None])
def test_rejects_bad_stop_timeouts(
    session_type: str, data: dict[str, Any], stop_timeout: object
) -> None:
    invalid = data | {"stop_timeout": stop_timeout}
    with pytest.raises(RegistryDataError, match="stop_timeout"):
        SessionRegistry(_registry_data(session_type, invalid))

    registry = SessionRegistry()
    with pytest.raises(RegistryDataError, match="stop_timeout"):
        registry.set_session("h", invalid, session_type)

    registry.set_session("h", data, session_type)
    with pytest.raises(RegistryDataError, match="stop_timeout"):
        registry.update_session_data("h", {"stop_timeout": stop_timeout})
    assert registry.get_session("h")["data"]["stop_timeout"] == data["stop_timeout"]


@pytest.mark.parametrize(("session_type", "data"), [("docker", DOCKER), ("dtach", DTACH)])
@pytest.mark.parametrize("stop_timeout", [0, 3])
def test_stop_timeout_round_trip(
    session_type: str, data: dict[str, Any], stop_timeout: int
) -> None:
    registry = SessionRegistry()
    registry.set_session("h", data | {"stop_timeout": stop_timeout}, session_type)

    restored = SessionRegistry(json.loads(json.dumps(registry.data)))

    assert restored.get_session("h")["data"]["stop_timeout"] == stop_timeout


@pytest.mark.parametrize("user_data", [None, {}, "", 0, [1, 2], {"owner": "me", "tags": ["a"]}])
def test_registry_round_trips_user_data(user_data: Any) -> None:
    registry = SessionRegistry()
    registry.set_session("h", DOCKER, SessionType.DOCKER, user_data=user_data)

    restored = SessionRegistry(json.loads(json.dumps(registry.data)))

    assert restored.get_user_data("h") == user_data


def test_user_data_is_optional() -> None:
    registry = SessionRegistry(_registry_data("docker", DOCKER))

    assert registry.get_user_data("h") is None


def test_any_user_data_object() -> None:
    marker = object()
    registry = SessionRegistry()
    registry.set_session("h", DOCKER, SessionType.DOCKER, user_data=marker)

    assert registry.get_user_data("h") is marker


def test_set_user_data_replaces_value() -> None:
    registry = SessionRegistry()
    registry.set_session("h", TMUX, SessionType.TMUX, user_data={"a": 1})

    registry.set_user_data("h", {"b": 2})

    assert registry.get_user_data("h") == {"b": 2}
    assert registry.get_session("h") == _entry("tmux", TMUX, {"b": 2})


def test_user_data_unknown_handle() -> None:
    registry = SessionRegistry()

    with pytest.raises(KeyError):
        registry.get_user_data("missing")
    with pytest.raises(KeyError):
        registry.set_user_data("missing", 1)


def test_update_keeps_user_data() -> None:
    """`set_session` update preserves `user_data` unless given."""
    registry = SessionRegistry()
    registry.set_session("h", TMUX, SessionType.TMUX, user_data={"a": 1})

    registry.set_session("h", {**TMUX, "workspace": "/new"}, SessionType.TMUX)
    assert registry.get_user_data("h") == {"a": 1}

    registry.set_session("h", TMUX, SessionType.TMUX, user_data=None)
    assert registry.get_user_data("h") is None


@pytest.mark.parametrize(
    ("entry", "match"),
    [
        ({**_entry("tmux", TMUX), "schema_version": 2}, "unsupported schema_version"),
        (_entry("tmux", TMUX, state="gone"), "unknown state 'gone'"),
        ({**_entry("tmux", TMUX), "state": ["active"]}, "unknown state"),
        ({**_entry("tmux", TMUX), "state": {}}, "unknown state"),
    ],
)
def test_rejects_bad_lifecycle_fields(entry: Any, match: str) -> None:
    with pytest.raises(RegistryDataError, match=match):
        SessionRegistry({"sessions": {"h": entry}})


def test_list_filters_incomplete() -> None:
    """Default listing exposes only usable active sessions."""
    registry = SessionRegistry()
    for handle_id, state in [
        ("active", SessionRecordState.ACTIVE),
        ("creating", SessionRecordState.CREATING),
        ("pending", SessionRecordState.CLEANUP_PENDING),
    ]:
        registry.set_session(
            handle_id, {**TMUX, "handle_id": handle_id}, SessionType.TMUX, state=state
        )

    assert registry.list_sessions() == ["active"]
    assert registry.list_sessions(include_incomplete=True) == ["active", "creating", "pending"]


@pytest.mark.parametrize(
    ("initial", "target"),
    [
        (SessionRecordState.CREATING, SessionRecordState.ACTIVE),
        (SessionRecordState.CREATING, SessionRecordState.CLEANUP_PENDING),
        (SessionRecordState.ACTIVE, SessionRecordState.CLEANUP_PENDING),
    ],
)
def test_legal_transition(initial: SessionRecordState, target: SessionRecordState) -> None:
    registry = SessionRegistry()
    registry.set_session("h", TMUX, SessionType.TMUX, state=initial)

    registry.transition_state("h", target)

    assert registry.get_session("h")["state"] == target.value


@pytest.mark.parametrize(
    ("initial", "target"),
    [
        (SessionRecordState.ACTIVE, SessionRecordState.CREATING),
        (SessionRecordState.CLEANUP_PENDING, SessionRecordState.CREATING),
        (SessionRecordState.CLEANUP_PENDING, SessionRecordState.ACTIVE),
    ],
)
def test_backward_transition(initial: SessionRecordState, target: SessionRecordState) -> None:
    """Lifecycle transitions cannot resurrect or restart records."""
    registry = SessionRegistry()
    registry.set_session("h", TMUX, SessionType.TMUX, state=initial)

    with pytest.raises(SessionStateError, match="h"):
        registry.transition_state("h", target)

    assert registry.get_session("h")["state"] == initial.value


def test_transition_of_unknown_session() -> None:
    with pytest.raises(SessionStateError, match="missing"):
        SessionRegistry().transition_state("missing", SessionRecordState.ACTIVE)


def test_update_session_data_merges_updates() -> None:
    """Data updates preserve unrelated fields."""
    registry = SessionRegistry()
    registry.set_session("h", TMUX, SessionType.TMUX)

    registry.update_session_data("h", {"host": "new"})

    assert registry.get_session("h")["data"] == {**TMUX, "host": "new"}


def test_update_rejects_bad_schema() -> None:
    """`update_session_data` rejects schema violation without mutating."""
    registry = SessionRegistry()
    registry.set_session("h", TMUX, SessionType.TMUX)

    with pytest.raises(RegistryDataError, match="unknown fields: bogus"):
        registry.update_session_data("h", {"host": "new", "bogus": 1})

    assert registry.get_session("h")["data"] == TMUX


def test_update_of_unknown_session() -> None:
    with pytest.raises(SessionStateError, match="missing"):
        SessionRegistry().update_session_data("missing", {"host": "new"})


def test_pending_is_not_resurrected() -> None:
    """Replacing a record cannot bypass lifecycle rules and resurrect cleanup work."""
    registry = SessionRegistry()
    registry.set_session("h", TMUX, SessionType.TMUX, state=SessionRecordState.CLEANUP_PENDING)

    with pytest.raises(SessionStateError, match="h"):
        registry.set_session("h", {**TMUX, "host": "replacement"}, SessionType.TMUX)

    assert registry.get_session("h") == _entry("tmux", TMUX, state="cleanup_pending")


def test_set_session_legal_update() -> None:
    """Replacing a record supports legal activation and ordinary active updates."""
    registry = SessionRegistry()
    registry.set_session("h", TMUX, SessionType.TMUX, state=SessionRecordState.CREATING)

    registry.set_session("h", {**TMUX, "workspace": "/active"}, SessionType.TMUX)
    registry.set_session("h", {**TMUX, "workspace": "/updated"}, SessionType.TMUX)

    assert registry.get_session("h") == _entry("tmux", {**TMUX, "workspace": "/updated"})


class ChangeRecorder:
    """Captures a JSON snapshot on every registry change, optionally failing."""

    def __init__(self) -> None:
        self.snapshots: list[dict[str, Any]] = []
        self.fail = False

    def __call__(self, data: dict[str, Any]) -> None:
        if self.fail:
            msg = "persist failed"
            raise OSError(msg)
        self.snapshots.append(json.loads(json.dumps(data)))


def _tmux(handle_id: str) -> dict[str, Any]:
    return {**TMUX, "handle_id": handle_id}


def test_on_change_after_each_mutation() -> None:
    recorder = ChangeRecorder()
    registry = SessionRegistry(_registry_data("tmux", TMUX), on_change=recorder)
    assert recorder.snapshots == []

    registry.set_session("h2", _tmux("h2"), SessionType.TMUX, state=SessionRecordState.CREATING)
    registry.update_session_data("h2", {"workspace": "/new"})
    registry.transition_state("h2", SessionRecordState.ACTIVE)
    registry.set_user_data("h2", {"k": 1})
    registry.delete_session("h")
    registry.delete_session("missing")

    assert len(recorder.snapshots) == 5
    assert recorder.snapshots[-1] == registry.data
    assert recorder.snapshots[0]["sessions"]["h2"]["state"] == "creating"
    assert recorder.snapshots[2]["sessions"]["h2"]["data"]["workspace"] == "/new"


def test_on_change_skips_invalid() -> None:
    recorder = ChangeRecorder()
    registry = SessionRegistry(on_change=recorder)

    with pytest.raises(RegistryDataError):
        registry.set_session("h", {"handle_id": "h"}, SessionType.TMUX)

    assert recorder.snapshots == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.set_session("new", _tmux("new"), SessionType.TMUX),
        lambda r: r.set_session("h", {**TMUX, "workspace": "/x"}, SessionType.TMUX),
        lambda r: r.update_session_data("h", {"workspace": "/x"}),
        lambda r: r.transition_state("h", SessionRecordState.CLEANUP_PENDING),
        lambda r: r.set_user_data("h", "changed"),
        lambda r: r.delete_session("h"),
    ],
    ids=["add", "replace", "update", "transition", "user_data", "delete"],
)
def test_on_change_failure_rolls_back(mutate: Any) -> None:
    recorder = ChangeRecorder()
    registry = SessionRegistry(
        {
            "sessions": {
                "first": _entry("tmux", _tmux("first")),
                "h": _entry("tmux", TMUX),
                "last": _entry("tmux", _tmux("last")),
            }
        },
        on_change=recorder,
    )
    before = json.loads(json.dumps(registry.data))
    recorder.fail = True

    with pytest.raises(OSError, match="persist failed"):
        mutate(registry)

    assert registry.data == before
    assert list(registry.data["sessions"]) == ["first", "h", "last"]


def test_on_change_interrupt_rolls_back() -> None:
    """Ctrl-C while the registry is saved must not leave a change that isn't saved."""

    def interrupt(_data: object) -> None:
        raise KeyboardInterrupt

    registry = SessionRegistry({"sessions": {"h": _entry("tmux", TMUX)}}, on_change=interrupt)

    with pytest.raises(KeyboardInterrupt):
        registry.update_session_data("h", {"workspace": "/x"})

    assert registry.get_session("h")["data"] == TMUX


def test_on_change_persists_creating() -> None:
    """A persisted snapshot taken mid-creation rebuilds the incomplete record."""
    recorder = ChangeRecorder()
    registry = SessionRegistry(on_change=recorder)

    registry.set_session("h", TMUX, SessionType.TMUX, state=SessionRecordState.CREATING)
    recovered = SessionRegistry(recorder.snapshots[-1])

    assert recovered.list_sessions() == []
    assert recovered.list_sessions(include_incomplete=True) == ["h"]
    assert recovered.get_session("h")["state"] == "creating"


@pytest.mark.parametrize(
    "handle_id",
    [
        "x/../y",
        "..",
        ".",
        "/abs",
        "",
        "-rf",
        "a" * (MAX_HANDLE_ID_LENGTH + 1),
        "a\0b",
        "a\nb",
        "abc\n",
        "a b",
    ],
)
def test_validate_handle_id_rejects_unsafe(
    handle_id: str,
) -> None:
    """`validate_handle_id` rejects a handle that is not one safe path component."""
    with pytest.raises(RegistryDataError, match="handle"):
        validate_handle_id(handle_id)


def test_unsafe_handle_is_rejected() -> None:
    """Handles name host paths that cleanup removes, so a traversal never gets stored."""
    handle_id = "x/../../../home/u"
    registry = SessionRegistry()

    with pytest.raises(RegistryDataError, match="handle"):
        SessionRegistry({"sessions": {handle_id: _entry("tmux", _tmux(handle_id))}})
    with pytest.raises(RegistryDataError, match="handle"):
        registry.set_session(handle_id, _tmux(handle_id), SessionType.TMUX)
    assert registry.data == {"sessions": {}}


@pytest.mark.parametrize(
    "handle_id", [str(uuid.uuid4()), uuid.uuid4().hex, "a.b_c-1", "a" * MAX_HANDLE_ID_LENGTH]
)
def test_safe_handles_load_and_store(handle_id: str) -> None:
    registry = SessionRegistry()
    registry.set_session(handle_id, _tmux(handle_id), SessionType.TMUX)

    assert SessionRegistry(registry.data).list_sessions() == [handle_id]
