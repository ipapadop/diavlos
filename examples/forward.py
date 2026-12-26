# SPDX-License-Identifier: Apache-2.0
"""Reach a server in a session from the caller.

A forward makes a port of the session available on the caller. This example starts an HTTP server in
a remote tmux session, and sends several requests through one forward at the same time.
`reverse_forward.py` shows the opposite direction.

Caution: Diavlos adds no authentication. While the example runs, every local user of the caller can
read the files of the workspace through the forward.

`docs/forwards.md` describes forwards.
"""

import argparse
import asyncio
import http.client
import shlex
import time

from diavlos import Diavlos, ForwardSpec, SessionFactory, SessionType
from diavlos.transport import SSHTransport


def fetch(port: int) -> int:
    """Request `/` from a local port over a new connection.

    Args:
        port: The local port to connect to.

    Returns:
        The size of the response body, in bytes.

    Raises:
        OSError: If the connection fails or a socket operation takes more than 5 seconds.
    """
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", "/")
        return len(connection.getresponse().read())
    finally:
        connection.close()


async def wait_for(port: int, timeout: float = 15.0) -> None:
    """Retry a local port until it answers.

    `run_cmd()` on a tmux session sends the command and doesn't wait for it, so the server
    might not be ready at once.

    Args:
        port: The local port to connect to.
        timeout: The time to keep retrying, in seconds.

    Raises:
        OSError: If the port still doesn't answer after `timeout` seconds.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            await asyncio.to_thread(fetch, port)
        except OSError:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.5)
        else:
            return


async def main() -> None:
    """Reach a server inside a tmux session through one port forward."""
    parser = argparse.ArgumentParser(description="Forward a session port with Diavlos.")
    parser.add_argument("host", help="SSH host string (e.g., user@host)")
    parser.add_argument("session_name", help="Name of the tmux session")
    parser.add_argument("workspace", help="Remote workspace directory the server lists")
    parser.add_argument("--remote-port", type=int, default=8000, help="Port inside the session")
    parser.add_argument(
        "--connections", type=int, default=5, help="Requests to send through the forward at once"
    )
    args = parser.parse_args()

    transport = SSHTransport(args.host)
    diavlos = Diavlos(transport, SessionFactory(), host=args.host)

    print(f"--- Step 1: Creating tmux session on {args.host} with a forward ---")
    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name=args.session_name,
        workspace=args.workspace,
        forwards=[ForwardSpec(remote_port=args.remote_port)],
    )
    try:
        local_port = session.forwards[0].local_port
        print(f"Remote port {args.remote_port} is reachable on local port {local_port}")

        print(f"\n--- Step 2: Starting an HTTP server on port {args.remote_port} ---")
        await session.run_cmd(
            f"python3 -m http.server {args.remote_port} --bind 127.0.0.1 "
            f"--directory {shlex.quote(args.workspace)}"
        )
        await wait_for(local_port)

        print(f"\n--- Step 3: Sending {args.connections} requests through the forward at once ---")
        # Each request is its own TCP connection; one forward carries all of them.
        sizes = await asyncio.gather(
            *(asyncio.to_thread(fetch, local_port) for _ in range(args.connections))
        )
        for index, size in enumerate(sizes, start=1):
            print(f"Connection {index}: {size} bytes")
    finally:
        await session.terminate()
        print("\n--- Step 4: Terminated the session and its forward ---")


if __name__ == "__main__":
    asyncio.run(main())
