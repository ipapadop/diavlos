# SPDX-License-Identifier: MIT
"""Tests for preparing, checking, and releasing session-owned port forwards."""

import logging
import os
from dataclasses import replace
from typing import Any, Self

import pytest

from diavlos import ForwardSpec, ResolvedForward
from diavlos.exceptions import (
    ForwardCleanupError,
    ForwardConfigurationError,
    ForwardSetupError,
    RegistryDataError,
    TransportError,
)
from diavlos.forward import ForwardHealth, ForwardManager
from diavlos.registry import SessionRegistry
from diavlos.registry.resources import ResourceState
from diavlos.transport import LocalTransport
from tests.diavlos.fakes import cancelled_during
from tests.diavlos.forward.fakes import tmux_registry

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


def test_validate_specs_rejects_two_forwards_on_one_local_port() -> None:
    specs = [ForwardSpec(remote_port=80, local_port=9000), ForwardSpec(80, local_port=9000)]

    with pytest.raises(ForwardConfigurationError, match="same local port"):
        ForwardManager.validate_specs(specs)


def test_resolve_keeps_a_requested_port_and_finds_one_otherwise() -> None:
    manager = ForwardManager("user@host", tmux_registry(), "h", FakeRunner())

    resolved = manager.resolve([ForwardSpec(80, local_port=9111), ForwardSpec(443)])

    assert resolved[0].local_port == 9111
    assert resolved[1].local_port not in {0, 9111}
    assert all(forward.state is ResourceState.PLANNED for forward in resolved)
    assert all("fwd-h-" in forward.control_path for forward in resolved)


def test_resolve_for_a_local_session_owns_no_tunnel() -> None:
    """A session on this machine already reaches its own ports."""
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    resolved = manager.resolve([ForwardSpec(9111, local_port=9111)])

    assert resolved[0].tunnelled is False
    assert resolved[0].local_port == 9111


@pytest.mark.parametrize(
    "spec", [ForwardSpec(80, local_port=9111), ForwardSpec(5432, target_host="db")]
)
def test_resolve_for_a_local_session_rejects_what_needs_a_tunnel(spec: ForwardSpec) -> None:
    """Without a tunnel, nothing would listen on the port the forward names."""
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    with pytest.raises(ForwardConfigurationError, match="local session"):
        manager.resolve([spec])


def test_resolve_accepts_another_local_port_for_a_published_forward() -> None:
    """A local container publishes its port at whichever local port the forward names."""
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    resolved = manager.resolve([ForwardSpec(80, local_port=9111)], published=True)

    assert resolved[0].local_port == 9111


def test_resolve_for_a_local_session_offers_the_port_itself() -> None:
    """Without a tunnel, nothing listens on any port but the session's own."""
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    resolved = manager.resolve([ForwardSpec(8123), ForwardSpec(8124)])

    assert [forward.local_port for forward in resolved] == [8123, 8124]
    assert [forward.spec for forward in resolved] == [ForwardSpec(8123), ForwardSpec(8124)]


def test_resolve_for_a_local_session_rejects_the_same_port_twice() -> None:
    manager = ForwardManager(None, tmux_registry(), "h", FakeRunner())

    with pytest.raises(ForwardConfigurationError, match="same local port"):
        manager.resolve([ForwardSpec(8123), ForwardSpec(8123)])


async def test_start_opens_one_master_per_forward_and_records_ownership() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    manager = ForwardManager("user@host", registry, "h", runner)
    forwards = manager.resolve([ForwardSpec(80, local_port=9111)])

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


async def test_start_tunnels_to_the_connect_target_when_one_is_set() -> None:
    """A Docker host publishes the container port elsewhere, so the tunnel goes there."""
    runner = FakeRunner()
    manager = ForwardManager("user@host", tmux_registry(), "h", runner)
    forward = ResolvedForward(
        ForwardSpec(80),
        9111,
        f"{CONTROL_DIRECTORY}/fwd-h-9111",
        connect_host="127.0.0.1",
        connect_port=9111,
    )

    await manager.start([forward])

    assert runner.forwarded[0].endswith("-L 127.0.0.1:9111:127.0.0.1:9111 -- user@host")


async def test_start_releases_what_it_started_when_one_forward_fails() -> None:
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


async def test_start_of_a_local_session_starts_nothing() -> None:
    runner = FakeRunner()
    manager = ForwardManager(None, tmux_registry(), "h", runner)

    owned = await manager.start([_forward(9001, tunnelled=False)])

    assert owned[0].state is ResourceState.OWNED
    assert runner.commands == []


async def test_health_all_reports_a_master_that_is_gone() -> None:
    manager = ForwardManager("user@host", tmux_registry(), "h", FakeRunner(alive=False))

    assert await manager.health_all([_forward()]) == [ForwardHealth.ABSENT]


