# SPDX-License-Identifier: Apache-2.0
"""Run work in several sessions at the same time.

Each worker creates a local tmux session, runs one command in it, and terminates it. All workers
use one `Diavlos` object and one event loop.

If a worker fails, the task group cancels the others. Diavlos then releases a session that is
still being created, and the `finally` block of each worker releases a session that is ready.

`docs/concurrency.md` describes which work can overlap and what a cancellation does.
"""

import argparse
import asyncio
import tempfile
import time

from diavlos import Diavlos, SessionFactory, SessionType
from diavlos.transport import LocalTransport


async def work(diavlos: Diavlos, index: int, workspace: str) -> str:
    """Run one command in a session of its own.

    Args:
        diavlos: The entry point that all workers share.
        index: The number of the worker.
        workspace: The absolute path of a directory on the session host.

    Returns:
        The output of the command.
    """
    session = await diavlos.create_session(
        SessionType.TMUX, session_name=f"diavlos-parallel-{index}", workspace=workspace
    )
    try:
        result = await session.exec_cmd(f"sleep 2; echo result of worker {index}", timeout=60)
        return result.check().stdout.strip()
    finally:
        await session.terminate()


async def main() -> None:
    """Start the workers and print their results in order."""
    parser = argparse.ArgumentParser(description="Run several Diavlos sessions at once.")
    parser.add_argument("--workers", type=int, default=3, help="Number of sessions")
    args = parser.parse_args()

    diavlos = Diavlos(LocalTransport(), SessionFactory())
    print(f"--- Step 1: Running a 2-second command in each of {args.workers} sessions ---")
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as workspace:
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(work(diavlos, index, workspace))
                for index in range(1, args.workers + 1)
            ]

    print("\n--- Step 2: Reading the results ---")
    for task in tasks:
        print(task.result())
    print(f"All workers took {time.monotonic() - started:.1f} seconds")
    print(f"Sessions left in the registry: {len(diavlos.list_sessions(include_incomplete=True))}")


if __name__ == "__main__":
    asyncio.run(main())
