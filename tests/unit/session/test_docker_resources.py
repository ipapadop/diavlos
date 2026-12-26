# SPDX-License-Identifier: MIT
"""Tests for the network and late-mount rules a Docker runtime and session share."""

from typing import Any
from unittest.mock import MagicMock

import pytest

from diavlos import ForwardSpec, MountSpec
from diavlos.exceptions import (
    ForwardConfigurationError,
    ForwardSetupError,
    MountConfigurationError,
)
from diavlos.forward import ResolvedForward, ResolvedReverseForward, ReverseForwardSpec
from diavlos.runtime.docker_late_mounts import LateMountRoot
from diavlos.runtime.docker_network import (
    ContainerNetwork,
    bind_declared,
    current_target,
    require_removable_forward,
    require_reverse_forward_host,
)

ATTRS: dict[str, Any] = {
    "NetworkSettings": {
        "Networks": {"default": {"IPAddress": "172.17.0.2", "Gateway": "172.17.0.1"}},
        "Ports": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49153"}]},
    }
}


def _network(host: str | None = "user@host") -> ContainerNetwork:
    client = MagicMock()
    client.containers.get.return_value = MagicMock(attrs=ATTRS)
    return ContainerNetwork(client, "c", host)


def _forward(connect_host: str | None = None, *, tunnelled: bool = True) -> ResolvedForward:
    return ResolvedForward(
        ForwardSpec(80),
        9001,
        "/run/c" if tunnelled else None,
        connect_host=connect_host,
        connect_port=None if connect_host is None else 1,
    )


async def test_a_declared_forward_reaches_the_published_port() -> None:
    assert (await _network().connect_declared([_forward()]))[0].target == ("127.0.0.1", 49153)


async def test_a_late_forward_reaches_the_container_address() -> None:
    assert (await _network().connect_late([_forward()]))[0].target == ("172.17.0.2", 80)


async def test_a_reverse_forward_listens_on_the_gateway() -> None:
    forward = ResolvedReverseForward(ReverseForwardSpec(1883), 40621, "/run/c")

    assert (await _network().connect_reverse([forward]))[0].remote_host == "172.17.0.1"


async def test_retargeting_many_forwards_inspects_the_container_once() -> None:
    network = _network()

    retarget = await network.retarget()

    targets = [retarget(forward).target for forward in (_forward(), _forward("172.17.0.9"))]
    assert targets == [("127.0.0.1", 49153), ("172.17.0.2", 80)]
    network.client.containers.get.assert_called_once_with("c")


async def test_nothing_is_inspected_without_a_forward_that_needs_it() -> None:
    remote, local = _network(), _network(None)

    assert await remote.connect_declared([]) == []
    assert await remote.connect_reverse([]) == []
    assert await local.connect_declared([_forward(tunnelled=False)]) == [_forward(tunnelled=False)]

    remote.client.containers.get.assert_not_called()
    local.client.containers.get.assert_not_called()


async def test_a_local_container_takes_no_late_or_reverse_forward() -> None:
    with pytest.raises(ForwardSetupError, match="declared when it is created"):
        await _network(None).connect_late([_forward()])
    with pytest.raises(ForwardConfigurationError, match="no SSH connection"):
        require_reverse_forward_host(None)


def test_only_a_local_container_binds_its_local_port_at_creation() -> None:
    forward = _forward(tunnelled=False)

    assert bind_declared([forward], local=True)[0].target == ("127.0.0.1", 9001)
    assert bind_declared([forward], local=False) == [forward]


@pytest.mark.parametrize(
    ("recorded", "target"),
    [
        (None, ("127.0.0.1", 49153)),
        ("127.0.0.1", ("127.0.0.1", 49153)),
        ("172.17.0.9", ("172.17.0.2", 80)),
    ],
)
def test_current_target_follows_the_way_a_tunnel_was_made(
    recorded: str | None, target: tuple[str, int]
) -> None:
    assert current_target(_forward(recorded), ATTRS).target == target


def test_current_target_leaves_a_published_forward_and_reports_a_stopped_container() -> None:
    published = _forward(tunnelled=False)

    assert current_target(published, {}) is published
    with pytest.raises(ForwardSetupError, match="publishes no host port"):
        current_target(_forward(), {})


def test_only_a_tunnelled_forward_is_removable() -> None:
    require_removable_forward(_forward())

    with pytest.raises(ForwardConfigurationError, match="released only with the session"):
        require_removable_forward(_forward(tunnelled=False))


def _mount(target: str) -> MountSpec:
    return MountSpec("/data", target)


@pytest.mark.parametrize("root", ["/", "late", "/late/", "/a/../late"])
def test_a_late_mount_root_must_be_a_normalized_absolute_path(root: str) -> None:
    with pytest.raises(MountConfigurationError, match="normalized absolute path"):
        LateMountRoot(root).validate([])


@pytest.mark.parametrize("target", ["/late", "/late/a", "/"])
def test_a_late_mount_root_must_not_overlap_a_declared_mount(target: str) -> None:
    with pytest.raises(MountConfigurationError, match="overlaps"):
        LateMountRoot("/late").validate([_mount(target)])


def test_a_late_mount_must_be_a_direct_child_of_the_root() -> None:
    root = LateMountRoot("/late")

    assert root.contains("/late/a")
    assert not root.contains("/late/a/b")
    assert not root.contains("/late")
    resolved = root.resolve([_mount("/late/a")], lambda _spec: "/host/a")
    assert [mount.host_path for mount in resolved] == ["/host/a"]
    with pytest.raises(MountConfigurationError, match="directly under"):
        root.resolve([_mount("/other/a")], lambda _spec: "/host/a")
    with pytest.raises(MountConfigurationError, match="released only with the session"):
        root.require_removable("/other/a")


def test_a_late_mount_root_is_bound_read_only_with_slave_propagation() -> None:
    """The mounts below the root must keep their own access mode when the container restarts."""
    assert LateMountRoot("/late").binds("/host") == [
        {
            "Type": "bind",
            "Source": "/host",
            "Target": "/late",
            "ReadOnly": True,
            "BindOptions": {"Propagation": "rslave", "ReadOnlyNonRecursive": True},
        }
    ]


def test_a_session_without_a_late_mount_root_takes_none() -> None:
    root = LateMountRoot(None)

    root.validate([_mount("/late")])
    assert root.binds("/host") == []
    assert not root.contains("/late/a")
    with pytest.raises(MountConfigurationError, match="only if created with late_mount_root"):
        root.resolve([_mount("/late/a")], lambda _spec: "/host/a")
