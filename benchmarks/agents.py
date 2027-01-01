# SPDX-License-Identifier: Apache-2.0
"""Start and stop agents, for the benchmark and for the evaluation of the skill."""

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from benchmarks.tasks import REMOTE_HOST, call

KILL_SECONDS = 3
AGENT = (
    "claude",
    "--print",
    "--output-format=stream-json",
    "--verbose",
    "--strict-mcp-config",
    "--setting-sources=",
    "--no-session-persistence",
)
"""An agent that doesn't see the settings of the user. Each program adds the tools."""


def environment(sockets: Path) -> dict[str, str]:
    """Return an environment in which tmux and screen never reach the sessions of the user.

    Args:
        sockets: The directory for the sockets of the run.
    """
    # tmux prefers TMUX, which is set if the program runs inside tmux, to TMUX_TMPDIR.
    inside = {"TMUX", "TMUX_PANE", "STY"}
    kept = {name: value for name, value in os.environ.items() if name not in inside}
    return {**kept, "TMUX_TMPDIR": str(sockets), "SCREENDIR": str(sockets)}


def limits(max_usd: float, model: str | None) -> list[str]:
    """Return the options for the budget and the model of an agent.

    Args:
        max_usd: The budget of the agent, in US dollars.
        model: The model, or `None` for the default of the agent.
    """
    return [f"--max-budget-usd={max_usd}", *([f"--model={model}"] if model else [])]


def reaches_remote_host() -> bool:
    """Say whether SSH reaches the host of the remote tasks without a prompt."""
    return call("ssh", "-o", "BatchMode=yes", REMOTE_HOST, "uname -n", check=False) == REMOTE_HOST


def _kill_tree(process_id: int) -> None:
    """Kill an agent with the commands that it waits for, but not what it left in the background."""
    children: dict[int, list[int]] = {}
    for line in call("ps", "-eo", "pid=,ppid=").splitlines():
        child, parent = map(int, line.split())
        children.setdefault(parent, []).append(child)
    tree = [process_id]
    for parent in tree:
        tree += children.get(parent, [])
    for each in tree:
        with contextlib.suppress(ProcessLookupError):
            os.kill(each, signal.SIGKILL)


def run_agent(
    command: Sequence[str],
    prompt: Path,
    transcript: Path,
    directory: Path,
    variables: dict[str, str],
    *,
    seconds: float,
    kill_at: threading.Event | None = None,
) -> list[str]:
    """Run an agent, keep its transcript, and return the lines of it.

    Args:
        command: The command that starts the agent.
        prompt: The file with the prompt.
        transcript: The file for the transcript.
        directory: The directory that the agent starts in.
        variables: The environment of the agent.
        seconds: The number of seconds after which the agent is killed.
        kill_at: The event that has the agent killed a moment later, or `None` for none.
    """
    deadline = time.monotonic() + seconds
    with prompt.open() as text, transcript.open("w") as output:
        process = subprocess.Popen(command, stdin=text, stdout=output, cwd=directory, env=variables)
        try:
            while process.poll() is None and time.monotonic() < deadline:
                if kill_at and kill_at.is_set():
                    time.sleep(KILL_SECONDS)
                    break
                time.sleep(0.1)
        finally:
            if process.poll() is None:
                _kill_tree(process.pid)
            process.wait()
    return transcript.read_text(errors="replace").splitlines()
