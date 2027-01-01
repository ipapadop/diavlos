# SPDX-License-Identifier: Apache-2.0
"""Tests for preparing, checking, and releasing session-owned port forwards."""

import asyncio
import logging
import os
import socket
from dataclasses import replace
from pathlib import Path
from typing import Any, Self

import pytest

from diavlos import ForwardSpec, ResolvedForward
from diavlos.exceptions import (
    ForwardCleanupError,
    ForwardConfigurationError,
    ForwardSetupError,
    RegistryConflictError,
    RegistryDataError,
    RegistryLockError,
    TransportError,
)
from diavlos.forward import ForwardHealth, ForwardManager
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.transport import LocalTransport
from tests.unit.fakes import cancelled_during
from tests.unit.forward.fakes import MasterRunner, tmux_registry

CONTROL_DIRECTORY = f"/run/diavlos-ssh-{os.getuid()}"
"""Where a forward's control socket must be recorded to be acted on."""


class FakeRunner(LocalTransport):
    """Local transport that records SSH commands instead of running them."""

    def __init__(self, *, alive: bool = True) -> None:
        self.commands: list[str] = []
        self.alive = alive
        self.open_error: Exception | None = None

    async def run(self, command: Any) -> str:
        rendered = str(command)
        self.commands.append(rendered)
        if "-O check" in rendered and not self.alive:
            msg = "no master"
            raise TransportError(msg)
        if "-M" in rendered and self.open_error is not None:
            raise self.open_error
        return ""

    @property
    def opened(self) -> list[str]:
        """Only the commands that started a master."""
        return [command for command in self.commands if " -M " in f" {command} "]

    @property
    def forwarded(self) -> list[str]:
        """Only the commands that asked a master to carry a forwarding."""
        return [command for command in self.commands if " -O forward " in command]


def _record(registry: SessionRegistry, *forwards: ResolvedForward) -> None:
    registry.update_session_data("h", {"forwards": [forward.to_dict() for forward in forwards]})


def _manager(
    host: str | None = "user@host",
    registry: SessionRegistry | None = None,
    runner: FakeRunner | None = None,
) -> ForwardManager:
    return ForwardManager(host, registry or tmux_registry(), "h", runner or FakeRunner())


def _forward(local_port: int = 8080, *, tunnelled: bool = True, **kwargs: Any) -> ResolvedForward:
    return ResolvedForward(
        ForwardSpec(remote_port=80),
        local_port,
        f"{CONTROL_DIRECTORY}/fwd-h-{local_port}" if tunnelled else "",
        **kwargs,
    )


def test_specs_reject_shared_local_port() -> None:
    """`validate_specs` rejects two forwards on one local port."""
    specs = [
        ForwardSpec(remote_port=80, local_port=9000),
        ForwardSpec(remote_port=80, local_port=9000),
    ]

    with pytest.raises(ForwardConfigurationError, match="same local port"):
        ForwardManager.validate_specs(specs)


def test_resolve_chooses_port() -> None:
    """Resolve keeps a requested port and finds one otherwise."""
    manager = ForwardManager("user@host", tmux_registry(), "h", FakeRunner())

    resolved = manager.resolve(
        [ForwardSpec(remote_port=80, local_port=9111), ForwardSpec(remote_port=443)]
    )

    assert resolved[0].local_port == 9111
    assert resolved[1].local_port not in {0, 9111}
    assert all(forward.state is ResourceState.PLANNED for forward in resolved)
    assert all("fwd-h-" in forward.control_path for forward in resolved)


def test_resolve_local_owns_no_tunnel() -> None:
    """A session on this machine already reaches its own ports."""
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    resolved = manager.resolve([ForwardSpec(remote_port=9111, local_port=9111)])

    assert resolved[0].tunnelled is False
    assert resolved[0].local_port == 9111


@pytest.mark.parametrize(
    "spec",
    [ForwardSpec(remote_port=80, local_port=9111), ForwardSpec(remote_port=5432, target_host="db")],
)
def test_resolve_local_rejects_tunnel(spec: ForwardSpec) -> None:
    """Without a tunnel, nothing would listen on the port the forward names."""
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    with pytest.raises(ForwardConfigurationError, match="local session"):
        manager.resolve([spec])


