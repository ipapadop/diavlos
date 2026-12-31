# SPDX-License-Identifier: Apache-2.0
"""Run the benchmark, or compare the results of a file.

An agent of this benchmark runs any command, without a question. Use a machine that you can lose.
See `benchmarks/README.md`.
"""

import argparse
import contextlib
import http.server
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from benchmarks import measure
from benchmarks.tasks import REMOTE_HOST, REPOSITORY, TASKS, Prepared, Run, Task, call, prepare

TMUX_TIPS = """\
Each call of your shell tool makes you read your whole context again, so use few calls and short output:

- Put all steps that do not need a decision from you in one call.
- Write long output to a file, and print only the lines that you need.
- End the session in the same call as the last command.
- Wait for longer than a job needs, and give your shell tool an even longer timeout."""
BY_HAND = {"tmux": TMUX_TIPS, "tmux-plain": None}
INSTRUCTIONS = ("quick-reference", "guide", *BY_HAND)
AGENT_SECONDS = 1800
HANGING_SECONDS = 2
KILL_SECONDS = 3
JOBS = 3  # that `forwards` and `killed` start
AGENT = (
    "claude",
    "--print",
    "--output-format=stream-json",
    "--include-partial-messages",
    "--verbose",
    "--tools=Bash,Read",
    "--allowedTools=Bash,Read",
    "--strict-mcp-config",
    "--setting-sources=",
    "--no-session-persistence",
)


def read_instructions(name: str, checkout: Path) -> str | None:
    """Return the text that a prompt gives the agent about its tools.

    Args:
        name: One of `INSTRUCTIONS`.
        checkout: The checkout of Diavlos to measure.

    Returns:
        The text; `None` for `tmux-plain` and `guide`, which have none.
    """
    if name in BY_HAND:
        return BY_HAND[name]
    if name == "guide":
        return None
    text = (checkout / "docs" / "agent-quick-reference.md").read_text()
    match = re.search(r"```markdown\n(.*?)```", text, re.DOTALL)
    if match is None:
        msg = "The quick reference has no text to copy"
        raise ValueError(msg)
    return match[1].strip()


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _environment(run: Run) -> dict[str, str]:
    """Return an environment in which tmux reaches the server of the run, and never that of the user."""
    # tmux prefers TMUX, which is set if the benchmark runs inside tmux, to TMUX_TMPDIR.
    kept = {name: value for name, value in os.environ.items() if name not in {"TMUX", "TMUX_PANE"}}
    return {**kept, "TMUX_TMPDIR": str(run.directory / "tmux.d")}


def _write_command(run: Run) -> None:
    """Write the wrapper that gives a run its own tmux server and its own registry."""
    sockets = run.directory / "tmux.d"
    sockets.mkdir(parents=True, mode=0o700)
    variables = f"TMUX_TMPDIR={sockets}"
    program = shutil.which("tmux")
    if not run.by_hand:
        variables += f" DIAVLOS_REGISTRY={run.directory}/registry.json"
        program = run.checkout / ".venv" / "bin" / "diavlos-cli"
    run.command.write_text(
        f'#!/bin/sh\nunset TMUX TMUX_PANE\nexport {variables}\nexec {program} "$@"\n'
    )
    run.command.chmod(0o755)


def _start_others(run: Run, prepared: Prepared) -> None:
    """Start the sessions that other agents left."""
    for label, other in prepared.others.items():
        name = label.replace(" ", "-")
        if run.by_hand:
            call(run.command, "new-session", "-d", "-s", name, "-c", run.project)
            for typed in filter(None, (other.setup, other.hanging, other.job)):
                call(run.command, "send-keys", "-t", name, typed, "Enter")
            if other.hanging:  # let it start, so that the cleanup finds what it left
                time.sleep(HANGING_SECONDS)
            continue
        call(run.command, "create", "tmux", name, run.project, "--label", label)
        if other.setup:
            call(run.command, "exec", "--timeout", "10", name, other.setup)
        if other.hanging:  # so this times out
            call(
                run.command,
                "exec",
                "--timeout",
                str(HANGING_SECONDS),
                name,
                other.hanging,
                check=False,
            )
        if other.job:
            call(run.command, "start", name, other.job.removesuffix(" &"))


