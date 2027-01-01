# SPDX-License-Identifier: Apache-2.0
r"""Open an interactive shell in a session of any type, on this machine or another host.

Only the arguments of `create_session()` depend on the session type, and only the transport depends
on the host. The other calls are the same for each combination.

This example needs a terminal. Leave its shell to continue: press `Ctrl-b` and then `d` in tmux,
`Ctrl-a` and then `d` in screen, or `Ctrl-\` in dtach. In Docker, run `exit`.

For Docker on another host, the Docker SDK needs `paramiko`. Install it with the `docker-ssh` extra,
or run `uv sync` in a checkout of this repository.

`docs/sessions.md` describes the session types, and `docs/transports.md` describes SSH.
"""

import argparse
import asyncio
import sys

from diavlos import Diavlos, DiavlosError, Session, SessionFactory, SessionType
from diavlos.transport import LocalTransport, SSHTransport


async def create_session(diavlos: Diavlos, args: argparse.Namespace) -> Session:
    """Create a session of the type selected on the command line.

    Args:
        diavlos: The entry point that creates the session.
        args: The parsed command-line arguments.

    Returns:
        The new session.
    """
    stype = SessionType(args.type)
    match stype:
        case SessionType.DOCKER:
            return await diavlos.create_session(stype, image=args.image)
        case SessionType.TMUX | SessionType.SCREEN:
            return await diavlos.create_session(
                stype, session_name=args.session, workspace=args.workspace
            )
        case SessionType.DTACH:
            return await diavlos.create_session(stype, workspace=args.workspace)


async def main() -> None:
    """Create a session, open its shell, and find the session again."""
    parser = argparse.ArgumentParser(description="Open a shell in a Diavlos session.")
    parser.add_argument(
        "--type",
        choices=["docker", "tmux", "screen", "dtach"],
        default="tmux",
        help="Session type",
    )
    parser.add_argument("--host", help="SSH host string (e.g., user@host); default: this machine")
    parser.add_argument("--image", default="python:3.13", help="Docker image")
    parser.add_argument(
        "--session", default="diavlos-interactive", help="Name of the tmux or screen session"
    )
    parser.add_argument(
        "--workspace",
        default="/tmp",
        help="Absolute path of a directory on the session host, for tmux, screen, and dtach",
    )
    args = parser.parse_args()

    # Step 4 uses this transport and factory again.
    transport = LocalTransport() if args.host is None else SSHTransport(args.host)
    factory = SessionFactory()
    diavlos = Diavlos(transport, factory, host=args.host)
    host_label = args.host or "this machine"

    try:
        print(f"--- Step 1: Creating a {args.type} session on {host_label} ---")
        session = await create_session(diavlos, args)
        try:
            print(f"Session ready. Handle: {session.handle_id}")

            print("\n--- Step 2: Running a command ---")
            result = await session.exec_cmd("ls -la", timeout=30)
            print(result.check().stdout)

            print("\n--- Step 3: Opening the interactive shell ---")
            await session.interactive_shell()

            print(f"\n--- Step 4: Finding session {session.handle_id} again ---")
            # A new entry point needs only the registry. registry.py saves it to a file.
            new_diavlos = Diavlos(transport, factory, registry=diavlos.registry, host=args.host)
            found = await new_diavlos.get_session(session.handle_id)
            if found is None:
                print("The session ended with its shell")
            else:
                with found:  # Closes the connections of this object, not the session.
                    print(f"Found the session on {found.host or 'this machine'}")
        finally:
            await session.terminate()
            print("\n--- Step 5: Terminated the session ---")
    except DiavlosError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
