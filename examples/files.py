# SPDX-License-Identifier: Apache-2.0
"""Copy files into and out of a session, one by one and from a manifest.

This example uses a local tmux session, so both sides of each copy are on this machine. The calls
are the same for a session on another host and for a Docker session.

`docs/sessions.md` describes file copies and the format of a manifest.
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from diavlos import (
    BatchSyncError,
    Diavlos,
    DiavlosError,
    Session,
    SessionFactory,
    SessionType,
    terminating,
)
from diavlos.transport import LocalTransport


def write_inputs(caller: Path, workspace: str) -> None:
    """Write the files to copy, and two manifests that list files.

    Args:
        caller: The directory on the caller.
        workspace: The absolute path of the directory on the session host.
    """
    (caller / "numbers.txt").write_text("3\n1\n2\n", encoding="utf-8")
    (caller / "settings.toml").write_text("verbose = true\n", encoding="utf-8")
    (caller / "scripts").mkdir()
    (caller / "scripts" / "report.sh").write_text(
        "sort numbers.txt > report.txt\n", encoding="utf-8"
    )

    # A relative `src` starts at the directory of the manifest. Diavlos replaces {handle_id} with
    # the handle of the session.
    manifest = [
        {"src": "settings.toml", "dest": f"{workspace}/{{handle_id}}.toml"},
        {"src": "scripts", "dest": f"{workspace}/scripts"},
    ]
    (caller / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    broken = [
        {"src": "settings.toml", "dest": f"{workspace}/copied.toml"},
        {"src": "missing.txt", "dest": f"{workspace}/missing.txt"},
    ]
    (caller / "broken.json").write_text(json.dumps(broken), encoding="utf-8")


async def copy_files(session: Session, caller: Path, workspace: str) -> None:
    """Copy files in both directions.

    Args:
        session: The session, whose shell starts in `workspace`.
        caller: The directory on the caller that `write_inputs()` filled.
        workspace: The absolute path of the directory on the session host.
    """
    print("\n--- Step 2: Copying one file into the session ---")
    await session.sync_local_to_remote(caller / "numbers.txt", f"{workspace}/numbers.txt")

    print("\n--- Step 3: Copying the files of a manifest ---")
    await session.sync_from_manifest(caller / "manifest.json")
    result = (await session.exec_cmd("ls -R", timeout=30)).check()
    print(result.stdout.strip())

    print("\n--- Step 4: Reading the failures of a manifest ---")
    try:
        await session.sync_from_manifest(caller / "broken.json")
    except BatchSyncError as e:
        # The other files of the manifest were copied.
        for failure in e.errors:
            print(f"Could not copy {Path(failure.mapping.src).name}")

    print("\n--- Step 5: Copying a result back ---")
    (await session.exec_cmd("sh scripts/report.sh", timeout=30)).check()
    report = caller / "report.txt"
    await session.sync_remote_to_local(f"{workspace}/report.txt", report)
    print(f"Sorted numbers: {report.read_text(encoding='utf-8').split()}")


async def main() -> None:
    """Create a local tmux session, copy files, and terminate the session."""
    diavlos = Diavlos(LocalTransport(), SessionFactory())

    with tempfile.TemporaryDirectory() as caller, tempfile.TemporaryDirectory() as workspace:
        write_inputs(Path(caller), workspace)
        try:
            print("--- Step 1: Creating a local tmux session ---")
            session = await diavlos.create_session(
                SessionType.TMUX, session_name="diavlos-files", workspace=workspace
            )
            async with terminating(session):
                await copy_files(session, Path(caller), workspace)
            print("\n--- Step 6: Terminated the session ---")
        except DiavlosError as e:
            sys.exit(f"Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
