# SPDX-License-Identifier: Apache-2.0
import asyncio
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import docker
import pytest

from diavlos.command import CommandResult
from diavlos.exceptions import (
    DiavlosError,
    MountConfigurationError,
    SessionExecutionError,
    SessionTimeoutError,
)
from diavlos.mount import MountHealth, MountSpec, ResolvedMount, SSHFSConfig
from diavlos.mount.sshfs import SSHFSProvider
from diavlos.session import Session
from diavlos.transport import Transport
from tests.waiting import wait_until


def add_finalizer(
    request: pytest.FixtureRequest, finalizer: Callable[[], Awaitable[object]]
) -> None:
    """Await a coroutine function after the test; `request.addfinalizer` would only call it."""
    # The fixture is autouse, so it is set up already and looking it up starts no event loop.
    request.getfixturevalue("await_finalizers").append(finalizer)


async def run_cli(
    registry: Path, *arguments: str, input_data: bytes | None = None
) -> tuple[int | None, str, str]:
    """Run `diavlos-cli` as a process of its own, and return its status, stdout, and stderr."""
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "diavlos.cli", "--registry", str(registry)),
        *arguments,
        stdin=asyncio.subprocess.PIPE if input_data is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await process.communicate(input_data)
    return process.returncode, out.decode(), err.decode()


def connection_options(config: SSHFSConfig) -> list[str]:
    """Return the options that give `diavlos-cli` or an example the connection of a mount."""
    options = ["--source-port", str(config.port)]
    if config.identity_file is not None:
        options += ["--identity-file", config.identity_file]
    if config.known_hosts_file is not None:
        options += ["--known-hosts-file", config.known_hosts_file]
    return options


async def check_interrupted(waiting: asyncio.Task[CommandResult]) -> None:
    """Check that the call for an interrupted command ends, and doesn't report success."""
    # Some shells still run the end of the line, which reports that the command failed.
    (outcome,) = await asyncio.wait_for(asyncio.gather(waiting, return_exceptions=True), 10)
    dropped = isinstance(outcome, SessionExecutionError) and "interrupted" in str(outcome)
    assert dropped or (isinstance(outcome, CommandResult) and not outcome.ok), outcome


async def check_interrupt(
    session: Session, workspace: str, *, unwinds: bool = True, stops_lists: bool = True
) -> None:
    """Check that `interrupt()` stops only the command that keeps a shell busy.

    `unwinds` is whether the shell can also leave the callers of the function that it is in.
    `stops_lists` is whether the shell itself, not only a subshell, leaves out the rest of a list.
    """
    after, begun, finish = (f"{workspace}/{name}" for name in ("after", "begun", "finish"))
    job = await session.start_job(f"until [ -e {finish} ]; do sleep 0.1; done; echo survived")
    # With a directory of its own, the command runs in a subshell.
    for scope in ({}, {"cwd": "/tmp"}) if stops_lists else ({"cwd": "/tmp"},):
        with pytest.raises(SessionTimeoutError) as raised:
            await session.exec_cmd(
                f"echo out; echo err >&2; sleep 60; echo x > {after}", timeout=1, **scope
            )
        assert (raised.value.stdout, raised.value.stderr) == ("out\n", "err\n")

        await session.interrupt()

        free = await session.exec_cmd(f"test ! -e {after} && echo free", timeout=10)
        assert free.stdout == "free\n"

    nested = f"f() {{ sleep 60; echo x > {after}; }}\nwhile :; do f; echo x > {after}; done"
    for command in (nested, f"{nested}\necho x > {after}") if unwinds else ():
        with pytest.raises(SessionTimeoutError):
            await session.exec_cmd(command, timeout=1)
        await session.interrupt()
        # Two lines, because the first must not be skipped along with the interrupted command.
        free = await session.exec_cmd(f"test ! -e {after} &&\necho free\necho on", timeout=10)
        assert free.stdout == "free\non\n"

    waiting = asyncio.create_task(session.exec_cmd(f"touch {begun}; sleep 60"))
    begun_check = f"test -e {begun} && echo yes || :"

    async def has_begun() -> bool:
        return await session.transport.run(begun_check) == "yes\n"

    await wait_until(has_begun, description="the command to begin")
    await session.interrupt()
    await check_interrupted(waiting)

    await session.interrupt()  # An idle shell survives it.
    await session.exec_cmd(f"touch {finish}", timeout=10)
    assert (await job.wait(timeout=20)).stdout == "survived\n"

    with suppress(SessionTimeoutError):
        await session.exec_cmd("trap '' INT; sleep 5", timeout=0.5)
    with pytest.raises(SessionTimeoutError, match="still busy"):
        await session.interrupt(timeout=1)


async def make_directory(
    request: pytest.FixtureRequest, transport: Transport, name: str = "diavlos-integration"
) -> str:
    """Make a private directory on the host, which is removed after the test."""
    path = f"/tmp/{name}-{uuid.uuid4().hex}"
    await transport.run(f"mkdir -m 700 -- {shlex.quote(path)}")

    async def remove() -> None:
        with suppress(Exception):
            await transport.run(f"rm -rf -- {shlex.quote(path)}")

    add_finalizer(request, remove)
    return path


