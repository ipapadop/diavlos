# SPDX-License-Identifier: MIT
import asyncio
import sys
import threading
from collections.abc import Awaitable, Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Self

import pytest

from diavlos.command import CommandResult
from examples import forward as example_forward
from examples import interactive as example_interactive


class _FakeSession:
    handle_id = "example-handle"

    def __init__(self, host: str | None) -> None:
        self.host = host

    async def exec_cmd(self, command: str, *, timeout: float) -> CommandResult:
        return CommandResult(command, 0, "", "")

    async def interactive_shell(self) -> None:
        pass

    async def terminate(self) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        pass


class _FakeDiavlos:
    def __init__(
        self,
        transport: object,
        factory: object,
        registry: dict[str, str | None] | None = None,
        host: str | None = None,
    ) -> None:
        self.host = host
        self.registry = registry if registry is not None else {}

    async def create_session(self, session_type: object, **kwargs: object) -> _FakeSession:
        session = _FakeSession(self.host)
        self.registry[session.handle_id] = session.host
        return session

    async def get_session(self, handle_id: str) -> _FakeSession | None:
        if handle_id not in self.registry:
            return None
        return _FakeSession(self.registry[handle_id])


def test_readme_lists_each_example() -> None:
    directory = Path(example_interactive.__file__).parent
    readme = (directory / "README.md").read_text(encoding="utf-8")
    examples = sorted(path.name for path in directory.glob("*.py"))

    assert [name for name in examples if f"]({name})" not in readme] == []


def _run_interactive(monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> None:
    monkeypatch.setattr(example_interactive, "Diavlos", _FakeDiavlos)
    monkeypatch.setattr(sys, "argv", ["interactive", *arguments])
    asyncio.run(example_interactive.main())


@pytest.mark.parametrize("session_type", ["docker", "dtach", "tmux"])
@pytest.mark.parametrize(
    ("host_arguments", "expected_host"),
    [([], "this machine"), (["--host", "remote"], "remote")],
)
def test_interactive_example_reuses_registry_for_reconnect(
    monkeypatch, capsys, session_type: str, host_arguments: list[str], expected_host: str
) -> None:
    """The example passes its registry to the second Diavlos entry point."""
    _run_interactive(monkeypatch, ["--type", session_type, *host_arguments])

    assert f"Found the session on {expected_host}" in capsys.readouterr().out


@pytest.mark.parametrize("failure", [None, "shell", "ready", "termination"])
def test_interactive_example_terminates_its_session(monkeypatch, failure: str | None) -> None:
    """The example terminates the session it created, even when a step fails."""
    terminated: list[str] = []

    async def terminate(self: _FakeSession) -> None:
        terminated.append(self.handle_id)

    monkeypatch.setattr(_FakeSession, "terminate", terminate)
    if failure == "shell":
        monkeypatch.setattr(_FakeSession, "interactive_shell", _raise(RuntimeError("shell failed")))
    elif failure is not None:

        def print_status(message: str) -> None:
            if (failure == "ready" and message.startswith("Session ready")) or (
                failure == "termination" and "terminat" in message.lower()
            ):
                raise BrokenPipeError

        monkeypatch.setattr(example_interactive, "print", print_status, raising=False)

    if failure == "shell":
        with pytest.raises(RuntimeError, match="shell failed"):
            _run_interactive(monkeypatch, [])
    elif failure is not None:
        with pytest.raises(BrokenPipeError):
            _run_interactive(monkeypatch, [])
    else:
        _run_interactive(monkeypatch, [])

    assert terminated == ["example-handle"]


def _raise(error: Exception) -> Callable[[object], Awaitable[None]]:
    async def interactive_shell(_self: object) -> None:
        raise error

    return interactive_shell


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"served")

    def log_message(self, *args: object) -> None:
        pass


@pytest.mark.parametrize("failure", [None, "ready", "termination"])
def test_forward_example_sends_concurrent_requests_through_one_forward(
    monkeypatch, capsys, failure: str | None
) -> None:
    """The forward example reaches the server through the forward's local port."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    terminated = []

    class _ForwardSession:
        forwards = (SimpleNamespace(local_port=server.server_address[1]),)

        async def run_cmd(self, command: str) -> str:
            return f"ran: {command}"

        async def terminate(self) -> None:
            terminated.append(True)

    class _ForwardDiavlos:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def create_session(self, session_type: object, **kwargs: object) -> _ForwardSession:
            return _ForwardSession()

    monkeypatch.setattr(example_forward, "Diavlos", _ForwardDiavlos)
    monkeypatch.setattr(example_forward, "SessionFactory", object)
    monkeypatch.setattr(example_forward, "SSHTransport", lambda *_args: object())
    if failure is not None:

        def print_status(message: str) -> None:
            if (failure == "ready" and "reachable" in message) or (
                failure == "termination" and "terminat" in message.lower()
            ):
                raise BrokenPipeError
            print(message)

        monkeypatch.setattr(example_forward, "print", print_status, raising=False)
    monkeypatch.setattr(
        sys, "argv", [example_forward.__file__, "remote", "example", "/tmp", "--connections", "3"]
    )

    try:
        if failure is None:
            asyncio.run(example_forward.main())
        else:
            with pytest.raises(BrokenPipeError):
                asyncio.run(example_forward.main())
    finally:
        server.shutdown()
        server.server_close()

    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if line.endswith(": 6 bytes")] == (
        []
        if failure == "ready"
        else [
            "Connection 1: 6 bytes",
            "Connection 2: 6 bytes",
            "Connection 3: 6 bytes",
        ]
    )
    assert terminated == [True]
