# SPDX-License-Identifier: MIT
import subprocess
from collections.abc import Callable

import pytest
from integration import support

from tests import waiting


class _ClosingDockerClient:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FailingCloseDockerClient:
    def __init__(self) -> None:
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1
        msg = "close failed"
        raise RuntimeError(msg)


def _probe_skips(*_args: object) -> None:
    pytest.skip("probe unavailable")


def test_ssh_command_probe_is_noninteractive_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(support.subprocess, "run", run)

    support.probe_ssh_command("test-host", "command -v tmux", "tmux over SSH integration")

    assert calls == [
        (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "test-host",
                "command -v tmux",
            ],
            {
                "capture_output": True,
                "text": True,
                "check": False,
                "stdin": subprocess.DEVNULL,
                "timeout": 10,
            },
        )
    ]


@pytest.mark.parametrize(
    ("probe", "capability"),
    [
        pytest.param(lambda: support.probe_ssh("test-host"), "ssh integration", id="primary"),
        pytest.param(
            lambda: support.require_command("test-host", "tmux", "tmux over SSH"),
            "tmux over SSH integration",
            id="remote-command",
        ),
    ],
)
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        pytest.param(
            subprocess.TimeoutExpired("ssh", 10),
            "SSH probe timed out after 10 seconds",
            id="timeout",
        ),
        pytest.param(
            OSError("ssh unavailable"),
            "could not start SSH probe: ssh unavailable",
            id="os-error",
        ),
    ],
)
async def test_ssh_probes_skip_actionably_when_subprocess_fails(
    monkeypatch: pytest.MonkeyPatch,
    probe: Callable[[], None],
    capability: str,
    error: Exception,
    reason: str,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(support.subprocess, "run", fail)

    with pytest.raises(pytest.skip.Exception, match=rf"^{capability} unavailable: {reason}$"):
        await probe()


def test_dtach_local_probe_requires_all_process_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probed: list[str] = []

    def which(command: str) -> str:
        probed.append(command)
        return f"/usr/bin/{command}"

    monkeypatch.setattr(support.shutil, "which", which)

    support.require_local_commands(("dtach", "pkill", "pgrep"), "dtach integration")

    assert probed == ["dtach", "pkill", "pgrep"]


def test_dtach_remote_probe_requires_all_process_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probes: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        support,
        "probe_ssh_command",
        lambda host, command, capability: probes.append((host, command, capability)),
    )

    support.require_commands(
        "test-host",
        ("dtach", "pkill", "pgrep"),
        "dtach over SSH",
    )

    assert probes == [
        ("test-host", "command -v dtach", "dtach over SSH integration"),
        ("test-host", "command -v pkill", "dtach over SSH integration"),
        ("test-host", "command -v pgrep", "dtach over SSH integration"),
    ]


async def test_wait_until_reports_last_predicate_exception() -> None:
    def predicate() -> bool:
        msg = "final predicate failure"
        raise RuntimeError(msg)

    with pytest.raises(
        pytest.fail.Exception,
        match="timed out waiting for resource; last error: final predicate failure",
    ):
        await waiting.wait_until(predicate, description="resource", timeout=0.1)


def test_docker_client_closes_client_when_probe_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _ClosingDockerClient()
    monkeypatch.setattr(support, "probe_docker", _probe_skips)
    lifecycle = support.docker_client_lifecycle(lambda: client, "alpine:3.20", "docker")

    with pytest.raises(pytest.skip.Exception):
        next(lifecycle)

    assert client.closed


def test_ssh_docker_client_closes_client_when_probe_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _ClosingDockerClient()
    monkeypatch.setattr(support, "probe_docker", _probe_skips)
    lifecycle = support.docker_client_lifecycle(lambda: client, "alpine:3.20", "docker over SSH")

    with pytest.raises(pytest.skip.Exception):
        next(lifecycle)

    assert client.closed


def test_docker_client_lifecycle_preserves_probe_skip_when_close_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FailingCloseDockerClient()
    monkeypatch.setattr(support, "probe_docker", _probe_skips)
    lifecycle = support.docker_client_lifecycle(lambda: client, "alpine:3.20", "docker")

    with pytest.raises(pytest.skip.Exception, match="probe unavailable"):
        next(lifecycle)

    assert client.close_calls == 1


def _gateway_probe(monkeypatch: pytest.MonkeyPatch, listener: str) -> None:
    """Probe a host whose sshd opens the asked-for forward at `listener`."""
    result = subprocess.CompletedProcess(
        [],
        0,
        stdout=f"LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\nLISTEN 0 128 {listener}:40621 0.0.0.0:*\n",
        stderr="Allocated port 40621 for remote forward to 127.0.0.1:9\n",
    )
    monkeypatch.setattr(support.subprocess, "run", lambda *_args, **_kwargs: result)
    support.probe_gateway_ports("test-host", "172.17.0.1", "docker reverse forward")


def test_gateway_ports_probe_accepts_a_listener_on_the_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gateway_probe(monkeypatch, "172.17.0.1")


@pytest.mark.parametrize("listener", ["127.0.0.1", "0.0.0.0"])  # noqa: S104
def test_gateway_ports_probe_skips_when_sshd_listens_elsewhere(
    monkeypatch: pytest.MonkeyPatch, listener: str
) -> None:
    with pytest.raises(pytest.skip.Exception, match="GatewayPorts clientspecified"):
        _gateway_probe(monkeypatch, listener)