def test_resolve_published_other_port() -> None:
    """A local container publishes its port at whichever local port the forward names."""
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    resolved = manager.resolve([ForwardSpec(remote_port=80, local_port=9111)], published=True)

    assert resolved[0].local_port == 9111


def test_resolve_local_keeps_port() -> None:
    """Without a tunnel, nothing listens on any port but the session's own."""
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    resolved = manager.resolve([ForwardSpec(remote_port=8123), ForwardSpec(remote_port=8124)])

    assert [forward.local_port for forward in resolved] == [8123, 8124]
    assert [forward.spec for forward in resolved] == [
        ForwardSpec(remote_port=8123),
        ForwardSpec(remote_port=8124),
    ]


def test_resolve_local_rejects_duplicate() -> None:
    """Resolve for a local session rejects the same port twice."""
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    with pytest.raises(ForwardConfigurationError, match="same local port"):
        manager.resolve([ForwardSpec(remote_port=8123), ForwardSpec(remote_port=8123)])


async def test_start_records_each_master() -> None:
    """Start opens one master per forward and records ownership."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = ForwardManager("user@host", registry, "h", runner)
    forwards = manager.resolve([ForwardSpec(remote_port=80, local_port=9111)])

    owned = await manager.start(forwards)

    assert [forward.state for forward in owned] == [ResourceState.OWNED]
    assert len(runner.opened) == 1
    assert runner.opened[0].startswith("ssh -M -S ")
    assert runner.opened[0].endswith(
        " -f -N -o BatchMode=yes -o ControlPersist=yes "
        "-o ClearAllForwardings=yes "
        "-o ForwardAgent=no -o ForwardX11=no -o PermitLocalCommand=no -- user@host"
    )
    assert runner.forwarded == [
        (
            f"ssh -F /dev/null -S {forwards[0].control_path} -O forward "
            "-L 127.0.0.1:9111:127.0.0.1:80 -- user@host"
        )
    ]
    recorded = registry.get_session("h")["data"]["forwards"]
    assert recorded[0]["state"] == "owned"
    assert recorded[0]["local_port"] == 9111


async def test_start_uses_connect_target() -> None:
    """A Docker host publishes the container port elsewhere, so the tunnel goes there."""
    runner = FakeRunner()
    manager = ForwardManager("user@host", tmux_registry(), "h", runner)
    forward = ResolvedForward(
        ForwardSpec(remote_port=80),
        9111,
        f"{CONTROL_DIRECTORY}/fwd-h-9111",
        connect_host="127.0.0.1",
        connect_port=9111,
    )

    await manager.start([forward])

    assert runner.forwarded[0].endswith("-L 127.0.0.1:9111:127.0.0.1:9111 -- user@host")


async def test_start_failure_releases_started() -> None:
    """Start releases what it started when one forward fails."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = ForwardManager("user@host", registry, "h", runner)
    forwards = [_forward(9001), _forward(9002)]

    async def fail_second(command: Any) -> str:
        rendered = str(command)
        runner.commands.append(rendered)
        if "9002" in rendered and " -M " in f" {rendered} ":
            msg = "port taken"
            raise TransportError(msg)
        return ""

    runner.run = fail_second  # type: ignore[method-assign]

    with pytest.raises(ForwardSetupError, match="Could not forward local port 9002"):
        await manager.start(forwards)

    assert any("-O exit" in command and "9001" in command for command in runner.commands)
    assert all(
        record["state"] == "released" for record in registry.get_session("h")["data"]["forwards"]
    )


async def test_start_local_runs_nothing() -> None:
    runner = FakeRunner()
    manager = ForwardManager(None, tmux_registry(), "h", runner)

    owned = await manager.start([_forward(9001, tunnelled=False)])

    assert owned[0].state is ResourceState.OWNED
    assert runner.commands == []


async def test_health_reports_dead_master() -> None:
    manager = ForwardManager("user@host", tmux_registry(), "h", FakeRunner(alive=False))

    assert await manager.health_all([_forward()]) == [ForwardHealth.ABSENT]


async def test_health_of_untunnelled_forward() -> None:
    """`health_all` treats an untunnelled forward as healthy."""
    runner = FakeRunner(alive=False)
    manager = ForwardManager(None, tmux_registry(), "h", runner)

    assert await manager.health_all([_forward(tunnelled=False)]) == [ForwardHealth.HEALTHY]
    assert runner.commands == []