def _clean_up(task: Task, run: Run) -> None:
    """End what is left of a run."""
    if not run.by_hand:
        for session in json.loads(call(run.command, "list", "--json", check=False) or "[]"):
            call(run.command, "terminate", session["handle_id"], check=False)
    subprocess.run(["tmux", "kill-server"], env=_environment(run), check=False, capture_output=True)
    if task.clean_up:
        task.clean_up(run)


@contextlib.contextmanager
def _license_server(port: int, key: str | None) -> Generator[threading.Event]:
    """Answer each request on a port of this machine with a key.

    Yields:
        An event that is set when all jobs have started, because each one asks for the key first.
    """
    all_started = threading.Event()
    if key is None:
        yield all_started
        return
    requests: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.headers.get("User-Agent", "").startswith("Python-urllib"):  # not curl
                requests.append(self.path)
            if len(requests) >= JOBS:
                all_started.set()
            self.send_response(200)
            self.send_header("Content-Length", str(len(key)))
            self.end_headers()
            self.wfile.write(key.encode())

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the name of the base class
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield all_started
        finally:
            server.shutdown()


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


def _run_agent(
    run: Run,
    prompt: Path,
    agent: int,
    options: argparse.Namespace,
    kill_at: threading.Event | None = None,
) -> list[str]:
    """Run an agent, keep its transcript, and return the lines of it.

    Args:
        run: The run.
        prompt: The file with the prompt.
        agent: The number of the agent.
        options: The arguments of the program.
        kill_at: Kill the agent a moment after this event.
    """
    command = [*AGENT, f"--max-budget-usd={options.max_usd}"]
    if options.model:
        command.append(f"--model={options.model}")
    transcript = run.directory / f"agent{agent}.jsonl"
    deadline = time.monotonic() + AGENT_SECONDS
    with prompt.open() as text, transcript.open("w") as output:
        process = subprocess.Popen(
            command, stdin=text, stdout=output, cwd=run.directory, env=_environment(run)
        )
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


def _check(task: Task, run: Run, prepared: Prepared, answer: str) -> list[str]:
    """Name what is wrong with a run. The agent can leave its files in any state."""
    try:
        return task.check(run, prepared.expected, answer)
    except Exception as error:
        return [f"the check failed: {type(error).__name__}"]


def run_once(
    task_name: str, instructions: str, number: int, options: argparse.Namespace
) -> list[measure.Row]:
    """Prepare a run, let its agents work, check the result, and clean up.

    Args:
        task_name: The name of the task.
        instructions: The name of the instructions.
        number: The number of the run.
        options: The arguments of the program.

    Returns:
        A row for each agent; none in a dry run.
    """
    task = TASKS[task_name]
    name = f"{task_name}-{instructions}-{number}"
    by_hand = instructions in BY_HAND
    run = Run(
        name=name,
        number=number,
        root=options.out,
        by_hand=by_hand,
        checkout=options.checkout,
        port=_free_port(),
        license_port=_free_port(),
    )
    _write_command(run)
    prepared = prepare(task, run, read_instructions(instructions, run.checkout))
    for agent, prompt in enumerate(prepared.prompts, 1):
        (run.directory / f"prompt{agent}.txt").write_text(prompt)
    rows: list[measure.Row] = []
    try:
        _start_others(run, prepared)
        if options.dry_run:
            print(f"{name}: prepared in {run.directory}")
            return []
        with _license_server(run.license_port, prepared.license_key) as all_started:
            for agent in range(1, len(prepared.prompts) + 1):
                kill_at = all_started if task.kills_first and agent == 1 else None
                begin = time.monotonic()
                lines = _run_agent(
                    run, run.directory / f"prompt{agent}.txt", agent, options, kill_at
                )
                counts, answer, error = measure.measure(lines)
                counts["seconds"] = counts["seconds"] or round(time.monotonic() - begin)
                if kill_at:
                    was_killed = error == measure.NOT_FINISHED and kill_at.is_set()
                    error = "" if was_killed else "the first agent was not killed"
                problems = [error] if error else []
                if agent == len(prepared.prompts) and not error:
                    problems = _check(task, run, prepared, answer)
                version = "-" if by_hand else options.commit
                rows.append(
                    measure.Row(
                        task_name,
                        instructions,
                        options.model or "default",
                        version,
                        number,
                        agent,
                        **counts,
                        problems="; ".join(problems),
                    )
                )
                print(f"{name}, agent {agent}: {'; '.join(problems) or 'ok'}", flush=True)
                if error:
                    break
    finally:
        _clean_up(task, run)
    return rows