async def test_health_all_treats_an_untunnelled_forward_as_healthy() -> None:
    runner = FakeRunner(alive=False)
    manager = ForwardManager(None, tmux_registry(), "h", runner)

    assert await manager.health_all([_forward(tunnelled=False)]) == [ForwardHealth.HEALTHY]
    assert runner.commands == []


async def test_reconcile_leaves_a_healthy_forward_alone() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    await _manager(registry=registry, runner=runner).reconcile()

    assert runner.opened == []


async def test_reconcile_without_forwards_records_nothing() -> None:
    registry = tmux_registry()

    assert await _manager(registry=registry).reconcile() == []
    assert "forwards" not in registry.get_session("h")["data"]


async def test_redirect_moves_only_a_forward_whose_target_changed() -> None:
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

    moved = await _manager(registry=registry, runner=runner).redirect(retarget)

    assert [forward.target for forward in moved] == [("127.0.0.1", 80), ("10.0.0.5", 80)]
    assert [command for command in runner.commands if "-O exit" in command] == [
        f"ssh -F /dev/null -S {CONTROL_DIRECTORY}/fwd-h-9002 -O exit -- user@host"
    ]
    assert runner.forwarded[0].endswith("-L 127.0.0.1:9002:10.0.0.5:80 -- user@host")
    recorded = registry.get_session("h")["data"]["forwards"]
    assert [record["state"] for record in recorded] == ["owned", "owned"]


async def test_release_all_asks_each_master_to_exit() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    await _manager(registry=registry, runner=runner).release_all()

    assert any("-O exit" in command for command in runner.commands)
    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "released"


async def test_release_all_accepts_a_master_that_is_already_gone() -> None:
    runner = FakeRunner(alive=False)
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    await _manager(registry=registry, runner=runner).release_all()

    assert not any("-O exit" in command for command in runner.commands)


async def test_release_all_reports_what_it_could_not_close() -> None:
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

    assert error.value.failures[0]["locator"] == "9001"
    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "owned"


async def test_release_all_skips_a_forward_that_was_never_started() -> None:
    runner = FakeRunner()
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.PLANNED))

    await _manager(registry=registry, runner=runner).release_all()

    assert runner.commands == []


async def test_release_all_without_forwards_records_nothing() -> None:
    registry = tmux_registry()

    await _manager(registry=registry).release_all()

    assert "forwards" not in registry.get_session("h")["data"]


def test_items_reads_the_forwards_from_the_record() -> None:
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    assert [forward.local_port for forward in _manager(registry=registry).items] == [9001]


def test_items_is_empty_without_a_record() -> None:
    assert _manager(registry=SessionRegistry()).items == []


async def test_items_sees_changes_made_through_another_manager() -> None:
    """The record, not the object, holds the forwards."""
    registry = tmux_registry()
    first = _manager(registry=registry)
    second = _manager(registry=registry)

    await first.start([_forward(9001)])

    assert [forward.local_port for forward in second.items] == [9001]


@pytest.mark.parametrize("raw_forwards", [{}, False, [None], [[]]])
def test_items_rejects_malformed_forward_collections(raw_forwards: object) -> None:
    registry = tmux_registry()
    registry.data["sessions"]["h"]["data"]["forwards"] = raw_forwards

    with pytest.raises(ForwardConfigurationError):
        _ = _manager(registry=registry).items


def test_resolve_rejects_a_local_port_the_session_already_forwards() -> None:
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    with pytest.raises(ForwardConfigurationError, match="already forwarded"):
        _manager(registry=registry).resolve([ForwardSpec(80, local_port=9001)])


def test_resolve_finds_a_port_outside_the_ones_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    candidates = iter([9001, 9002])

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

    resolved = _manager(registry=registry).resolve([ForwardSpec(80)])

    assert resolved[0].local_port == 9002


async def test_start_keeps_the_existing_forwards_ahead_in_the_record() -> None:
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))

    added = await _manager(registry=registry).start([_forward(9002)])

    assert [forward.local_port for forward in added] == [9002]
    recorded = registry.get_session("h")["data"]["forwards"]
    assert [(record["local_port"], record["state"]) for record in recorded] == [
        (9001, "owned"),
        (9002, "owned"),
    ]


async def test_start_replaces_a_planned_record_of_the_same_port() -> None:
    """Creation records its forwards planned before the runtime starts."""
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.PLANNED))

    await _manager(registry=registry).start([_forward(9001)])

    recorded = registry.get_session("h")["data"]["forwards"]
    assert [(record["local_port"], record["state"]) for record in recorded] == [(9001, "owned")]


async def test_start_leaves_the_existing_forwards_alone_when_one_fails() -> None:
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
async def test_remove_closes_one_forward_and_keeps_the_others(*, cancelled: bool) -> None:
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


