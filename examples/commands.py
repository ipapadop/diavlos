# SPDX-License-Identifier: Apache-2.0
"""Run commands in a session and read their results.

This example uses a local tmux session and shows these calls:

- `exec_cmd()` waits for a command and returns its exit code and output.
- `run_cmd()` types a command into the shell of the session and does not wait for it.
- `capture_output()` returns the text that an attached terminal shows.

`docs/sessions.md` describes how these calls differ on each session type.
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
    SessionTimeoutError,
    SessionType,
)
from diavlos.transport import LocalTransport


async def run_commands(session: Session, workspace: str) -> None:
    """Run each kind of command in a session.

    Args:
        session: The session, whose shell starts in `workspace`.
        workspace: The absolute path of a directory on the session host.
    """
    print("\n--- Step 2: Typing a command and reading the terminal ---")
    # run_cmd() does not wait, so read the terminal until the result is there.
    print(await session.run_cmd("echo $((6 * 7))"))
    for _ in range(100):
        output = await session.capture_output()
        if "42" in output.splitlines():
            print(output.strip())
            break
        await asyncio.sleep(0.1)

    print("\n--- Step 3: Reading the result of a command ---")
    # A non-zero exit code is a result, not an error.
    result = await session.exec_cmd("echo to-stdout; echo to-stderr >&2; (exit 3)", timeout=30)
    print(f"Exit code {result.exit_code}, ok={result.ok}")
    print(f"stdout: {result.stdout.strip()}, stderr: {result.stderr.strip()}")

    print("\n--- Step 4: Raising an error for a failed command ---")
    try:
        (await session.exec_cmd("ls no-such-file", timeout=30)).check()
    except SessionExecutionError as e:
        print(f"check() raised: {e}")

    print("\n--- Step 5: Setting a directory and variables for one command ---")
    result = await session.exec_cmd(
        'echo "$GREETING from $PWD"', cwd="/", env={"GREETING": "hello"}, timeout=30
    )
    print(result.stdout.strip())

    print("\n--- Step 6: Keeping state between commands ---")
    # A tmux or dtach session has one shell, so a variable stays set. In a Docker session, each
    # command gets a shell of its own.
    await session.exec_cmd("color=blue", timeout=30)
    result = await session.exec_cmd('echo "$color in $PWD"', timeout=30)
    print(f"{result.stdout.strip()} (workspace: {workspace})")

    print("\n--- Step 7: Limiting the wait for a command ---")
    try:
        await session.exec_cmd("sleep 3", timeout=1)
    except SessionTimeoutError:
        # Only the wait ended. The command still runs, and the next one waits for it. To get the
        # result of a long command later, start a job. See jobs.py.
        print("The command did not end in 1 second, and is still running")


async def main() -> None:
    """Create a local tmux session, run commands in it, and terminate it."""
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    with tempfile.TemporaryDirectory() as workspace:
        try:
            print("--- Step 1: Creating a local tmux session ---")
            session = await diavlos.create_session(
                SessionType.TMUX, session_name="diavlos-commands", workspace=workspace
            )
            try:
                await run_commands(session, workspace)
            finally:
                await session.terminate()
                print("\n--- Step 8: Terminated the session ---")
        except DiavlosError as e:
            sys.exit(f"Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
