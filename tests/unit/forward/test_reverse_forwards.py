# SPDX-License-Identifier: Apache-2.0
"""Tests for session-owned reverse port forwards."""

import asyncio
import os
from dataclasses import replace
from typing import Any

import pytest

from diavlos.exceptions import (
    ForwardCleanupError,
    ForwardConfigurationError,
    ForwardSetupError,
    RegistryDataError,
    TransportError,
)
from diavlos.forward import ResolvedReverseForward, ReverseForwardManager, ReverseForwardSpec
from diavlos.forward.records import parse_reverse_forwards
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.transport import LocalTransport
from tests.unit.forward.fakes import tmux_registry

CONTROL = f"/run/diavlos-ssh-{os.getuid()}/rfwd-h-1883"
"""The control socket a reverse forward of local port 1883 must be recorded at."""


class FakeRunner(LocalTransport):
    """Local transport that answers SSH commands the way a master would."""

    def __init__(self, *, allocated: str = "40621\n") -> None:
        self.commands: list[str] = []
        self.allocated = allocated
        self.alive: set[str] = set()
        self.forward_error: Exception | None = None

    async def run(self, command: Any) -> str:
        rendered = str(command)
        self.commands.append(rendered)
        control = rendered.split(" -S ", 1)[1].split(" ", 1)[0] if " -S " in rendered else ""
        if " -M " in rendered:
            self.alive.add(control)
            return ""
        if "-O check" in rendered:
            if control not in self.alive:
                msg = "no master"
                raise TransportError(msg)
            return ""
        if "-O exit" in rendered:
            self.alive.discard(control)
            return ""
        if "-O forward" in rendered:
            if self.forward_error is not None:
                raise self.forward_error
            return self.allocated if " -R 127.0.0.1:0:" in rendered else ""
        return ""

    def matching(self, fragment: str) -> list[str]:
        return [command for command in self.commands if fragment in command]


def _manager(
    host: str | None = "user@host",
    registry: SessionRegistry | None = None,
    runner: FakeRunner | None = None,
    **kwargs: Any,
) -> ReverseForwardManager:
    return ReverseForwardManager(
        host, registry or tmux_registry(), "h", runner or FakeRunner(), **kwargs
    )


def _recorded(registry: SessionRegistry) -> list[dict[str, Any]]:
    return registry.get_session("h")["data"]["reverse_forwards"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"local_port": 0},
        {"local_port": 1883, "remote_port": 70000},
        {"local_port": 1883, "local_host": "-oProxy"},
    ],
)
def test_spec_rejects_bad_values(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ForwardConfigurationError):
        ReverseForwardSpec(**kwargs)


def test_resolved_round_trip() -> None:
    """Resolved reverse forward round trips through its record."""
    forward = ResolvedReverseForward(
        ReverseForwardSpec(1883, remote_port=2883),
        2883,
        "/run/rfwd",
        ResourceState.OWNED,
        remote_host="172.17.0.1",
    )

    assert parse_reverse_forwards([forward.to_dict()]) == [forward]


@pytest.mark.parametrize("raw", [{}, "x", [None], [{}], [{"spec": {}}]])
def test_parse_rejects_malformed(raw: object) -> None:
    """`parse_reverse_forwards` rejects malformed collections."""
    with pytest.raises(ForwardConfigurationError):
        parse_reverse_forwards(raw)


@pytest.mark.parametrize(
    ("specs", "match"),
    [
        ([ReverseForwardSpec(1883), ReverseForwardSpec(1883)], "same local port"),
        (
            [
                ReverseForwardSpec(1883, remote_port=9000),
                ReverseForwardSpec(1884, remote_port=9000),
            ],
            "same remote port",
        ),
    ],
)
def test_validate_specs_rejects_collisions(specs: list[ReverseForwardSpec], match: str) -> None:
    with pytest.raises(ForwardConfigurationError, match=match):
        ReverseForwardManager.validate_specs(specs)


