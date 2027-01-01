# SPDX-License-Identifier: Apache-2.0
"""Run agents on the cases with and without the skill, or test for which requests they load it."""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from benchmarks import agents, measure
from benchmarks.tasks import REMOTE_HOST
from evals.cases import CASES, Run, remote_directory

ROOT = Path(__file__).resolve().parent.parent
AGENT = (*agents.AGENT, "--tools=Bash,Read,Write,Edit,Skill")
WORK_SECONDS = 900
TRIGGER_TURNS = 5
OUT_OF_TURNS = "the agent failed: error_max_turns"
USE = re.compile(r"diavlos-cli|(import|from) diavlos")


@dataclass(frozen=True)
class Outcome:
    """What one agent did.

    Attributes:
        answer: The last message.
        cost: The cost in US dollars.
        calls: The number of tool calls.
        skill: Whether the agent loaded the skill.
        diavlos: Whether a later call runs `diavlos-cli` or imports the library.
        error: Why the agent didn't end by itself, or empty.
    """

    answer: str
    cost: float
    calls: int
    skill: bool
    diavlos: bool
    error: str = ""


def _read(lines: list[str]) -> Outcome:
    """Read the transcript of an agent."""
    result: dict[str, Any] = {}
    uses: list[dict[str, Any]] = []
    for event in measure.events(lines):
        if event["type"] == "assistant":
            uses += [part for part in event["message"]["content"] if part["type"] == "tool_use"]
        elif event["type"] == "result":
            result = event
    return Outcome(
        answer=str(result.get("result", "")),
        cost=result.get("total_cost_usd", 0.0),
        calls=len(uses),
        skill=any(use["name"] == "Skill" and "diavlos" in str(use["input"]) for use in uses),
        diavlos=any(use["name"] != "Skill" and USE.search(str(use["input"])) for use in uses),
        error=measure.failure(result),
    )


def _run_agent(
    text: str,
    directory: Path,
    environment: dict[str, str],
    options: argparse.Namespace,
    *arguments: str,
    skill: bool,
) -> Outcome:
    """Run an agent in `directory / "work"`, and return what it did."""
    prompt = directory / "prompt.txt"
    prompt.write_text(text)
    command = [*AGENT, *agents.limits(options.max_usd, options.model), *arguments]
    if skill:
        command.append(f"--plugin-dir={ROOT}")
    lines = agents.run_agent(
        command,
        prompt,
        directory / "agent.jsonl",
        directory / "work",
        environment,
        seconds=WORK_SECONDS,
    )
    return _read(lines)


def _environment(directory: Path) -> dict[str, str]:
    """Return an environment with its own registry, tmux server, and screen sessions."""
    sockets = directory / "sockets"
    sockets.mkdir(mode=0o700)
    variables = agents.environment(sockets)
    programs = f"{directory / 'work' / 'bin'}:{Path(sys.executable).parent}"
    return {
        **variables,
        "PATH": f"{programs}:{variables['PATH']}",
        "DIAVLOS_REGISTRY": str(directory / "registry.json"),
    }


def _clean(run: Run) -> None:
    """End what the agent and the case left, after the check has seen it."""
    for session in run.sessions():
        subprocess.run(
            ["diavlos-cli", "terminate", session["handle_id"]], env=run.environment, check=False
        )
    for pid in run.running():
        os.kill(pid, signal.SIGKILL)
    subprocess.run(["tmux", "kill-server"], env=run.environment, check=False, capture_output=True)


def run_case(name: str, number: int, options: argparse.Namespace, *, skill: bool) -> dict[str, Any]:
    """Run one agent on a case, and check what it left.

    Args:
        name: The name of the case, a key of `CASES`.
        number: The number of the run.
        options: The arguments of the program.
        skill: `True` if the agent gets the skill; `False` otherwise.

    Returns:
        The row for the report, which is also saved as `result.json` in the directory of the run.
    """
    case = CASES[name]
    directory = options.out / f"{name}-{'skill' if skill else 'none'}-{number}"
    (directory / "work").mkdir(parents=True)
    run = Run(directory / "work", _environment(directory), number)
    try:
        case.prepare(run)
        outcome = _run_agent(
            case.prompt.format(host=REMOTE_HOST, remote=remote_directory(run)),
            directory,
            run.environment,
            options,
            "--allowedTools=Bash,Read,Write,Edit,Skill",
            skill=skill,
        )
        problems = [outcome.error] if outcome.error else []
        try:
            problems += case.check(run, outcome.answer)
        except Exception as error:  # The agent can leave its files in any state.
            problems.append(f"the check failed: {type(error).__name__}")
    finally:
        _clean(run)
        if case.clean_up:
            case.clean_up(run)
    if skill and not (outcome.skill and outcome.diavlos):
        problems.append("the agent did not use the skill")
    row = {"case": name, "with_skill": skill, "run": number, "problems": problems}
    row |= asdict(outcome)
    (directory / "result.json").write_text(json.dumps(row, indent=2) + "\n")
    print(f"{directory.name}: {'; '.join(problems) or 'correct'}", flush=True)
    return row