def tmux_names(request: pytest.FixtureRequest, transport: Transport) -> tuple[str, str]:
    """Return a new session name and workspace, which are removed after the test."""
    token = uuid.uuid4().hex
    session_name = f"diavlos-{token}"
    workspace = f"/tmp/diavlos-integration-{token}"

    async def cleanup() -> None:
        with suppress(Exception):
            await transport.run(f"tmux kill-session -t ={session_name}")
        with suppress(Exception):
            await transport.run(f"rm -rf -- {workspace}")

    add_finalizer(request, cleanup)
    return session_name, workspace


def free_port() -> int:
    """Return a port nothing is listening on right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def probe_ssh_command(host: str, command: str, capability: str) -> None:
    try:
        probe = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                host,
                command,
            ],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        pytest.skip(f"{capability} unavailable: SSH probe timed out after 10 seconds")
    except OSError as exc:
        pytest.skip(f"{capability} unavailable: could not start SSH probe: {exc}")
    if probe.returncode != 0:
        reason = probe.stderr.strip() or f"ssh exited {probe.returncode}"
        pytest.skip(f"{capability} unavailable: {reason}")


def probe_ssh(host: str) -> None:
    probe_ssh_command(host, "true", "ssh integration")


def probe_gateway_ports(host: str, gateway: str, capability: str) -> None:
    """Skip unless sshd opens a remote forward on the address asked for, and only there."""
    command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ControlPath=none"]
    command += ["-o", "ExitOnForwardFailure=yes", "-R", f"{gateway}:0:127.0.0.1:9"]
    try:
        probe = subprocess.run(
            [*command, host, "ss -ltnH"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        pytest.skip(f"{capability} unavailable: SSH probe timed out after 10 seconds")
    allocated = re.search(r"Allocated port (\d+) for remote forward", probe.stderr)
    if probe.returncode != 0 or allocated is None:
        reason = probe.stderr.strip() or f"ssh exited {probe.returncode}"
        pytest.skip(f"{capability} unavailable: {reason}")
    port = allocated.group(1)
    listeners = {line.split()[3] for line in probe.stdout.splitlines()}
    if {address for address in listeners if address.endswith(f":{port}")} != {f"{gateway}:{port}"}:
        pytest.skip(f"{capability} unavailable: sshd lacks `GatewayPorts clientspecified`")


def runs_in_virtual_machine(client: docker.DockerClient, host: str) -> bool:
    """Return whether Docker runs containers on another kernel than that of its host."""
    command = ["ssh", "-o", "BatchMode=yes", host, "uname -r"]
    done = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10)
    return client.version()["KernelVersion"] not in done.stdout.splitlines()


def close_master(control_path: str, host: str) -> None:
    """Stop a tunnel's SSH master behind the session's back."""
    subprocess.run(
        ["ssh", "-S", control_path, "-O", "exit", host],
        check=False,
        capture_output=True,
        timeout=10,
    )


def require_command(host: str, command: str, capability: str) -> None:
    probe_ssh_command(
        host,
        f"command -v {shlex.quote(command)}",
        f"{capability} integration",
    )


def require_commands(host: str, commands: Sequence[str], capability: str) -> None:
    for command in commands:
        require_command(host, command, capability)


def require_local_commands(commands: Sequence[str], capability: str) -> None:
    for command in commands:
        if shutil.which(command) is None:
            pytest.skip(f"{capability} unavailable: {command} executable not found")


def probe_docker(client: docker.DockerClient, image: str, capability: str) -> None:
    try:
        client.ping()
        client.images.get(image)
    except docker.errors.ImageNotFound:
        pytest.skip(f"{capability} unavailable: image {image!r} is not pre-pulled")
    except docker.errors.DockerException as exc:
        pytest.skip(f"{capability} unavailable: {exc}")


def docker_client_lifecycle(
    client_factory: Callable[[], docker.DockerClient], image: str, capability: str
) -> Iterator[docker.DockerClient]:
    try:
        client = client_factory()
    except docker.errors.DockerException as exc:
        pytest.skip(f"{capability} unavailable: {exc}")
    try:
        probe_docker(client, image, capability)
        yield client
    finally:
        with suppress(Exception):
            client.close()


def sshfs_config(capability: str) -> SSHFSConfig:
    """Build SSHFS configuration from the environment, skipping when unset."""
    source_host = os.environ.get("DIAVLOS_TEST_SSHFS_SOURCE_HOST")
    if not source_host:
        pytest.skip(f"{capability} unavailable: DIAVLOS_TEST_SSHFS_SOURCE_HOST is not set")
    # Without it, as with FUSE-T, every user can read a mount, and Diavlos wants that accepted.
    has_fusermount = any(map(shutil.which, ("fusermount3", "fusermount")))
    try:
        return SSHFSConfig(
            source_host=source_host,
            port=int(os.environ.get("DIAVLOS_TEST_SSHFS_PORT", "22")),
            identity_file=os.environ.get("DIAVLOS_TEST_SSHFS_IDENTITY_FILE"),
            known_hosts_file=os.environ.get("DIAVLOS_TEST_SSHFS_KNOWN_HOSTS_FILE"),
            options=() if has_fusermount else ("allow_other",),
        )
    except (MountConfigurationError, ValueError) as exc:
        pytest.skip(f"{capability} unavailable: invalid SSHFS environment: {exc}")


def sshfs_source_path(capability: str) -> str:
    """Return the caller directory to mount, skipping when unset."""
    source_path = os.environ.get("DIAVLOS_TEST_SSHFS_SOURCE_PATH")
    if not source_path:
        pytest.skip(f"{capability} unavailable: DIAVLOS_TEST_SSHFS_SOURCE_PATH is not set")
    return source_path


_SSHFS_PROBES: dict[tuple[str, ...], str | None] = {}


async def probe_sshfs(
    transport: Transport,
    config: SSHFSConfig,
    source_path: str,
    capability: str,
) -> None:
    """Mount and unmount once, skipping unless the destination can really mount.

    The outcome is cached: the probe is a host-level invariant, and repeating a real
    mount cycle for every test costs seconds each time.
    """
    cache_key = (config.source_host, str(config.port), *config.options, source_path)
    if cache_key in _SSHFS_PROBES:
        failure = _SSHFS_PROBES[cache_key]
        if failure is not None:
            pytest.skip(f"{capability} unavailable: {failure}")
        return
    await _probe_sshfs_once(transport, config, source_path, capability, cache_key)


async def _probe_sshfs_once(
    transport: Transport,
    config: SSHFSConfig,
    source_path: str,
    capability: str,
    cache_key: tuple[str, ...],
) -> None:
    """Run one real mount and unmount, recording the outcome for later calls."""
    provider = SSHFSProvider(transport, config)
    probe_path = f"/tmp/diavlos-sshfs-probe-{uuid.uuid4().hex}"
    mount = ResolvedMount(MountSpec(source_path, probe_path), probe_path)
    failure: str | None = None
    try:
        await provider.check_capabilities()
        await transport.run(f"mkdir -m 0700 -- {shlex.quote(probe_path)}")
        try:
            await provider.mount(mount)
            await provider.unmount(probe_path, mount.tag)
        finally:
            with suppress(Exception):
                await transport.run(f"rmdir -- {shlex.quote(probe_path)}")
    except DiavlosError as exc:
        failure = str(exc)
    _SSHFS_PROBES[cache_key] = failure
    if failure is not None:
        pytest.skip(f"{capability} unavailable: {failure}")


async def probe_sshfs_root_visible(
    transport: Transport,
    config: SSHFSConfig,
    source_path: str,
    capability: str,
) -> SSHFSConfig:
    """Return configuration whose mounts root can traverse, skipping when impossible.

    Docker binds are created by a daemon running as root, which cannot enter a FUSE mount
    made by another user unless it was mounted with allow_root.
    """
    root_visible = replace(config, options=(*config.options, "allow_root"))
    await probe_sshfs(transport, root_visible, source_path, f"{capability} (allow_root)")
    return root_visible


async def unmount(
    transport: Transport,
    config: SSHFSConfig,
    mount_path: str,
    tag: str | None = None,
) -> None:
    """Unmount a path through the provider, which handles the fusermount fallback."""
    if tag is None:
        sources = (
            await transport.run(f"{SSHFSProvider(transport)._source_query(mount_path)} || true")
        ).splitlines()
        if not sources:
            return
        tag = sources[0]
    await SSHFSProvider(transport, config).unmount(mount_path, tag)


async def mount_is_present(transport: Transport, mount_path: str) -> bool:
    """Return whether the destination still lists a mount at a path."""
    return await SSHFSProvider(transport).health(mount_path) is not MountHealth.ABSENT


def http_server(port: int) -> str:
    """Render serving the current directory over HTTP, with a thread for each connection.

    `python3 -m http.server` first looks up the name of its address, which can take longer on macOS
    than a test waits.
    """
    script = (
        "import http.server as h, socketserver as s; "
        "s.ThreadingTCPServer.allow_reuse_address = True; "
        f's.ThreadingTCPServer(("127.0.0.1", {port}), h.SimpleHTTPRequestHandler).serve_forever()'
    )
    return f"python3 -c {shlex.quote(script)}"


def fetch(port: int) -> str:
    """Read one HTTP response from a local port, raising if nothing answers."""
    with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
        client.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
        chunks = []
        while chunk := client.recv(4096):
            chunks.append(chunk)
    return b"".join(chunks).decode(errors="replace")


def reachable(port: int) -> bool:
    """Whether anything answers on a local port."""
    try:
        fetch(port)
    except OSError:
        return False
    return True