async def test_reconcile_keeps_healthy_forward() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    await _manager(registry=registry, runner=runner).reconcile()

    assert runner.opened == []


async def test_reconcile_without_forwards() -> None:
    registry = tmux_registry()

    assert await _manager(registry=registry).reconcile() == []
    assert "forwards" not in registry.get_session("h")["data"]


async def test_reconcile_moves_changed_only() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    _record(
        registry,
        _forward(9001, state=ResourceState.OWNED),
        _forward(9002, state=ResourceState.OWNED),
    )

    def retarget(forward: ResolvedForward) -> ResolvedForward:
        if forward.local_port == 9002:
            return replace(forward, connect_host="10.0.0.5", connect_port=80)
        return forward

    moved = await _manager(registry=registry, runner=runner).reconcile(retarget)

    assert [forward.target for forward in moved] == [("127.0.0.1", 80), ("10.0.0.5", 80)]
    assert [command for command in runner.commands if "-O exit" in command] == [
        f"ssh -F /dev/null -S {CONTROL_DIRECTORY}/fwd-h-9002 -O exit -- user@host"
    ]
    assert runner.forwarded[0].endswith("-L 127.0.0.1:9002:10.0.0.5:80 -- user@host")
    recorded = registry.get_session("h")["data"]["forwards"]
    assert [record["state"] for record in recorded] == ["owned", "owned"]


async def test_release_exits_each_master() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    await _manager(registry=registry, runner=runner).release_all()

    assert any("-O exit" in command for command in runner.commands)
    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "released"


async def test_release_accepts_dead_master() -> None:
    runner = FakeRunner(alive=False)
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    await _manager(registry=registry, runner=runner).release_all()

    assert not any("-O exit" in command for command in runner.commands)


async def test_release_of_unchecked_master(tmp_path: Path) -> None:
    """If ssh can't run, a master that still runs must stay recorded, with its socket."""
    directory = tmp_path / Path(CONTROL_DIRECTORY).name
    directory.mkdir()
    path = directory / "fwd-h-9001"
    registry = tmux_registry()
    _record(registry, replace(_forward(9001, state=ResourceState.OWNED), control_path=str(path)))
    manager = _manager(registry=registry, runner=FakeRunner(alive=False))

    with socket.socket(socket.AF_UNIX) as master:
        master.bind(str(path))
        master.listen()
        with pytest.raises(ForwardCleanupError) as error:
            await manager.release_all()
        assert isinstance(error.value.failures[0].error, TransportError)
        assert path.exists()
        assert manager.items[0].state is ResourceState.OWNED

    # Closed, it leaves its socket behind, as a master that was killed does.
    await manager.release_all()
    assert not path.exists()


async def test_release_reports_failures() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    async def fail_exit(command: Any) -> str:
        rendered = str(command)
        runner.commands.append(rendered)
        if "-O exit" in rendered:
            msg = "stuck"
            raise TransportError(msg)
        return ""

    runner.run = fail_exit  # type: ignore[method-assign]

    with pytest.raises(ForwardCleanupError) as error:
        await _manager(registry=registry, runner=runner).release_all()

    assert error.value.failures[0].locator == "9001"
    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "owned"


async def test_release_skips_unstarted() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.PLANNED))

    await _manager(registry=registry, runner=runner).release_all()

    assert runner.commands == []


async def test_release_without_forwards() -> None:
    registry = tmux_registry()

    await _manager(registry=registry).release_all()

    assert "forwards" not in registry.get_session("h")["data"]


def test_items_reads_record() -> None:
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    assert [forward.local_port for forward in _manager(registry=registry).items] == [9001]


def test_items_is_empty_without_a_record() -> None:
    assert _manager(registry=SessionRegistry()).items == []


async def test_items_sees_other_manager() -> None:
    """The record, not the object, holds the forwards."""
    registry = tmux_registry()
    first = _manager(registry=registry)
    second = _manager(registry=registry)

    await first.start([_forward(9001)])

    assert [forward.local_port for forward in second.items] == [9001]


@pytest.mark.parametrize("raw_forwards", [{}, False, [None], [[]]])
def test_items_rejects_malformed(raw_forwards: object) -> None:
    registry = tmux_registry()
    registry.data["sessions"]["h"]["data"]["forwards"] = raw_forwards

    with pytest.raises(ForwardConfigurationError):
        _ = _manager(registry=registry).items