def test_resolve_dynamic_port() -> None:
    """Resolve names a control socket and leaves a dynamic port unresolved."""
    resolved = _manager().resolve([ReverseForwardSpec(1883)])

    assert resolved[0].remote_port is None
    assert resolved[0].state is ResourceState.PLANNED
    assert "rfwd-h-1883" in resolved[0].control_path


def test_resolve_local_keeps_port() -> None:
    """Resolve for a local session reaches the port as it is."""
    resolved = _manager(host=None).resolve([ReverseForwardSpec(1883, local_host="127.0.0.2")])

    assert resolved[0].tunnelled is False
    assert (resolved[0].remote_host, resolved[0].remote_port) == ("127.0.0.2", 1883)


def test_resolve_local_rejects_other_port() -> None:
    """Resolve for a local session rejects another remote port."""
    with pytest.raises(ForwardConfigurationError, match="cannot be offered on another"):
        _manager(host=None).resolve([ReverseForwardSpec(1883, remote_port=2883)])


async def test_start_records_chosen_port() -> None:
    """Start opens a master then records the port the host chose."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = _manager(registry=registry, runner=runner)

    owned = await manager.start(manager.resolve([ReverseForwardSpec(1883)]))

    assert owned[0].remote_port == 40621
    assert owned[0].state is ResourceState.OWNED
    master, forward = runner.commands
    assert master.startswith("ssh -M -S ")
    assert master.endswith(
        " -f -N -o BatchMode=yes -o ControlPersist=yes "
        "-o ClearAllForwardings=yes "
        "-o ForwardAgent=no -o ForwardX11=no -o PermitLocalCommand=no -- user@host"
    )
    assert forward.startswith("ssh -F /dev/null -S ")
    assert forward.endswith(" -O forward -R 127.0.0.1:0:127.0.0.1:1883 -- user@host")
    assert _recorded(registry)[0]["remote_port"] == 40621
    assert _recorded(registry)[0]["state"] == "owned"


async def test_start_requests_port() -> None:
    runner = FakeRunner()
    manager = _manager(runner=runner)

    owned = await manager.start(manager.resolve([ReverseForwardSpec(1883, remote_port=2883)]))

    assert owned[0].remote_port == 2883
    assert runner.matching("-R 127.0.0.1:2883:127.0.0.1:1883")


async def test_start_local_runs_nothing() -> None:
    runner = FakeRunner()
    manager = _manager(host=None, runner=runner)

    owned = await manager.start(manager.resolve([ReverseForwardSpec(1883)]))

    assert owned[0].state is ResourceState.OWNED
    assert runner.commands == []


@pytest.mark.parametrize(
    ("error", "raised", "message"),
    [
        (
            TransportError("remote port forwarding failed"),
            ForwardSetupError,
            r"Could not forward local port 127\.0\.0\.1:1883",
        ),
        (asyncio.CancelledError(), asyncio.CancelledError, None),
    ],
    ids=["failed", "cancelled"],
)
async def test_start_failure_closes_master(
    error: BaseException, raised: type[BaseException], message: str | None
) -> None:
    """Start closes the master when the port cannot be opened."""
    runner = FakeRunner()
    runner.forward_error = error
    registry = tmux_registry()
    manager = _manager(registry=registry, runner=runner)

    with pytest.raises(raised, match=message):
        await manager.start(manager.resolve([ReverseForwardSpec(1883)]))

    assert runner.matching("-O exit")
    assert runner.alive == set()
    assert _recorded(registry) == []


async def test_start_waits_then_closes_master() -> None:
    """Stopped sooner, `ssh -f` could still leave a master, after a release looked for it."""
    runner = FakeRunner()
    run = runner.run
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_master(command: str, *args: object, **kwargs: object) -> object:
        if command.startswith("ssh -M "):
            started.set()
            await release.wait()
        return await run(command, *args, **kwargs)

    runner.run = slow_master
    registry = tmux_registry()
    manager = _manager(registry=registry, runner=runner)
    starting = asyncio.create_task(manager.start(manager.resolve([ReverseForwardSpec(1883)])))
    await started.wait()

    starting.cancel()
    await asyncio.sleep(0.01)
    assert not starting.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await starting
    assert runner.matching("-O exit")
    assert runner.alive == set()
    assert _recorded(registry) == []


async def test_start_rejects_unreadable_port() -> None:
    runner = FakeRunner(allocated="Allocated port soon\n")
    manager = _manager(runner=runner)

    with pytest.raises(ForwardSetupError) as excinfo:
        await manager.start(manager.resolve([ReverseForwardSpec(1883)]))

    assert "unreadable port" in str(excinfo.value.__cause__)
    assert runner.alive == set()


async def test_failed_check_releases() -> None:
    runner = FakeRunner()
    checked: list[ResolvedReverseForward] = []

    def check(forward: ResolvedReverseForward) -> None:
        checked.append(forward)
        msg = "not reachable"
        raise ForwardSetupError(msg)

    registry = tmux_registry()
    manager = _manager(registry=registry, runner=runner, check=check)

    with pytest.raises(ForwardSetupError):
        await manager.start(manager.resolve([ReverseForwardSpec(1883)]))

    assert [forward.remote_port for forward in checked] == [40621]
    assert runner.alive == set()
    assert _recorded(registry) == []


async def test_reconcile_requests_recorded_port() -> None:
    """The session was told about this port, so a restart must not move it."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = _manager(registry=registry, runner=runner)
    await manager.start(manager.resolve([ReverseForwardSpec(1883)]))
    runner.alive.clear()
    runner.commands.clear()

    restored = await manager.reconcile()

    assert [forward.remote_port for forward in restored] == [40621]
    assert runner.matching("-R 127.0.0.1:40621:127.0.0.1:1883")
    assert _recorded(registry)[0]["remote_port"] == 40621


