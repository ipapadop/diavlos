# SPDX-License-Identifier: Apache-2.0
import json
import logging
from enum import Enum
from typing import Any, Literal, NotRequired, Optional, TypedDict
from unittest.mock import MagicMock

import pytest

from diavlos import CommandResult, RegistryDataError, Session, SessionType
from diavlos.exceptions import TransportError
from diavlos.registry import SessionRegistry
from diavlos.registry.schema import registered_schemas, stages_mounts
from diavlos.runtime import DockerRuntime, DtachRuntime, TmuxRuntime
from diavlos.session import DockerSessionData, SessionFactory, register_session
from diavlos.session_type import session_type_name
from diavlos.transport import LocalTransport, Transport


@pytest.fixture(autouse=True)
def clean_registry(monkeypatch):
    """Fixture to restore the SessionFactory session classes and schemas after each test."""
    monkeypatch.setattr(SessionFactory, "_session_classes", SessionFactory._session_classes.copy())
    schemas = registered_schemas()
    old_schemas = schemas.copy()
    yield
    schemas.clear()
    schemas.update(old_schemas)


class MockDockerRuntime:
    session_type = SessionType.DOCKER
    stages_mounts = True


class MockDockerSession(Session):
    def runtime_data(self) -> dict:
        return {}

    registry_schema = DockerSessionData
    runtime_class = MockDockerRuntime

    @classmethod
    async def from_registry_data(cls, data, transport, registry):
        return cls(transport, handle_id="handle", host=None, registry=registry)

    @classmethod
    async def create(cls, transport, registry, **kwargs):
        return cls(transport, handle_id="handle", host=None, registry=registry)

    async def run_cmd(self, cmd) -> str:
        return ""

    async def exec_cmd(self, command, *, timeout=None) -> CommandResult:
        return CommandResult(command, 0, "", "")

    async def capture_output(self, *, lines=200) -> str:
        return ""

    async def interactive_shell(self) -> None:
        pass

    async def terminate(self) -> None:
        pass


def test_factory_registration() -> None:
    factory = SessionFactory()
    # Manually register for testing
    SessionFactory.register(SessionType.DOCKER, MockDockerSession)
    assert SessionType.DOCKER in factory._session_classes
    assert factory._session_classes[SessionType.DOCKER] == MockDockerSession


async def test_factory_rebuild() -> None:
    factory = SessionFactory()
    # Manually register for testing
    SessionFactory.register(SessionType.DOCKER, MockDockerSession)
    t = LocalTransport()
    r = SessionRegistry()
    session = await factory.rebuild(SessionType.DOCKER.value, {}, t, r)
    assert isinstance(session, MockDockerSession)


async def test_factory_create_stores_user_data() -> None:
    registry = SessionRegistry()
    transport = MagicMock(spec=Transport)
    transport.run.return_value = "1"

    session = await SessionFactory().create(
        SessionType.TMUX,
        transport,
        registry,
        session_name="s",
        workspace="/w",
        user_data={"owner": "me"},
    )

    assert registry.get_user_data(session.handle_id) == {"owner": "me"}


def test_unsupported_annotations() -> None:
    class BadSchema(TypedDict):
        handle_id: str
        mode: Literal["ro", "rw"]

    class BadSession(MockDockerSession):
        def runtime_data(self) -> dict:
            return {}

        registry_schema = BadSchema

    with pytest.raises(TypeError, match=r"BadSchema\.mode"):
        SessionFactory.register(SessionType.DOCKER, BadSession)


def test_generics_validate_by_origin() -> None:
    """Register validates parameterized generics by origin."""

    class GenericSchema(TypedDict):
        handle_id: str
        host: str | None
        items: list[str]

    class GenericSession(MockDockerSession):
        def runtime_data(self) -> dict:
            return {}

        registry_schema = GenericSchema

    SessionFactory.register(SessionType.DOCKER, GenericSession)
    validate = SessionRegistry.validate_session

    validate("h", SessionType.DOCKER, {"handle_id": "h", "host": None, "items": ["a"]})
    with pytest.raises(RegistryDataError, match="'items' must be list"):
        validate("h", SessionType.DOCKER, {"handle_id": "h", "host": None, "items": "a"})


