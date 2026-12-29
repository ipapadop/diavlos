# SPDX-License-Identifier: Apache-2.0
"""Mount directories of the caller in a session on another host.

This example declares one mount when it creates the session, and adds another one while the session
runs. The session host connects back to the caller over SSH to make each mount. It needs `sshfs`, a
key that the caller accepts, and the host key of the caller.

`docs/sshfs-mounts.md` lists the requirements and tells you how to restrict the key.
"""

import argparse
import asyncio
import shlex
import sys
import tempfile
import uuid
from pathlib import Path

from diavlos import (
    Diavlos,
    DiavlosError,
    MountAccess,
    MountSpec,
    Session,
    SessionFactory,
    SessionType,
    SSHFSConfig,
)
from diavlos.transport import SSHTransport


async def use_mounts(session: Session, declared: MountSpec, added: MountSpec) -> None:
    """Read through a declared mount, then add another mount and remove it.

    Args:
        session: The session, which must be a tmux or dtach session.
        declared: The read-only mount that the session was created with.
        added: The mount to add.
    """
    print("\n--- Step 2: Using the read-only mount ---")
    target = shlex.quote(declared.target_path)
    result = await session.exec_cmd(f"cat {target}/note.txt", timeout=30)
    print(f"Read: {result.check().stdout.strip()}")
    result = await session.exec_cmd(f"touch {target}/new.txt", timeout=30)
    print(f"Write refused: {not result.ok}")

    print("\n--- Step 3: Adding a read-write mount ---")
    # The session makes each later mount with the configuration of the first one.
    await session.add_mounts([added])
    for mount in session.mounts:
        print(f"{mount.spec.source_path} is at {mount.spec.target_path} ({mount.spec.access})")
    target = shlex.quote(added.target_path)
    (await session.exec_cmd(f"echo from the session > {target}/reply.txt", timeout=30)).check()
    reply = Path(added.source_path) / "reply.txt"
    print(f"The caller received: {reply.read_text(encoding='utf-8').strip()}")

    print("\n--- Step 4: Removing the added mount ---")
    # Diavlos also removes the target directory, because it made that directory.
    await session.remove_mount(added.target_path)
    print(f"Mounts left: {len(session.mounts)}")


async def main() -> None:
    """Create a remote tmux session with a mount, add another mount, and release both."""
    parser = argparse.ArgumentParser(description="Mount directories of this machine in a session.")
    parser.add_argument("host", help="SSH host string (e.g., user@host)")
    parser.add_argument("session_name", help="Name of the tmux session")
    parser.add_argument("workspace", help="Remote workspace directory, as an absolute path")
    parser.add_argument(
        "source_host", help="user@host that the session host uses to reach this machine over SSH"
    )
    parser.add_argument("--source-port", type=int, default=22, help="SSH port of this machine")
    parser.add_argument(
        "--identity-file", help="Absolute path on the session host of the key for this machine"
    )
    parser.add_argument(
        "--known-hosts-file", help="Absolute path on the session host of this machine's host key"
    )
    parser.add_argument(
        "--allow-other",
        action="store_true",
        help="Let every user of the session host use the mounts, which a macOS host needs",
    )
    args = parser.parse_args()

    diavlos = Diavlos(SSHTransport(args.host), SessionFactory(), host=args.host)

    with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as shared:
        (Path(source) / "note.txt").write_text("a file of the caller\n", encoding="utf-8")
        try:
            config = SSHFSConfig(
                source_host=args.source_host,
                port=args.source_port,
                identity_file=args.identity_file,
                known_hosts_file=args.known_hosts_file,
                options=("allow_other",) if args.allow_other else (),
            )
            # Each target must be absent or an empty directory, so give it a unique name.
            target = f"{args.workspace.rstrip('/')}/diavlos-mount-{uuid.uuid4().hex}"
            # Read-only is the default access.
            declared = MountSpec(source, f"{target}-source")
            added = MountSpec(shared, f"{target}-shared", access=MountAccess.READ_WRITE)
            print(f"--- Step 1: Creating a tmux session on {args.host} with a mount ---")
            session = await diavlos.create_session(
                SessionType.TMUX,
                session_name=args.session_name,
                workspace=args.workspace,
                mounts=[declared],
                mount_config=config,
            )
            try:
                await use_mounts(session, declared, added)
            finally:
                # This call also releases each mount that is still there.
                await session.terminate()
                print("\n--- Step 5: Terminated the session and its mount ---")
        except DiavlosError as e:
            sys.exit(f"Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