async def test_reconcile_keeps_live_master() -> None:
    runner = FakeRunner()
    manager = _manager(runner=runner)
    await manager.start(manager.resolve([ReverseForwardSpec(1883)]))
    runner.commands.clear()

    await manager.reconcile()

    assert runner.matching(" -M ") == []


async def test_redirect_moves_address() -> None:
    """Redirect moves a reverse forward to a new listening address."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = _manager(registry=registry, runner=runner)
    await manager.start(manager.resolve([ReverseForwardSpec(1883)]))
    runner.commands.clear()

    moved = await manager.redirect(
        lambda forward: ResolvedReverseForward(
            forward.spec, forward.remote_port, forward.control_path, forward.state, "172.18.0.1"
        )
    )

    assert moved[0].remote_host == "172.18.0.1"
    assert runner.matching("-O exit")
    assert runner.matching("-R 172.18.0.1:40621:127.0.0.1:1883")
    assert _recorded(registry)[0]["remote_host"] == "172.18.0.1"


async def test_remove_closes_one() -> None:
    """Remove closes only the reverse forward of that local port."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = _manager(registry=registry, runner=runner)
    await manager.start(manager.resolve([ReverseForwardSpec(1883), ReverseForwardSpec(1884)]))

    remaining = await manager.remove(1883)

    assert [forward.local_port for forward in remaining] == [1884]
    assert len(runner.alive) == 1
    assert [entry["spec"]["local_port"] for entry in _recorded(registry)] == [1884]


async def test_remove_rejects_unknown_port() -> None:
    with pytest.raises(ForwardConfigurationError, match="No reverse forward"):
        await _manager().remove(1883)


async def test_resolve_rejects_forwarded_port() -> None:
    """Resolve rejects a local port already forwarded back."""
    manager = _manager()
    await manager.start(manager.resolve([ReverseForwardSpec(1883)]))

    with pytest.raises(ForwardConfigurationError, match="already forwarded back"):
        manager.resolve([ReverseForwardSpec(1883)])