def test_register_requires_registry_schema() -> None:
    class NoSchemaSession(Session):
        def runtime_data(self) -> dict:
            return {}

    with pytest.raises(TypeError, match="must define registry_schema"):
        SessionFactory.register(SessionType.DOCKER, NoSchemaSession)
    assert SessionFactory._session_classes.get(SessionType.DOCKER) is not NoSchemaSession


def test_register_requires_handle_id_field() -> None:
    class NoHandleSchema(TypedDict):
        host: str | None

    class NoHandleSession(MockDockerSession):
        def runtime_data(self) -> dict:
            return {}

        registry_schema = NoHandleSchema

    with pytest.raises(TypeError, match="must declare a required handle_id: str"):
        SessionFactory.register(SessionType.DOCKER, NoHandleSession)


def test_register_accepts_typing_optional() -> None:
    class OptionalSchema(TypedDict):
        handle_id: str
        host: Optional[str]  # noqa: UP045

    class OptionalSession(MockDockerSession):
        def runtime_data(self) -> dict:
            return {}

        registry_schema = OptionalSchema

    SessionFactory.register(SessionType.DOCKER, OptionalSession)

    SessionRegistry.validate_session("h", SessionType.DOCKER, {"handle_id": "h", "host": None})


async def test_unregistered_create_terminates() -> None:
    """Factory create terminates session that did not register."""
    session = MagicMock(handle_id="unregistered")

    class UnregisteredSession(MockDockerSession):
        def runtime_data(self) -> dict:
            return {}

        @classmethod
        async def create(cls, transport, registry, **kwargs):
            return session

    SessionFactory.register(SessionType.DOCKER, UnregisteredSession)

    with pytest.raises(KeyError):
        await SessionFactory().create(
            SessionType.DOCKER, MagicMock(spec=Transport), SessionRegistry()
        )

    session.terminate.assert_called_once_with()


async def test_failed_termination_log(caplog) -> None:
    """The caller sees why creation failed; only the log says that the session is left."""
    session = MagicMock(handle_id="unregistered")
    session.terminate.side_effect = TransportError("ssh hunter2")

    class UnregisteredSession(MockDockerSession):
        @classmethod
        async def create(cls, transport, registry, **kwargs):
            return session

    SessionFactory.register(SessionType.DOCKER, UnregisteredSession)

    with pytest.raises(KeyError):
        await SessionFactory().create(
            SessionType.DOCKER, MagicMock(spec=Transport), SessionRegistry()
        )

    assert caplog.record_tuples == [
        (
            "diavlos.session.session_factory",
            logging.WARNING,
            (
                "Could not terminate session 'unregistered' after its user data was refused: "
                "TransportError"
            ),
        )
    ]
    assert "hunter2" not in caplog.text


def test_register_rejects_any_annotation() -> None:
    class AnySchema(TypedDict):
        handle_id: str
        extra: Any

    class AnySession(MockDockerSession):
        def runtime_data(self) -> dict:
            return {}

        registry_schema = AnySchema

    with pytest.raises(TypeError, match=r"AnySchema\.extra"):
        SessionFactory.register(SessionType.DOCKER, AnySession)


def test_register_rejects_optional_handle_id() -> None:
    class OptionalHandleSchema(TypedDict, total=False):
        handle_id: str

    class OptionalHandleSession(MockDockerSession):
        def runtime_data(self) -> dict:
            return {}

        registry_schema = OptionalHandleSchema

    with pytest.raises(TypeError, match="required handle_id"):
        SessionFactory.register(SessionType.DOCKER, OptionalHandleSession)


