# SPDX-License-Identifier: MIT
from typing import Any
from unittest.mock import MagicMock

import docker
import pytest

from diavlos import (
    ContainerConfigurationError,
    ContainerOptions,
    ForwardConfigurationError,
    ForwardSpec,
    SessionRegistry,
)
from diavlos.session.docker_session import DockerSession
from diavlos.transport import Transport


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    client.containers.run.return_value = MagicMock(id="container-id")
    monkeypatch.setattr("diavlos.runtime.docker.docker.from_env", lambda: client)
    return client


async def _run_arguments(
    client: MagicMock, options: ContainerOptions | None, **kwargs: Any
) -> dict[str, Any]:
    """Create a session, and return the arguments that configure its container."""
    await DockerSession.create(
        MagicMock(spec=Transport), SessionRegistry(), image="alpine", options=options, **kwargs
    )
    arguments = dict(client.containers.run.call_args.kwargs)
    for owned in ("detach", "name", "labels", "volumes", "ports"):
        del arguments[owned]
    return arguments


@pytest.mark.parametrize("options", [None, ContainerOptions()])
async def test_without_options_the_image_decides(
    client: MagicMock, options: ContainerOptions | None
) -> None:
    assert await _run_arguments(client, options) == {"tty": True}


async def test_each_field_reaches_docker(client: MagicMock) -> None:
    options = ContainerOptions(
        environment={"A": "1"},
        working_dir="/work",
        user="1000:1000",
        command=("sleep", "infinity"),
        entrypoint="/init",
        mem_limit="8g",
        cpus=1.5,
        gpus=2,
        devices=("/dev/fuse:/dev/fuse:rwm",),
        network="build",
    )

    assert await _run_arguments(client, options) == {
        "tty": True,
        "environment": {"A": "1"},
        "working_dir": "/work",
        "user": "1000:1000",
        "command": ["sleep", "infinity"],
        "entrypoint": "/init",
        "mem_limit": "8g",
        "nano_cpus": 1_500_000_000,
        "device_requests": [docker.types.DeviceRequest(count=2, capabilities=[["gpu"]])],
        "devices": ["/dev/fuse:/dev/fuse:rwm"],
        "network": "build",
    }


async def test_all_gpus_is_a_count_of_minus_one(client: MagicMock) -> None:
    [request] = (await _run_arguments(client, ContainerOptions(gpus="all")))["device_requests"]
    assert request["Count"] == -1


@pytest.mark.parametrize(
    ("options", "arguments"),
    [
        (ContainerOptions(extra={"shm_size": "1g"}), {"tty": True, "shm_size": "1g"}),
        (
            ContainerOptions(mem_limit="8g", extra={"mem_limit": "4g"}),
            {"tty": True, "mem_limit": "4g"},
        ),
        (ContainerOptions(extra={"tty": False}), {"tty": False}),
        (
            ContainerOptions(network="build", extra={"network_mode": "host"}),
            {"tty": True, "network_mode": "host"},
        ),
        (
            ContainerOptions(network="build", extra={"network_mode": None}),
            {"tty": True, "network": "build", "network_mode": None},
        ),
        (ContainerOptions(cpus=2, extra={"cpu_quota": 5}), {"tty": True, "cpu_quota": 5}),
        (ContainerOptions(cpus=2, extra={"cpu_period": 5}), {"tty": True, "cpu_period": 5}),
    ],
    ids=["unknown", "same-argument", "default", "network-mode", "unset", "cpu-quota", "cpu-period"],
)
async def test_extra_overrides_the_typed_fields(
    client: MagicMock, options: ContainerOptions, arguments: dict[str, Any]
) -> None:
    """Docker refuses some arguments together, so overriding one must also drop the other."""
    assert await _run_arguments(client, options) == arguments


@pytest.mark.parametrize("name", sorted(ContainerOptions.RESERVED))
def test_extra_cannot_set_what_diavlos_owns(name: str) -> None:
    with pytest.raises(ContainerConfigurationError, match=f"extra cannot set {name}"):
        ContainerOptions(extra={name: "x"})


@pytest.mark.parametrize(("name", "argument"), [("cpus", "nano_cpus"), ("gpus", "device_requests")])
def test_extra_names_the_docker_argument_of_a_field(name: str, argument: str) -> None:
    with pytest.raises(ContainerConfigurationError, match=f"{name}: .* calls it {argument}"):
        ContainerOptions(extra={name: 1})


@pytest.mark.parametrize(
    "fields",
    [
        {"cpus": 0},
        {"cpus": float("nan")},
        {"gpus": 0},
        {"gpus": -1},
        {"gpus": True},
        {"gpus": "2"},
        {"devices": "/dev/fuse"},
    ],
    ids=str,
)
def test_an_invalid_field_is_refused(fields: dict[str, Any]) -> None:
    with pytest.raises(ContainerConfigurationError, match=next(iter(fields))):
        ContainerOptions(**fields)


def test_the_repr_leaves_out_what_can_be_secret() -> None:
    options = ContainerOptions(environment={"TOKEN": "s3cret"}, extra={"x": "s3cret"}, user="me")
    assert "s3cret" not in repr(options)
    assert "me" in repr(options)


@pytest.mark.parametrize("network", ["host", "none", "container:other"])
@pytest.mark.parametrize("extra", [False, True], ids=["field", "extra"])
async def test_forwards_need_a_network_with_an_address(
    client: MagicMock, network: str, *, extra: bool
) -> None:
    options = (
        ContainerOptions(extra={"network_mode": network})
        if extra
        else ContainerOptions(network=network)
    )
    registry = SessionRegistry()

    with pytest.raises(ForwardConfigurationError, match=network):
        await DockerSession.create(
            MagicMock(spec=Transport),
            registry,
            image="alpine",
            options=options,
            forwards=[ForwardSpec(80)],
        )

    client.containers.run.assert_not_called()
    assert registry.list_sessions(include_incomplete=True) == []


async def test_forwards_need_a_network_that_is_not_disabled(client: MagicMock) -> None:
    options = ContainerOptions(network="build", extra={"network_disabled": True})

    with pytest.raises(ForwardConfigurationError, match="none"):
        await DockerSession.create(
            MagicMock(spec=Transport),
            SessionRegistry(),
            image="alpine",
            options=options,
            forwards=[ForwardSpec(80)],
        )

    client.containers.run.assert_not_called()


async def test_options_are_not_recorded(client: MagicMock) -> None:
    registry = SessionRegistry()
    options = ContainerOptions(environment={"TOKEN": "s3cret"}, extra={"hostname": "s3cret"})

    await DockerSession.create(MagicMock(spec=Transport), registry, image="alpine", options=options)

    assert "s3cret" not in str(registry.data)
