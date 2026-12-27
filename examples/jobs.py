# SPDX-License-Identifier: Apache-2.0
"""Run commands in the background of a session as durable jobs.

A job keeps its output and its exit code in the session, so it does not need the program that
started it. This example uses a local tmux session and starts, streams, cancels, and removes jobs
in one program. `registry.py` finds a job again from a second program.

`docs/sessions.md` describes jobs and their limits.
"""

import asyncio
import sys
import tempfile

from diavlos import (
    Diavlos,
    DiavlosError,
    Session,
    SessionExecutionError,
    SessionFactory,
    SessionType,
)
from diavlos.transport import LocalTransport

COUNT = 'for i in 1 2 3; do echo "step $i of $NAME"; sleep 1; done; echo done >&2; exit 4'


async def run_jobs(session: Session) -> None:
    """Start two jobs, follow one, and cancel the other.

    Args:
        session: The session to run the jobs in.
    """
    print("\n--- Step 2: Starting two jobs ---")
    counter = await session.start_job(COUNT, env={"NAME": "the count"})
    sleeper = await session.start_job("echo waiting; sleep 600")
    # The ID and the handle of the session are all that another program needs.
    print(f"Started {counter.id} and {sleeper.id}")

    print("\n--- Step 3: Using the session while the jobs run ---")
    result = await session.exec_cmd("echo the shell is free", timeout=30)
    print(result.stdout.strip())

    print("\n--- Step 4: Streaming the output of the first job ---")
    async for part in counter.stream():
        for line in part.text.splitlines():
            print(f"[{part.stream}] {line}")

    print("\n--- Step 5: Reading the result of the first job ---")
    # A job keeps its output, so wait() returns all of it after stream() has read it.
    result = await counter.wait(timeout=30)
    print(f"Exit code {result.exit_code}, {len(result.stdout.splitlines())} lines on stdout")

    print("\n--- Step 6: Cancelling the second job ---")
    await sleeper.cancel()
    try:
        await sleeper.wait(timeout=30)
    except SessionExecutionError as e:
        print(f"wait() raised: {e}")

    print("\n--- Step 7: Listing and removing the jobs ---")
    for job in await session.list_jobs():
        print(f"{job.id}: {await job.status()}")
        await job.remove()
    print(f"Jobs left: {len(await session.list_jobs())}")


async def main() -> None:
    """Create a local tmux session, run jobs in it, and terminate it."""
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    with tempfile.TemporaryDirectory() as workspace:
        try:
            print("--- Step 1: Creating a local tmux session ---")
            session = await diavlos.create_session(
                SessionType.TMUX, session_name="diavlos-jobs", workspace=workspace
            )
            try:
                await run_jobs(session)
            finally:
                # This call also ends each job that still runs, and deletes the output of all jobs.
                await session.terminate()
                print("\n--- Step 8: Terminated the session ---")
        except DiavlosError as e:
            sys.exit(f"Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