async def test_release_reports_stuck_master() -> None:
    class StuckRunner(FakeRunner):
        async def run(self, command: Any) -> str:
            if "-O exit" in str(command):
                msg = "refused"
                raise TransportError(msg)
            return await super().run(command)

    runner = StuckRunner()
    manager = _manager(runner=runner)
    await manager.start(manager.resolve([ReverseForwardSpec(1883)]))

    with pytest.raises(ForwardCleanupError) as excinfo:
        await manager.release_all()

    assert excinfo.value.failures[0]["resource_type"] == "reverse_forward"
    assert excinfo.value.failures[0]["locator"] == "1883"


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (TransportError("remote port forwarding failed"), ForwardSetupError),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
    ids=["failed", "cancelled"],
)
async def test_reconcile_failure_closes_master(
    error: BaseException, raised: type[BaseException]
) -> None:
    """A master left without its port would answer every later health check."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = _manager(registry=registry, runner=runner)
    await manager.start(manager.resolve([ReverseForwardSpec(1883)]))
    runner.alive.clear()
    runner.forward_error = error

    with pytest.raises(raised):
        await manager.reconcile()

    assert runner.alive == set()


async def test_reconcile_failed_check() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    starter = _manager(registry=registry, runner=runner)
    await starter.start(starter.resolve([ReverseForwardSpec(1883)]))
    runner.alive.clear()

    def check(forward: ResolvedReverseForward) -> None:
        msg = "not reachable"
        raise ForwardSetupError(msg)

    with pytest.raises(ForwardSetupError):
        await _manager(registry=registry, runner=runner, check=check).reconcile()

    assert runner.alive == set()


@pytest.mark.parametrize(
    ("state", "remote_port"),
    [(ResourceState.ACQUIRING, 40621), (ResourceState.OWNED, None)],
)
async def test_reconcile_restarts_unproven_master(
    state: ResourceState, remote_port: int | None
) -> None:
    """A master interrupted before its port was recorded may never have opened one."""
    runner = FakeRunner()
    registry = tmux_registry()
    forward = ResolvedReverseForward(ReverseForwardSpec(1883), remote_port, CONTROL, state)
    registry.update_session_data("h", {"reverse_forwards": [forward.to_dict()]})
    runner.alive.add(CONTROL)

    restored = await _manager(registry=registry, runner=runner).reconcile()

    assert runner.matching(f"-S {CONTROL} -O exit")
    assert runner.matching(" -M ")
    assert restored[0].remote_port == 40621
    assert _recorded(registry)[0]["state"] == "owned"


async def test_reconcile_trusts_owned_master() -> None:
    """Reconcile trusts a live master recorded owned with its port."""
    runner = FakeRunner()
    registry = tmux_registry()
    forward = ResolvedReverseForward(ReverseForwardSpec(1883), 40621, CONTROL, ResourceState.OWNED)
    registry.update_session_data("h", {"reverse_forwards": [forward.to_dict()]})
    runner.alive.add(CONTROL)

    await _manager(registry=registry, runner=runner).reconcile()

    assert runner.matching(" -M ") == []
    assert runner.matching("-O exit") == []


async def test_start_brackets_ipv6() -> None:
    """Start brackets IPv6 addresses so SSH can split the binding."""
    runner = FakeRunner()
    manager = _manager(runner=runner)
    [planned] = manager.resolve([ReverseForwardSpec(5000, remote_port=6000, local_host="::1")])

    await manager.start([replace(planned, remote_host="fd00::1")])

    assert runner.matching("-O forward -R '[fd00::1]:6000:[::1]:5000' ")


def test_manager_refuses_unsafe_handle() -> None:
    """Manager refuses a handle that would move its control sockets."""
    with pytest.raises(RegistryDataError, match="handle"):
        ReverseForwardManager("user@host", SessionRegistry(), "x/../../y", FakeRunner())