def test_resolve_rejects_forwarded_port() -> None:
    """Resolve rejects a local port the session already forwards."""
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    with pytest.raises(ForwardConfigurationError, match="already forwarded"):
        _manager(registry=registry).resolve([ForwardSpec(remote_port=80, local_port=9001)])


def test_resolve_avoids_taken_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    """A port that the session has, or that another forward of the call has or asks for."""
    candidates = iter([9001, 9002, 9003, 9003, 9004])

    class FakeSocket:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def bind(self, address: object) -> None:
            pass

        def getsockname(self) -> tuple[str, int]:
            return "127.0.0.1", next(candidates)

    monkeypatch.setattr("diavlos.forward.manager.socket.socket", lambda *_args: FakeSocket())
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    resolved = _manager(registry=registry).resolve(
        [
            ForwardSpec(remote_port=80),
            ForwardSpec(remote_port=81),
            ForwardSpec(remote_port=82, local_port=9002),
        ]
    )

    assert [forward.local_port for forward in resolved] == [9003, 9004, 9002]


async def test_start_appends_to_record() -> None:
    """Start keeps the existing forwards ahead in the record."""
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    added = await _manager(registry=registry).start([_forward(9002)])

    assert [forward.local_port for forward in added] == [9002]
    recorded = registry.get_session("h")["data"]["forwards"]
    assert [(record["local_port"], record["state"]) for record in recorded] == [
        (9001, "owned"),
        (9002, "owned"),
    ]


async def test_start_replaces_planned_record() -> None:
    """Creation records its forwards planned before the runtime starts."""
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.PLANNED))

    await _manager(registry=registry).start([_forward(9001)])

    recorded = registry.get_session("h")["data"]["forwards"]
    assert [(record["local_port"], record["state"]) for record in recorded] == [(9001, "owned")]


async def test_start_failure_keeps_existing() -> None:
    """Only the forwards this call started are closed, and only they leave the record."""
    runner = FakeRunner()
    registry = tmux_registry()
    runner.open_error = TransportError("port taken")
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    with pytest.raises(ForwardSetupError):
        await _manager(registry=registry, runner=runner).start([_forward(9002)])

    assert not any("-O exit" in command and "9001" in command for command in runner.commands)
    recorded = registry.get_session("h")["data"]["forwards"]
    assert [record["local_port"] for record in recorded] == [9001]


@pytest.mark.parametrize("cancelled", [False, True])
async def test_remove_closes_one(*, cancelled: bool) -> None:
    """A removal cancelled halfway would leave a record that opens the forward again."""
    runner = FakeRunner()
    registry = tmux_registry()
    forwards = [
        _forward(9001, state=ResourceState.OWNED),
        _forward(9002, state=ResourceState.OWNED),
    ]
    _record(registry, *forwards)

    removal = _manager(registry=registry, runner=runner).remove(9002)

    if cancelled:
        await cancelled_during(runner, "run", removal)
    else:
        assert await removal == forwards[:1]

    assert [command for command in runner.commands if "-O exit" in command] == [
        f"ssh -F /dev/null -S {CONTROL_DIRECTORY}/fwd-h-9002 -O exit -- user@host"
    ]
    assert [r["local_port"] for r in registry.get_session("h")["data"]["forwards"]] == [9001]


async def test_remove_rejects_unknown_port() -> None:
    registry = tmux_registry()
    _record(registry, _forward(9001))

    with pytest.raises(ForwardConfigurationError, match="No forward"):
        await _manager(registry=registry).remove(9002)


async def test_remove_needs_a_record_that_can_be_saved() -> None:
    """A tunnel that is closed but still recorded would be opened again."""

    def refuse(_data: dict[str, Any]) -> None:
        msg = "changed"
        raise RegistryConflictError(msg)

    runner = FakeRunner()
    source = tmux_registry()
    _record(source, _forward(9001, state=ResourceState.OWNED))

    with pytest.raises(RegistryConflictError):
        await _manager(
            registry=SessionRegistry(source.data, on_change=refuse), runner=runner
        ).remove(9001)

    assert not any("-O exit" in command for command in runner.commands)


