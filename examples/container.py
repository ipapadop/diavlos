# SPDX-License-Identifier: Apache-2.0
"""Configure the container of a Docker session.

This example starts a local container with an environment, a directory, a user, and limits. It
needs a Docker daemon on this machine. Docker pulls the image if it isn't present.

`docs/sessions.md` describes each field of `ContainerOptions`.
"""

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

from diavlos import (
    ContainerOptions,
    Diavlos,
    DiavlosError,
    SessionFactory,
    SessionType,
    terminating,
)
from diavlos.transport import LocalTransport


async def main() -> None:
    """Create a configured container, inspect it from inside, and remove it."""
    parser = argparse.ArgumentParser(description="Configure a Docker session with Diavlos.")
    parser.add_argument("--image", default="alpine:3.20", help="Docker image, which must have sh")
    args = parser.parse_args()

    diavlos = Diavlos(LocalTransport(), SessionFactory())
    options = ContainerOptions(
        # `docker inspect` shows these values, so don't put a secret here.
        environment={"GREETING": "hello"},
        working_dir="/tmp",
        user="1000:1000",
        mem_limit="256m",
        cpus=1,
        # Any other argument of the Docker SDK goes in `extra`.
        extra={"pids_limit": 100},
    )

    try:
        print(f"--- Step 1: Creating a container from {args.image} ---")
        session = await diavlos.create_session(
            SessionType.DOCKER,
            image=args.image,
            options=options,
            # The shell of a container ignores SIGTERM, so a longer timeout only delays the removal.
            stop_timeout=0,
        )
        async with terminating(session):
            print("\n--- Step 2: Reading the configuration from inside ---")
            # On Docker, exec_cmd() runs a shell, but run_cmd() doesn't.
            result = await session.exec_cmd(
                'echo "$GREETING from $PWD as user $(id -u)" | tee greeting.txt', timeout=30
            )
            print(result.check().stdout.strip())

            print("\n--- Step 3: Copying a file out of the container ---")
            with tempfile.TemporaryDirectory() as directory:
                copy = Path(directory) / "greeting.txt"
                await session.sync_remote_to_local("/tmp/greeting.txt", copy)
                print(f"Copied: {copy.read_text(encoding='utf-8').strip()}")
        print("\n--- Step 4: Removed the container ---")
    except DiavlosError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