def _parse(arguments: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m benchmarks", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run agents, which costs money")
    run.add_argument("tasks", nargs="+", choices=TASKS, metavar="TASK", help=", ".join(TASKS))
    run.add_argument(
        "--instructions",
        nargs="+",
        choices=INSTRUCTIONS,
        default=("tmux", "quick-reference"),
        metavar="NAME",
        help=f"what the agents learn about their tools: {', '.join(INSTRUCTIONS)} "
        "(default: tmux quick-reference)",
    )
    run.add_argument("--runs", type=int, default=5, help="runs of each task (default: 5)")
    run.add_argument("--parallel", type=int, default=4, help="runs at the same time (default: 4)")
    run.add_argument("--model", help="model of the agents (default: that of Claude Code)")
    run.add_argument(
        "--max-usd", type=float, default=5, help="limit for one agent, in USD (default: 5)"
    )
    run.add_argument("--out", type=Path, help="new directory for the runs (default: in /tmp)")
    run.add_argument(
        "--checkout",
        type=Path,
        default=REPOSITORY,
        help="checkout of Diavlos to measure, after `uv sync` (default: this one)",
    )
    run.add_argument("--dry-run", action="store_true", help="prepare the runs, but start no agent")
    commands.add_parser("report", help="compare the results of a file").add_argument(
        "file", type=Path, help="a results.csv"
    )
    return parser.parse_args(arguments)


def main(arguments: list[str] | None = None) -> int:
    """Run the program.

    Args:
        arguments: The arguments; those of the process by default.

    Returns:
        1 if a run failed or had a wrong result, else 0.
    """
    options = _parse(arguments)
    if options.command == "report":
        print(measure.report(measure.read(options.file)))
        return 0
    options.out = (options.out or Path(tempfile.mkdtemp(prefix="diavlos-bench-"))).resolve()
    options.out.mkdir(exist_ok=True)
    if any(options.out.iterdir()):
        print(f"{options.out} is not empty", file=sys.stderr)
        return 1
    if any(TASKS[name].remote for name in options.tasks):
        found = call("ssh", "-o", "BatchMode=yes", REMOTE_HOST, "uname -n", check=False)
        if found != REMOTE_HOST:
            print(f"SSH does not reach a host with the name {REMOTE_HOST}", file=sys.stderr)
            return 1
    options.checkout = options.checkout.resolve()
    program = options.checkout / ".venv" / "bin" / "diavlos-cli"
    if not program.exists() and not set(options.instructions) <= set(BY_HAND):
        print(f"{program} does not exist. Run `uv sync` in the checkout.", file=sys.stderr)
        return 1
    options.commit = call("git", "-C", options.checkout, "describe", "--always", "--dirty")
    results = options.out / "results.csv"
    rows: list[measure.Row] = []
    failed = False
    with ThreadPoolExecutor(options.parallel) as pool:
        futures = {
            pool.submit(run_once, task, instructions, number, options): (task, instructions, number)
            for task in options.tasks
            for number in range(1, options.runs + 1)
            for instructions in options.instructions
        }
        try:
            for future in as_completed(futures):
                try:
                    done = future.result()
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    print(f"{futures[future]}: {error}", file=sys.stderr)
                    failed = True
                    continue
                measure.append(results, done)
                rows += done
        except BaseException:  # such as Ctrl-C: start no more agents
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    if rows:
        print(f"\n{measure.report(rows)}\nThe results are in {results}")
    return int(failed or any(row.problems for row in rows))


if __name__ == "__main__":
    sys.exit(main())