def test_optional_schema_fields() -> None:
    class PartialSchema(TypedDict):
        handle_id: str
        host: str | None
        label: NotRequired[str]

    class TotalFalseSchema(TypedDict, total=False):
        note: str

    class MixedSchema(PartialSchema, TotalFalseSchema):
        pass

    class MixedSession(MockDockerSession):
        def runtime_data(self) -> dict:
            return {}

        registry_schema = MixedSchema

    SessionFactory.register(SessionType.DOCKER, MixedSession)
    validate = SessionRegistry.validate_session

    validate("h", SessionType.DOCKER, {"handle_id": "h", "host": None})
    validate("h", SessionType.DOCKER, {"handle_id": "h", "host": None, "label": "x", "note": "y"})
    with pytest.raises(RegistryDataError, match="'label' must be str"):
        validate("h", SessionType.DOCKER, {"handle_id": "h", "host": None, "label": 1})
    with pytest.raises(RegistryDataError, match="missing fields: handle_id"):
        validate("h", SessionType.DOCKER, {"host": None, "label": "x"})


class CustomData(TypedDict):
    handle_id: str
    host: str | None


class CustomRuntime:
    session_type = "custom"
    stages_mounts = False


class CustomSession(MockDockerSession):
    registry_schema = CustomData
    runtime_class = CustomRuntime


async def test_register_session() -> None:
    assert register_session("custom")(CustomSession) is CustomSession

    registry = SessionRegistry()
    registry.set_session("h", {"handle_id": "h", "host": None}, "custom")
    assert registry.get_session("h")["type"] == "custom"
    session = await SessionFactory().rebuild("custom", {}, LocalTransport(), registry)
    assert isinstance(session, CustomSession)
    assert not stages_mounts("custom")


@pytest.mark.parametrize("name", ["", "Custom", "my backend", "-x", "x" * 33, "a/b", 3])
def test_register_rejects_bad_name(name: object) -> None:
    with pytest.raises(ValueError, match="session type"):
        register_session(name)(CustomSession)


def test_register_requires_a_runtime_class() -> None:
    class NoRuntimeSession(MockDockerSession):
        registry_schema = CustomData
        runtime_class = None

    with pytest.raises(TypeError, match="runtime_class"):
        SessionFactory.register("custom", NoRuntimeSession)
    assert "custom" not in registered_schemas()


def test_register_rejects_other_runtime() -> None:
    with pytest.raises(TypeError, match=r"as 'other'.*of type 'custom'"):
        SessionFactory.register("other", CustomSession)
    assert "other" not in registered_schemas()


async def test_unregistered_type_is_refused() -> None:
    with pytest.raises(ValueError, match="No session class registered for type: custom"):
        await SessionFactory().rebuild("custom", {}, LocalTransport(), SessionRegistry())
    with pytest.raises(RegistryDataError, match="unknown type 'custom'"):
        SessionRegistry().set_session("h", {"handle_id": "h", "host": None}, "custom")


def test_runtime_capabilities() -> None:
    """The runtime says how a backend takes mounts and ports."""
    assert (DockerRuntime.stages_mounts, DockerRuntime.publishes_ports) == (True, True)
    assert (TmuxRuntime.stages_mounts, TmuxRuntime.publishes_ports) == (False, False)
    assert (DtachRuntime.stages_mounts, DtachRuntime.publishes_ports) == (False, False)
    # The Docker schema is registered before the Docker runtime is imported.
    assert stages_mounts("docker") is DockerRuntime.stages_mounts
    assert not stages_mounts("tmux")


def test_enum_type_is_stored_by_value() -> None:
    """A session type given as an enum member is stored by its value."""

    class Backend(str, Enum):  # noqa: UP042
        CUSTOM = "custom"

    assert session_type_name(Backend.CUSTOM) == "custom"
    assert type(session_type_name(Backend.CUSTOM)) is str
    register_session(Backend.CUSTOM)(CustomSession)
    registry = SessionRegistry()

    registry.set_session("h", {"handle_id": "h", "host": None}, Backend.CUSTOM)

    assert type(registry.get_session("h")["type"]) is str
    assert json.loads(json.dumps(registry.data))["sessions"]["h"]["type"] == "custom"


@pytest.mark.parametrize("host_type", [None, str, int | None])
def test_register_requires_a_host_field(host_type: object) -> None:
    fields: dict[str, object] = {"handle_id": str}
    if host_type is not None:
        fields["host"] = host_type
    schema = TypedDict("schema", fields)

    with pytest.raises(TypeError, match=r"host: str \| None"):
        SessionRegistry.register_schema("custom", schema, stages_mounts=False)
    assert "custom" not in registered_schemas()