def try_request(entry: dict[str, Any], number: int, options: argparse.Namespace) -> Outcome:
    """Give an agent a request, to see whether it loads the skill. It can only read files.

    Args:
        entry: The entry of `triggers.json`, with the request and the files for the agent.
        number: The number of the run.
        options: The arguments of the program.

    Returns:
        The outcome. An agent that only ran out of turns counts as one without an error.
    """
    text = entry["request"]
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory) / "work"
        work.mkdir()
        # Without these, an agent stops when it finds nothing to run.
        for name, content in entry["files"].items():
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        outcome = _run_agent(
            text,
            Path(directory),
            dict(os.environ),
            options,
            f"--max-turns={TRIGGER_TURNS}",
            "--allowedTools=Read,Skill,Bash(ls:*),Bash(cat:*),Bash(head:*)",
            skill=True,
        )
    if outcome.error == OUT_OF_TURNS:  # It is known by then whether the agent loads the skill.
        outcome = replace(outcome, error="")
    did = outcome.error or ("loads" if outcome.skill else "ignores")
    print(f"{did} {number}: {text[:80]}", flush=True)
    return outcome


def report(rows: list[dict[str, Any]]) -> str:
    """Return a Markdown table of the correct runs, the use of the skill, and the mean cost.

    Args:
        rows: The rows that `run_case()` returned.
    """
    lines = ["| Case | Skill | Correct | Loaded the skill | Mean tool calls | Mean cost |"]
    lines.append("|---|---|---:|---:|---:|---:|")
    for key in dict.fromkeys((row["case"], row["with_skill"]) for row in rows):
        group = [row for row in rows if (row["case"], row["with_skill"]) == key]
        total = len(group)
        correct = sum(not row["problems"] for row in group)
        lines.append(
            f"| `{key[0]}` | {'yes' if key[1] else 'no'} | {correct}/{total} "
            f"| {sum(row['skill'] for row in group)}/{total} "
            f"| {sum(row['calls'] for row in group) / total:.1f} "
            f"| ${sum(row['cost'] for row in group) / total:.2f} |"
        )
    return "\n".join(lines) + "\n"


def _run_cases(names: list[str], options: argparse.Namespace) -> tuple[bool, float]:
    """Run the cases, and return whether one with the skill failed, and the cost."""
    arms = [True, False] if options.baseline else [True]
    # Agents on one remote host see each other's processes, and take them for their own.
    with ThreadPoolExecutor(options.parallel) as local, ThreadPoolExecutor(1) as remote:
        work = {
            (remote if CASES[name].remote else local).submit(
                run_case, name, number, options, skill=skill
            ): f"{name} {number}"
            for number in range(1, options.runs + 1)
            for name in names
            for skill in arms
        }
    rows: list[dict[str, Any]] = []
    failed = False
    for future, title in work.items():
        try:
            rows.append(future.result())
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"{title}: {error}", file=sys.stderr)
            failed = True
    rows.sort(key=lambda row: (names.index(row["case"]), not row["with_skill"]))
    print(f"\n{report(rows)}\nTranscripts: {options.out}")
    failed = failed or any(row["problems"] for row in rows if row["with_skill"])
    return failed, sum(row["cost"] for row in rows)


def _run_triggers(options: argparse.Namespace) -> tuple[bool, float]:
    """Try the requests, and return whether one was handled wrong, and the cost."""
    groups: dict[str, list[dict[str, Any]]] = json.loads(
        (ROOT / "evals" / "triggers.json").read_text()
    )
    tries = [
        (entry, number, expected == "load")
        for expected, entries in groups.items()
        for entry in entries
        for number in range(1, options.runs + 1)
    ]
    with ThreadPoolExecutor(options.parallel) as pool:
        work = [pool.submit(try_request, entry, number, options) for entry, number, _ in tries]
    outcomes = [future.result() for future in work]
    wrong = Counter(
        entry["request"]
        for (entry, _, loads), outcome in zip(tries, outcomes, strict=True)
        if outcome.error or outcome.skill != loads
    )
    print(f"\n{len(tries) - wrong.total()} of {len(tries)} requests were handled right")
    for text, count in wrong.items():
        print(f"wrong {count} times: {text}")
    return bool(wrong), sum(outcome.cost for outcome in outcomes)


def main() -> None:
    """Run the command line."""
    parser = argparse.ArgumentParser(prog="python -m evals", description=__doc__)
    parser.add_argument("what", nargs="+", choices=[*CASES, "triggers"])
    parser.add_argument("--model", help="model of the agents")
    parser.add_argument("--runs", type=int, default=3, help="runs of each case or request")
    parser.add_argument("--parallel", type=int, default=4, help="local agents at the same time")
    parser.add_argument("--max-usd", type=float, default=1, help="limit for each agent")
    parser.add_argument("--baseline", action="store_true", help="also run without the skill")
    parser.add_argument("--out", type=Path, help="new directory for the results")
    options = parser.parse_args()
    names = [name for name in CASES if name in options.what]
    if shutil.which("claude") is None:
        parser.error("the evaluation needs Claude Code")
    if any(CASES[name].remote for name in names) and not agents.reaches_remote_host():
        parser.error(f"SSH does not reach a host with the name {REMOTE_HOST}")
    options.out = (options.out or Path(tempfile.mkdtemp(prefix="skill-evals-"))).resolve()
    results = [_run_cases(names, options)] if names else []
    if "triggers" in options.what:
        results.append(_run_triggers(options))
    print(f"Cost: ${sum(cost for _, cost in results):.2f}")
    sys.exit(any(failed for failed, _ in results))


if __name__ == "__main__":
    main()