async def test_remove_rejects_a_port_the_session_does_not_forward() -> None:
    registry = tmux_registry()
    _record(registry, _forward(9001))

    with pytest.raises(ForwardConfigurationError, match="No forward"):
        await _manager(registry=registry).remove(9002)


async def test_remove_keeps_recording_a_forward_it_could_not_close() -> None:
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


async def test_reconcile_drops_forwards_that_were_never_started_or_already_closed() -> None:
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


async def test_start_brackets_an_ipv6_target_so_ssh_can_split_the_binding() -> None:
    runner = FakeRunner()
    manager = ForwardManager("user@host", tmux_registry(), "h", runner)

    await manager.start(manager.resolve([ForwardSpec(80, local_port=9111, target_host="::1")]))

    assert runner.forwarded[0].endswith("-L '127.0.0.1:9111:[::1]:80' -- user@host")


async def test_every_ssh_command_ends_options_before_the_host() -> None:
    """OpenSSH parses options after the host, so the host and anything after are operands."""
    runner = FakeRunner()
    registry = tmux_registry()
    manager = ForwardManager("user@host", registry, "h", runner)

    await manager.start(manager.resolve([ForwardSpec(80, local_port=9111)]))
    await manager.release_all()

    assert runner.commands
    assert all(command.endswith(" -- user@host") for command in runner.commands)


@pytest.mark.parametrize("host", ["", "-oProxyCommand=touch /tmp/pwned", "evil/host", "a b"])
async def test_rejects_a_host_ssh_would_misread(host: str) -> None:
    """A host recorded in a session is checked like one given to the SSH transport."""
    runner = FakeRunner()
    manager = ForwardManager(host, tmux_registry(), "h", runner)

    with pytest.raises(ForwardSetupError):
        await manager.start(manager.resolve([ForwardSpec(80, local_port=9111)]))
    with pytest.raises(ForwardSetupError, match="SSH host"):
        manager._control_command(_forward(9111), "check")
    assert runner.opened == []


async def test_a_host_ssh_would_misread_does_not_block_releasing_no_tunnels() -> None:
    """Only building an ssh command checks the host, so cleanup of a record still runs."""
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.PLANNED))

    await ForwardManager("", registry, "h", FakeRunner()).release_all()

    assert registry.get_session("h")["data"]["forwards"][0]["state"] == "released"


async def test_every_control_command_skips_the_callers_ssh_config() -> None:
    runner = FakeRunner()
    manager = ForwardManager("user@host", tmux_registry(), "h", runner)

    await manager.start(manager.resolve([ForwardSpec(80, local_port=9111)]))
    await manager.release_all()

    control = [command for command in runner.commands if " -O " in command]
    assert {command.split(" -O ")[1].split()[0] for command in control} == {
        "forward",
        "check",
        "exit",
    }
    assert all(command.startswith("ssh -F /dev/null -S ") for command in control)


async def test_start_closes_the_master_when_its_forward_cannot_be_opened() -> None:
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
        await manager.start(manager.resolve([ForwardSpec(80, local_port=9111)]))

    assert any("-O exit" in command for command in runner.commands)
    assert registry.get_session("h")["data"]["forwards"] == []


async def test_reconcile_restarts_a_live_master_not_recorded_owned() -> None:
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


async def test_reconcile_records_a_restart_acquiring_until_its_forward_is_added() -> None:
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


def test_manager_refuses_a_handle_that_would_move_its_control_sockets() -> None:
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


async def test_a_failed_start_logs_only_what_its_rollback_could_not_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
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


async def test_an_unfinished_rollback_does_not_claim_what_stays_recorded(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG, logger="diavlos")
    runner = FakeRunner()
    manager = _manager(runner=runner)
    _fail_on(runner, "fwd-h-9002 -f", "fwd-h-9001 -O exit")
    persist = manager._persist

    def refuse_released(tunnels: Any) -> None:
        if any(tunnel.state is ResourceState.RELEASED for tunnel in tunnels):
            raise OSError(SENSITIVE)
        persist(tunnels)

    monkeypatch.setattr(manager, "_persist", refuse_released)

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


async def test_a_master_left_running_without_its_forwarding_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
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


async def test_reconcile_logs_what_it_restored_without_the_error_of_the_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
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


async def test_redirect_and_remove_log_the_tunnel_they_changed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="diavlos")
    registry = tmux_registry()
    _record(registry, _forward(9001, state=ResourceState.OWNED))
    manager = _manager(registry=registry)

    await manager.redirect(
        lambda forward: replace(forward, connect_host="10.0.0.5", connect_port=80)
    )
    await manager.remove(9001)

    assert caplog.record_tuples == [
        (
            TUNNEL_LOGGER,
            logging.INFO,
            "Session 'h': moved the forward of local port 9001 to its new target",
        ),
        (TUNNEL_LOGGER, logging.INFO, "Session 'h': removed the forward of local port 9001"),
    ]