@pytest.mark.parametrize("failing_save", [2, 3])
async def test_start_that_cannot_be_saved_closes_its_tunnels(failing_save: int) -> None:
    """A tunnel must not stay open after a call that raised, whichever save failed."""
    saves = 0

    def refuse_once(_data: dict[str, Any]) -> None:
        nonlocal saves
        saves += 1
        if saves == failing_save:
            msg = "locked"
            raise RegistryLockError(msg)

    runner = FakeRunner()
    source = tmux_registry()
    _record(source, _forward(9000, state=ResourceState.OWNED))
    registry = SessionRegistry(source.data, on_change=refuse_once)
    manager = _manager(registry=registry, runner=runner)

    with pytest.raises(RegistryLockError):
        await manager.start([_forward(9001), _forward(9002)])

    started = {port for port in (9001, 9002) if f"fwd-h-{port} -f" in "\n".join(runner.commands)}
    closed = {
        port for port in (9001, 9002) if f"fwd-h-{port} -O exit" in "\n".join(runner.commands)
    }
    assert started == closed == ({9001} if failing_save == 2 else {9001, 9002})
    assert [tunnel.local_port for tunnel in manager.items] == [9000]


async def test_remove_failure_keeps_record() -> None:
    """Remove keeps recording a forward it could not close."""
    runner = FakeRunner()
    registry = tmux_registry()

    async def fail_exit(command: Any) -> str:
        rendered = str(command)
        runner.commands.append(rendered)
        if "-O exit" in rendered:
            msg = "stuck"
            raise TransportError(msg)
        return ""

    runner.run = fail_exit  # type: ignore[method-assign]
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    with pytest.raises(ForwardCleanupError):
        await _manager(registry=registry, runner=runner).remove(9001)

    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "owned"


async def test_reconcile_drops_unstarted() -> None:
    """An interrupted addition or removal must not bring a tunnel back."""
    runner = FakeRunner(alive=False)
    registry = tmux_registry()
    _record(
        registry,
        _forward(9001, state=ResourceState.OWNED),
        _forward(9002, state=ResourceState.PLANNED),
        _forward(9003, state=ResourceState.RELEASED),
    )

    restored = await _manager(registry=registry, runner=runner).reconcile()

    assert [forward.local_port for forward in restored] == [9001]
    assert len(runner.opened) == 1
    assert "9001" in runner.opened[0]
    assert [r["local_port"] for r in registry.get_session("h")["data"]["forwards"]] == [9001]


async def test_start_brackets_ipv6() -> None:
    """Start brackets an IPv6 target so SSH can split the binding."""
    runner = FakeRunner()
    manager = ForwardManager("user@host", tmux_registry(), "h", runner)

    await manager.start(
        manager.resolve([ForwardSpec(remote_port=80, local_port=9111, target_host="::1")])
    )

    assert runner.forwarded[0].endswith("-L '127.0.0.1:9111:[::1]:80' -- user@host")


async def test_ssh_options_end_before_host() -> None:
    """OpenSSH parses options after the host, so the host and anything after are operands."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = ForwardManager("user@host", registry, "h", runner)

    await manager.start(manager.resolve([ForwardSpec(remote_port=80, local_port=9111)]))
    await manager.release_all()

    assert runner.commands
    assert all(command.endswith(" -- user@host") for command in runner.commands)


@pytest.mark.parametrize("host", ["", "-oProxyCommand=touch /tmp/pwned", "evil/host", "a b"])
async def test_rejects_a_host_ssh_would_misread(host: str) -> None:
    """A host recorded in a session is checked like one given to the SSH transport."""
    runner = FakeRunner()
    manager = ForwardManager(host, tmux_registry(), "h", runner)

    with pytest.raises(ForwardSetupError):
        await manager.start(manager.resolve([ForwardSpec(remote_port=80, local_port=9111)]))
    with pytest.raises(ForwardSetupError, match="SSH host"):
        manager._control_command(_forward(9111), "check")
    assert runner.opened == []


async def test_bad_host_releases_no_tunnels() -> None:
    """Only building an ssh command checks the host, so cleanup of a record still runs."""
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.PLANNED))

    await ForwardManager("", registry, "h", FakeRunner()).release_all()

    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "released"


async def test_control_ignores_ssh_config() -> None:
    runner = FakeRunner()
    manager = ForwardManager("user@host", tmux_registry(), "h", runner)

    await manager.start(manager.resolve([ForwardSpec(remote_port=80, local_port=9111)]))
    await manager.release_all()

    control = [command for command in runner.commands if " -O " in command]
    assert {command.split(" -O ")[1].split()[0] for command in control} == {
        "forward",
        "check",
        "exit",
    }
    assert all(command.startswith("ssh -F /dev/null -S ") for command in control)


async def test_start_failure_closes_master() -> None:
    """Start closes the master when its forward cannot be opened."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = ForwardManager("user@host", registry, "h", runner)
    run = runner.run

    async def refuse_forward(command: Any) -> str:
        if "-O forward" in str(command):
            runner.commands.append(str(command))
            msg = "Port forwarding failed"
            raise TransportError(msg)
        return await run(command)

    runner.run = refuse_forward  # type: ignore[method-assign]

    with pytest.raises(ForwardSetupError, match="Could not forward local port 9111"):
        await manager.start(manager.resolve([ForwardSpec(remote_port=80, local_port=9111)]))

    assert any("-O exit" in command for command in runner.commands)
    assert registry.get_session("h")["data"]["forwards"] == []


