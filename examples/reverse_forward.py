# SPDX-License-Identifier: Apache-2.0
"""Reach a service of the caller from a session on another host.

A reverse forward makes a port of the caller available in the session. This example starts a small
service on the caller, and a command in a remote tmux session connects to it.

Caution: Diavlos adds no authentication. Every local user of the session host can connect to the
reverse forward. The service of this example only sends one fixed line.

`docs/forwards.md` describes reverse forwards, and the sshd configuration that Docker sessions need.
"""

import argparse
import asyncio
import shlex
import sys

from diavlos import (
    Diavlos,
    DiavlosError,
    ReverseForwardSpec,
    SessionFactory,
    SessionType,
    terminating,
)
from diavlos.transport import SSHTransport

CLIENT = """
import socket, sys
with socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=10) as connection:
    print(connection.makefile().read(), end="")
"""


async def answer(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Send one line to a client and close the connection.

    Args:
        writer: The connection to the client.
    """
    writer.write(b"hello from the caller\n")
    await writer.drain()
    writer.close()
    await writer.wait_closed()


async def main() -> None:
    """Start the service, connect to it from a session, and release both."""
    parser = argparse.ArgumentParser(description="Reach a port of this machine from a session.")
    parser.add_argument("host", help="SSH host string (e.g., user@host)")
    parser.add_argument("name", help="Name of the tmux session")
    parser.add_argument("workspace", help="Remote workspace directory")
    args = parser.parse_args()

    diavlos = Diavlos(SSHTransport(args.host), SessionFactory(), host=args.host)

    # Port 0 lets the system choose a free port.
    async with await asyncio.start_server(answer, "127.0.0.1", 0) as server:
        caller_port = server.sockets[0].getsockname()[1]
        try:
            print(f"--- Step 1: Creating a tmux session on {args.host} with a reverse forward ---")
            session = await diavlos.create_session(
                SessionType.TMUX,
                name=args.name,
                workspace=args.workspace,
                reverse_forwards=[ReverseForwardSpec(caller_port=caller_port)],
            )
            async with terminating(session):
                # The spec names no session_port, so the session host chose a free one.
                service = session.reverse_forwards[0]
                address = f"{service.session_host}:{service.session_port}"
                print(f"The session reaches port {caller_port} of the caller at {address}")

                print("\n--- Step 2: Connecting from the session ---")
                result = await session.run(
                    f"python3 -c {shlex.quote(CLIENT)} "
                    f"{service.session_host} {service.session_port}",
                    timeout=30,
                )
                print(f"The session received: {result.check().stdout.strip()}")
            print("\n--- Step 3: Terminated the session and its reverse forward ---")
        except DiavlosError as e:
            sys.exit(f"Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
