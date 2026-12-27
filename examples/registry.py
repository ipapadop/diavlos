# SPDX-License-Identifier: Apache-2.0
"""Save the registry, and find a session again from another program.

Run this example two times:

1. `start` creates a local tmux session, starts a job in it, and exits. The session and the job
   continue to run.
2. `resume` loads the registry, finds the session, waits for the job, and terminates the session.

If `start` stops before it is complete, `resume` releases what it left behind. Do not run the two
commands at the same time, because this registry file has no lock.

`docs/registry.md` describes the registry and recovery after a crash.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from diavlos import Diavlos, DiavlosError, SessionFactory, SessionRegistry, SessionType
from diavlos.transport import LocalTransport

COMMAND = 'for i in 1 2 3 4 5; do echo "step $i"; sleep 1; done'


def open_registry(path: Path) -> SessionRegistry:
    """Load a registry that writes each change to its file.

    Diavlos records each resource before it creates the resource. The record survives a crash only
    if it is on disk before the callback returns.

    Args:
        path: The registry file. It does not have to exist.

    Returns:
        The registry.
    """

    def save(data: dict[str, Any]) -> None:
        # The replacement is atomic, so a crash leaves the old file or the new one, never a part.
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)

    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    return SessionRegistry(data, on_change=save)


async def start(diavlos: Diavlos) -> None:
    """Create a session, start a job in it, and leave both running.

    Args:
        diavlos: The entry point that holds the saved registry.
    """
    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name="diavlos-registry",
        workspace="/tmp",
        # Diavlos stores this value with the record and never reads it.
        user_data={"task": "count to five"},
    )
    try:
        job = await session.start_job(COMMAND)
    except BaseException:
        await session.terminate()
        raise
    print(f"Session {session.handle_id} runs job {job.id}")
    print("Run this example again with 'resume' to get the result")


async def resume(diavlos: Diavlos) -> None:
    """Sweep the registry, then collect the jobs of each session that still runs.

    Args:
        diavlos: The entry point that holds the saved registry.
    """
    # The sweep releases the sessions whose tmux session is gone. `cleanup_incomplete` also
    # releases a session whose creation was interrupted. It is safe only if no other program is
    # creating a session with this registry.
    report = await diavlos.reconcile(cleanup_incomplete=True)
    print(f"Active: {len(report.active)}, released: {len(report.released)}")
    for handle_id, error in report.failed.items():
        print(f"Could not check or release {handle_id}: {error}")

    for handle_id in report.active:
        session = await diavlos.get_session(handle_id)
        if session is None:
            continue  # The session ended after the sweep.
        print(f"Session {handle_id}: {diavlos.registry.get_user_data(handle_id)}")
        try:
            for job in await session.list_jobs():
                result = await job.wait(timeout=60)
                print(f"Job {job.id} ended with exit code {result.exit_code}:")
                print(result.stdout, end="")
        finally:
            await session.terminate()
            print("Terminated the session")


async def main() -> None:
    """Run the step that the command line names."""
    parser = argparse.ArgumentParser(description="Find a Diavlos session from another program.")
    parser.add_argument("step", choices=["start", "resume"], help="Step to run")
    parser.add_argument(
        "--registry",
        type=Path,
        default=Path("/tmp/diavlos-example-registry.json"),
        help="Registry file",
    )
    args = parser.parse_args()

    try:
        diavlos = Diavlos(LocalTransport(), SessionFactory(), registry=open_registry(args.registry))
        await (start(diavlos) if args.step == "start" else resume(diavlos))
    except DiavlosError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