async def test_reconcile_restarts_unowned_master() -> None:
    """A master interrupted before its forward was added answers a check without one."""
    runner = FakeRunner()
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.ACQUIRING))

    restored = await _manager(registry=registry, runner=runner).reconcile()

    assert any(
        f"-S {CONTROL_DIRECTORY}/fwd-h-9001 -O exit" in command for command in runner.commands
    )
    assert len(runner.opened) == 1
    assert any("-O forward -L 127.0.0.1:9001:" in command for command in runner.commands)
    assert restored[0].state is ResourceState.OWNED


async def test_reconcile_records_acquiring() -> None:
    """A master restarted without its forward must not stay recorded owned."""
    runner = FakeRunner(alive=False)
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))
    run = runner.run

    async def refuse_forward(command: Any) -> str:
        if "-O forward" in str(command):
            msg = "Port forwarding failed"
            raise TransportError(msg)
        return await run(command)

    runner.run = refuse_forward  # type: ignore[method-assign]

    with pytest.raises(ForwardSetupError, match="Could not restore"):
        await _manager(registry=registry, runner=runner).reconcile()

    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "acquiring"


def test_manager_refuses_unsafe_handle() -> None:
    """Manager refuses a handle that would move its control sockets."""
    with pytest.raises(RegistryDataError, match="handle"):
        ForwardManager("user@host", SessionRegistry(), "x/../../y", FakeRunner())


TUNNEL_LOGGER = "diavlos.forward.tunnel"
SENSITIVE = "hunter2"


def _fail_on(runner: FakeRunner, *fragments: str) -> None:
    """Make each command containing one of the fragments fail with a secret in its error."""
    run = runner.run

    async def refuse(command: Any) -> str:
        if any(fragment in str(command) for fragment in fragments):
            raise TransportError(SENSITIVE)
        return await run(command)

    runner.run = refuse  # type: ignore[method-assign]


async def test_start_logs_each_tunnel_it_opened(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="diavlos")

    await _manager().start([_forward(9001), _forward(9002, tunnelled=False)])

    assert caplog.record_tuples == [
        (TUNNEL_LOGGER, logging.INFO, "Session 'h': opened the forward of local port 9001")
    ]


async def test_failed_start_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed start logs only what its rollback could not close."""
    caplog.set_level(logging.DEBUG, logger="diavlos")
    runner = FakeRunner()
    registry = tmux_registry()
    _fail_on(runner, "fwd-h-9002 -f", "fwd-h-9001 -O exit")

    with pytest.raises(ForwardSetupError):
        await _manager(registry=registry, runner=runner).start([_forward(9001), _forward(9002)])

    assert [entry for entry in caplog.record_tuples if entry[1] > logging.DEBUG] == [
        (
            TUNNEL_LOGGER,
            logging.WARNING,
            (
                "Session 'h': could not close the forward of local port 9001 during rollback; "
                "it stays recorded: TransportError"
            ),
        )
    ]
    assert [r["local_port"] for r in registry.get_session("h")["data"]["forwards"]] == [9001]
    assert SENSITIVE not in caplog.text


async def test_unfinished_rollback_log(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unfinished rollback does not claim what stays recorded."""
    caplog.set_level(logging.DEBUG, logger="diavlos")
    runner = FakeRunner()
    manager = _manager(runner=runner)
    _fail_on(runner, "fwd-h-9002 -f", "fwd-h-9001 -O exit")
    persist = manager._persist

    def refuse_in_rollback(tunnels: Any) -> None:
        if any("-O exit" in command for command in runner.commands):
            raise OSError(SENSITIVE)
        persist(tunnels)

    monkeypatch.setattr(manager, "_persist", refuse_in_rollback)

    with pytest.raises(ForwardSetupError, match="Could not forward local port 9002"):
        await manager.start([_forward(9001), _forward(9002)])

    assert [entry for entry in caplog.record_tuples if entry[1] > logging.DEBUG] == [
        (
            TUNNEL_LOGGER,
            logging.WARNING,
            "Session 'h': could not finish rolling back its forwards: OSError",
        ),
        (
            TUNNEL_LOGGER,
            logging.WARNING,
            (
                "Session 'h': could not close the forward of local port 9001 during rollback: "
                "TransportError"
            ),
        ),
    ]
    assert SENSITIVE not in caplog.text


