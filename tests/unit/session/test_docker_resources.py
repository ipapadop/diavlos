# SPDX-License-Identifier: Apache-2.0
"""Tests for the network and late-mount rules a Docker runtime and session share."""

import contextlib
from typing import Any
from unittest.mock import MagicMock

import pytest

from diavlos import ForwardSpec, MountSpec
from diavlos.exceptions import (
    ForwardConfigurationError,
    ForwardSetupError,
    MountConfigurationError,
    MountSetupError,
    TransportError,
)
from diavlos.forward import ResolvedForward, ResolvedReverseForward, ReverseForwardSpec
from diavlos.runtime.docker import DockerRuntime
from diavlos.runtime.docker_late_mounts import LateMountRoot
from diavlos.runtime.docker_network import (
    ContainerNetwork,
    bind_declared,
    current_target,
    require_removable_forward,
    require_reverse_forward_host,
)
from diavlos.transport import Transport

NETSTAT = """\
Active Internet connections (including servers)
Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)
tcp4       0      0  {address}.40621        *.*                    LISTEN
tcp4       0      0  *.22                   *.*                    LISTEN
tcp4       0      0  10.0.0.1.40621         10.0.0.2.80            ESTABLISHED
"""

ATTRS: dict[str, Any] = {
    "NetworkSettings": {
        "Networks": {"default": {"IPAddress": "172.17.0.2", "Gateway": "172.17.0.1"}},
        "Ports": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49153"}]},
    }
}


KERNEL = "6.8.0-45-generic"


def _client(kernel: str = KERNEL) -> MagicMock:
    client = MagicMock()
    client.version.return_value = {"KernelVersion": kernel}
    return client


def _network(host: str | None = "user@host", kernel: str = f"{KERNEL}\n") -> ContainerNetwork:
    client = _client()
    client.containers.get.return_value = MagicMock(attrs=ATTRS)
    transport = MagicMock(spec=Transport)
    transport.run.return_value = kernel
    return ContainerNetwork(client, "c", host, transport)


def _forward(connect_host: str | None = None, *, tunnelled: bool = True) -> ResolvedForward:
    return ResolvedForward(
        ForwardSpec(remote_port=80),
        9001,
        "/run/c" if tunnelled else None,
        connect_host=connect_host,
        connect_port=None if connect_host is None else 1,
    )


async def test_declared_forward() -> None:
    assert (await _network().connect_declared([_forward()]))[0].target == ("127.0.0.1", 49153)


async def test_late_forward() -> None:
    assert (await _network().connect_late([_forward()]))[0].target == ("172.17.0.2", 80)


async def test_late_forward_in_virtual_machine() -> None:
    """The address of the container isn't on the Docker host, so the tunnel would get no answer."""
    with pytest.raises(ForwardSetupError, match="virtual machine"):
        await _network(kernel="25.0.0\n").connect_late([_forward()])


async def test_shell_banner_is_no_kernel() -> None:
    """The startup files of a remote shell can print text of their own."""
    network = _network(kernel=f"Welcome\n{KERNEL}\n")

    assert (await network.connect_late([_forward()]))[0].target == ("172.17.0.2", 80)


async def test_reverse_forward() -> None:
    forward = ResolvedReverseForward(ReverseForwardSpec(local_port=1883), 40621, "/run/c")

    (connected,) = await _network().connect_reverse([forward])

    assert (connected.remote_host, connected.listen_host) == ("172.17.0.1", "172.17.0.1")


async def test_reverse_forward_in_virtual_machine() -> None:
    """The gateway is in the virtual machine, where sshd can't listen."""
    forward = ResolvedReverseForward(ReverseForwardSpec(local_port=1883), 40621, "/run/c")

    (connected,) = await _network(kernel="25.0.0\n").connect_reverse([forward])

    assert (connected.remote_host, connected.listen_host) == ("host.docker.internal", "127.0.0.1")
    assert ResolvedReverseForward.from_dict(connected.to_dict()) == connected


@pytest.mark.parametrize(
    ("address", "expectation"),
    [
        ("127.0.0.1", contextlib.nullcontext()),
        ("*", pytest.raises(ForwardSetupError, match=r"listens on \*, not only on 127\.0\.0\.1")),
    ],
)
async def test_listener_without_ss_on_macos(
    address: str, expectation: contextlib.AbstractContextManager[object]
) -> None:
    forward = ResolvedReverseForward(
        ReverseForwardSpec(local_port=1883), 40621, "/run/c", remote_host="host.docker.internal"
    )
    transport = MagicMock(spec=Transport)
    transport.run.return_value = NETSTAT.format(address=address)

    with expectation:
        await DockerRuntime.check_reverse_forward(transport, forward)