async def test_master_without_forward_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A master left running without its forwarding is logged."""
    caplog.set_level(logging.DEBUG, logger="diavlos")
    runner = FakeRunner(alive=False)
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))
    # The master is gone when reconcile checks it, and answers once it is started again.
    run = runner.run

    async def start_master(command: Any) -> str:
        runner.alive = runner.alive or " -M " in str(command)
        return await run(command)

    runner.run = start_master  # type: ignore[method-assign]
    _fail_on(runner, "-O forward", "-O exit")

    with pytest.raises(ForwardSetupError, match="Could not restore"):
        await _manager(registry=registry, runner=runner).reconcile()

    assert [entry for entry in caplog.record_tuples if entry[1] > logging.DEBUG] == [
        (
            TUNNEL_LOGGER,
            logging.WARNING,
            (
                "Session 'h': could not close the SSH master of the forward of local port 9001 "
                "after it failed to open: TransportError"
            ),
        )
    ]
    assert SENSITIVE not in caplog.text


async def test_reconcile_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reconcile logs what it restored without the error of the check."""
    caplog.set_level(logging.DEBUG, logger="diavlos")
    runner = FakeRunner()
    registry = tmux_registry()
    _record(
        registry,
        _forward(9001, state=ResourceState.OWNED),
        _forward(9002, state=ResourceState.OWNED),
    )
    _fail_on(runner, "fwd-h-9002 -O check")

    await _manager(registry=registry, runner=runner).reconcile()

    assert [entry for entry in caplog.record_tuples if entry[1] > logging.DEBUG] == [
        (TUNNEL_LOGGER, logging.INFO, "Session 'h': restored the forward of local port 9002")
    ]
    assert "no SSH master answers for the forward of local port 9002: TransportError" in caplog.text
    assert SENSITIVE not in caplog.text


async def test_move_and_remove_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="diavlos")
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))
    manager = _manager(registry=registry)

    await manager.reconcile(
        lambda forward: replace(forward, connect_host="10.0.0.5", connect_port=80)
    )
    await manager.remove(9001)

    assert caplog.record_tuples == [
        (
            TUNNEL_LOGGER,
            logging.INFO,
            "Session 'h': moved the forward of local port 9001",
        ),
        (TUNNEL_LOGGER, logging.INFO, "Session 'h': removed the forward of local port 9001"),
    ]


@pytest.mark.parametrize("operation", ["start", "reconcile", "move", "release_all", "remove"])
async def test_waits_for_resource_lock(operation: str) -> None:
    """Another manager of the session must not change the record at the same time."""
    registry = tmux_registry()
    owned = _forward(9001, state=ResourceState.OWNED)
    _record(registry, owned)
    runner = MasterRunner(live=[owned.control_path])
    arguments: dict[str, tuple[Any, ...]] = {
        "start": ([_forward(9002)],),
        "move": (lambda tunnel: replace(tunnel, connect_host="10.0.0.1"),),
        "remove": (9001,),
    }
    manager = ForwardManager("user@host", registry, "h", runner)

    async with registry.resource_lock("h"):
        method = getattr(manager, "reconcile" if operation == "move" else operation)
        running = asyncio.create_task(method(*arguments.get(operation, ())))
        await asyncio.sleep(0.01)
        assert runner.commands == []
        assert manager.items == [owned]
    await running

    assert runner.commands != []