@pytest.mark.parametrize("local", ["172.17.0.1:40621", "fd00::1:40621"])
async def test_listener_without_ss_on_linux(local: str) -> None:
    host = local.removesuffix(":40621")
    forward = ResolvedReverseForward(
        ReverseForwardSpec(local_port=1883), 40621, "/run/c", remote_host=host
    )
    transport = MagicMock(spec=Transport)
    transport.run.return_value = (
        "Active Internet connections (servers and established)\n"
        "Proto Recv-Q Send-Q Local Address           Foreign Address         State\n"
        f"tcp        0      0 {local}        0.0.0.0:*               LISTEN\n"
        "tcp        0      0 0.0.0.0:22              0.0.0.0:*               LISTEN\n"
        "unix  2      [ ACC ]     STREAM     LISTENING     12345    /run/x.40621\n"
    )

    await DockerRuntime.check_reverse_forward(transport, forward)


@pytest.mark.parametrize(
    ("kernel", "expectation"),
    [
        (KERNEL, contextlib.nullcontext()),
        ("25.0.0", pytest.raises(MountSetupError, match="virtual machine")),
        (TransportError("lost"), pytest.raises(MountSetupError, match="Docker host")),
    ],
)
async def test_mounts_need_the_kernel_of_the_host(
    kernel: str | Exception, expectation: contextlib.AbstractContextManager[object]
) -> None:
    """A container in a virtual machine would find an empty directory."""
    transport = MagicMock(spec=Transport)
    transport.run.side_effect = [kernel]
    runtime = DockerRuntime(transport, MagicMock(), image="alpine", client=_client())

    with expectation:
        await runtime.check_staged_mounts()


async def test_retarget_inspects_once() -> None:
    """Retargeting many forwards inspects the container once."""
    network = _network()

    retarget = await network.retarget()

    targets = [retarget(forward).target for forward in (_forward(), _forward("172.17.0.9"))]
    assert targets == [("127.0.0.1", 49153), ("172.17.0.2", 80)]
    network.client.containers.get.assert_called_once_with("c")


async def test_no_needless_inspection() -> None:
    """Nothing is inspected without a forward that needs it."""
    remote, local = _network(), _network(None)

    assert await remote.connect_declared([]) == []
    assert await remote.connect_reverse([]) == []
    assert await local.connect_declared([_forward(tunnelled=False)]) == [_forward(tunnelled=False)]

    remote.client.containers.get.assert_not_called()
    local.client.containers.get.assert_not_called()


async def test_local_container_limits() -> None:
    with pytest.raises(ForwardSetupError, match="declared when it is created"):
        await _network(None).connect_late([_forward()])
    with pytest.raises(ForwardConfigurationError, match="no SSH connection"):
        require_reverse_forward_host(None)


def test_local_port_binding() -> None:
    """Only a local container binds its local port at creation."""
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
def test_current_target(recorded: str | None, target: tuple[str, int]) -> None:
    assert current_target(_forward(recorded), ATTRS).target == target


def test_current_target_when_stopped() -> None:
    """Current target leaves a published forward and reports a stopped container."""
    published = _forward(tunnelled=False)

    assert current_target(published, {}) is published
    with pytest.raises(ForwardSetupError, match="publishes no host port"):
        current_target(_forward(), {})


def test_removable_forwards() -> None:
    require_removable_forward(_forward())

    with pytest.raises(ForwardConfigurationError, match="released only with the session"):
        require_removable_forward(_forward(tunnelled=False))


def _mount(target: str) -> MountSpec:
    return MountSpec("/data", target)


@pytest.mark.parametrize("root", ["/", "late", "/late/", "/a/../late"])
def test_late_root_must_be_absolute(root: str) -> None:
    """A late mount root must be a normalized absolute path."""
    with pytest.raises(MountConfigurationError, match="normalized absolute path"):
        LateMountRoot(root).validate([])


@pytest.mark.parametrize("target", ["/late", "/late/a", "/"])
def test_late_root_overlap(target: str) -> None:
    """A late mount root must not overlap a declared mount."""
    with pytest.raises(MountConfigurationError, match="overlaps"):
        LateMountRoot("/late").validate([_mount(target)])


def test_late_mount_must_be_direct_child() -> None:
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


def test_late_root_binding() -> None:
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


def test_no_late_root() -> None:
    root = LateMountRoot(None)

    root.validate([_mount("/late")])
    assert root.binds("/host") == []
    assert not root.contains("/late/a")
    with pytest.raises(MountConfigurationError, match="only if created with late_mount_root"):
        root.resolve([_mount("/late/a")], lambda _spec: "/host/a")