@pytest.mark.parametrize("operation", ["start", "move"])
async def test_records_before_master(operation: str) -> None:
    """A crash while a master starts must leave a record that a cleanup releases."""
    registry = tmux_registry()
    recorded: list[list[ResourceState]] = []

    class WatchingRunner(MasterRunner):
        async def run(self, command: Any) -> str:
            if " -M " in str(command):
                recorded.append([forward.state for forward in manager.items])
            return await super().run(command)

    manager = ForwardManager("user@host", registry, "h", WatchingRunner())
    if operation == "start":
        await manager.start([_forward(9001)])
    else:
        _record(registry, _forward(9001, state=ResourceState.OWNED))
        await manager.reconcile(lambda tunnel: replace(tunnel, connect_host="10.0.0.1"))

    assert recorded == [[ResourceState.ACQUIRING]]


async def test_reconcile_restores_the_others() -> None:
    """One tunnel that fails must not keep the others closed."""
    runner = FakeRunner(alive=False)
    registry = tmux_registry()
    _record(registry, *(_forward(port, state=ResourceState.OWNED) for port in (9001, 9002, 9003)))
    _fail_on(runner, "-L 127.0.0.1:9001:", "-L 127.0.0.1:9003:")
    manager = _manager(registry=registry, runner=runner)

    with pytest.raises(ForwardSetupError, match="the forwards of local ports 9001, 9003") as raised:
        await manager.reconcile()

    assert isinstance(raised.value.__cause__, TransportError)
    assert [forward.state.value for forward in manager.items] == ["acquiring", "owned", "acquiring"]
    assert [forward.local_port for forward in await manager.remove(9001)] == [9002, 9003]


@pytest.mark.parametrize(("alive", "state"), [(True, "owned"), (False, "acquiring")])
async def test_reconcile_without_an_endpoint(*, alive: bool, state: str) -> None:
    """A tunnel whose endpoint is unknown is left as it is, and one that is gone isn't open."""
    runner = FakeRunner(alive=alive)
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))
    manager = _manager(registry=registry, runner=runner)

    def retarget(_forward: ResolvedForward) -> ResolvedForward:
        msg = "no endpoint"
        raise ForwardSetupError(msg)

    with pytest.raises(ForwardSetupError, match="Could not restore"):
        await manager.reconcile(retarget)

    assert len(runner.commands) == 1
    assert manager.items[0].state.value == state


@pytest.mark.parametrize("hanging", [" -M ", "-O forward"])
async def test_silent_host_is_given_up(monkeypatch: pytest.MonkeyPatch, hanging: str) -> None:
    """An `ssh` that never ends must not hold the lock of the session."""
    monkeypatch.setattr("diavlos.forward.tunnel.SSH_TIMEOUT_SECONDS", 0.05)
    runner = MasterRunner()
    run = runner.run

    async def hang(command: Any) -> str:
        if hanging in str(command):
            await asyncio.Event().wait()
        return await run(command)

    runner.run = hang  # type: ignore[method-assign]
    registry = tmux_registry()
    manager = ForwardManager("user@host", registry, "h", runner)

    async with asyncio.timeout(5):
        with pytest.raises(ForwardSetupError) as raised:
            await manager.start([_forward(9001)])

    assert "did not end within 0.05 seconds" in str(raised.value.__cause__)
    assert manager.items == []
    assert runner.alive == set()


async def test_hanging_master_is_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second master would run without a socket, where nothing could close it."""
    directory = tmp_path / Path(CONTROL_DIRECTORY).name
    directory.mkdir(mode=0o700)
    path = directory / "fwd-h-9001"
    registry = tmux_registry()
    _record(registry, replace(_forward(9001, state=ResourceState.OWNED), control_path=str(path)))
    runner = FakeRunner(alive=False)
    manager = _manager(registry=registry, runner=runner)

    with socket.socket(socket.AF_UNIX) as listener:
        monkeypatch.chdir(directory)  # The full path can be too long for a socket.
        listener.bind(path.name)
        listener.listen()
        with pytest.raises(ForwardSetupError, match="Could not restore"):
            await manager.reconcile()

    # Checked once, because each check of a hanging master takes the whole time limit.
    assert [command.split(" -O ")[1] for command in runner.commands] == ["check -- user@host"]

    # The check can fail once for a tunnel that works, so the next one must not close it.
    runner.alive = True
    await manager.reconcile()
    assert not any("-O exit" in command or " -M " in command for command in runner.commands)
