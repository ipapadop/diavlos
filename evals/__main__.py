# SPDX-License-Identifier: Apache-2.0
"""Run agents on the cases with and without the skill, or test for which requests they load it."""

import argparse
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from evals.cases import CASES, Run, prompt

ROOT = Path(__file__).resolve().parent.parent
AGENT = (
    "claude",
    "--print",
    "--output-format=stream-json",
    "--verbose",
    "--strict-mcp-config",
    "--setting-sources=",
    "--no-session-persistence",
    "--tools=Bash,Read,Write,Edit,Skill",
)
WORK_SECONDS = 900
TRIGGER_TURNS = 5
REMOTE = threading.Lock()


@dataclass(frozen=True)
class Outcome:
    """What one agent did.

    Attributes:
        answer: The last message.
        cost: The cost in US dollars.
        calls: The number of tool calls.
        skill: Whether the agent loaded the skill.
        diavlos: Whether a later call names Diavlos.
    """

    answer: str
    cost: float
    calls: int
    skill: bool
    diavlos: bool


def _read(transcript: Path) -> Outcome:
    """Read the transcript of an agent."""
    answer, cost = "", 0.0
    uses: list[dict[str, Any]] = []
    for line in transcript.read_text(errors="replace").splitlines():
        try:
            event: dict[str, Any] = json.loads(line)
        except json.JSONDecodeError:
            continue  # The agent was killed while it wrote the line.
        if event["type"] == "assistant":
            uses += [part for part in event["message"]["content"] if part["type"] == "tool_use"]
        elif event["type"] == "result":
            answer, cost = event.get("result", ""), event["total_cost_usd"]
    skill = any(use["name"] == "Skill" and "diavlos" in str(use["input"]) for use in uses)
    diavlos = any(use["name"] != "Skill" and "diavlos" in str(use["input"]) for use in uses)
    return Outcome(answer, cost, len(uses), skill, diavlos)


def _run_agent(
    text: str, transcript: Path, directory: Path, environment: dict[str, str], *options: str
) -> Outcome:
    """Run an agent, and return what it did. Its transcript stays in a file."""
    with transcript.open("w") as output:
        process = subprocess.Popen(
            [*AGENT, *options],
            stdin=subprocess.PIPE,
            stdout=output,
            cwd=directory,
            env=environment,
            text=True,
            start_new_session=True,
        )
        try:
            process.communicate(text, timeout=WORK_SECONDS)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    return _read(transcript)


def _options(model: str | None, max_usd: float, *, skill: bool) -> list[str]:
    options = [f"--max-budget-usd={max_usd}"]
    if model:
        options.append(f"--model={model}")
    if skill:
        options.append(f"--plugin-dir={ROOT}")
    return options


def _environment(directory: Path) -> dict[str, str]:
    """Return an environment with its own registry, tmux server, and screen sessions."""
    kept = {
        name: value
        for name, value in os.environ.items()
        if name not in {"TMUX", "TMUX_PANE", "STY"}
    }
    sockets = directory / "sockets"
    sockets.mkdir(mode=0o700)
    path = f"{directory / 'work' / 'bin'}:{Path(sys.executable).parent}:{kept['PATH']}"
    return {
        **kept,
        "PATH": path,
        "DIAVLOS_REGISTRY": str(directory / "registry.json"),
        "TMUX_TMPDIR": str(sockets),
        "SCREENDIR": str(sockets),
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
    """Run one agent on a case, and check what it left."""
    case = CASES[name]
    directory = options.out / f"{name}-{'skill' if skill else 'none'}-{number}"
    (directory / "work").mkdir(parents=True)
    run = Run(directory / "work", _environment(directory), number)
    # Agents on one remote host see each other's processes, and take them for their own.
    with REMOTE if name == "remote" else contextlib.nullcontext():
        try:
            case.prepare(run)
            outcome = _run_agent(
                prompt(case, run),
                directory / "agent.jsonl",
                run.directory,
                run.environment,
                *_options(options.model, options.max_usd, skill=skill),
                "--allowedTools=Bash,Read,Write,Edit,Skill",
            )
            problems = case.check(run, outcome.answer)
        finally:
            _clean(run)
    if skill and not (outcome.skill and outcome.diavlos):
        problems.append("the agent did not use the skill")
    row = {"case": name, "with_skill": skill, "run": number, "problems": problems}
    row |= asdict(outcome)
    (directory / "result.json").write_text(json.dumps(row, indent=2) + "\n")
    print(f"{directory.name}: {'; '.join(problems) or 'correct'}", flush=True)
    return row


def try_request(entry: dict[str, Any], number: int, options: argparse.Namespace) -> Outcome:
    """Give an agent a request, to see whether it loads the skill. It can only read files."""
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
            Path(directory) / "agent.jsonl",
            work,
            dict(os.environ),
            *_options(options.model, options.max_usd, skill=True),
            f"--max-turns={TRIGGER_TURNS}",
            "--allowedTools=Read,Skill,Bash(ls:*),Bash(cat:*),Bash(head:*)",
        )
    print(f"{'loads  ' if outcome.skill else 'ignores'} {number}: {text[:80]}", flush=True)
    return outcome


def report(rows: list[dict[str, Any]]) -> str:
    """Return a Markdown table of the correct runs, the use of the skill, and the mean cost."""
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


def main() -> None:
    """Run the command line."""
    parser = argparse.ArgumentParser(prog="python -m evals", description=__doc__)
    parser.add_argument("what", nargs="+", choices=[*CASES, "triggers"])
    parser.add_argument("--model", help="model of the agents")
    parser.add_argument("--runs", type=int, default=3, help="runs of each case or request")
    parser.add_argument("--parallel", type=int, default=4, help="agents at the same time")
    parser.add_argument("--max-usd", type=float, default=1, help="limit for each agent")
    parser.add_argument("--baseline", action="store_true", help="also run without the skill")
    parser.add_argument("--out", type=Path, help="new directory for the results")
    options = parser.parse_args()
    if shutil.which("claude") is None:
        parser.error("the evaluation needs Claude Code")
    options.out = (options.out or Path(tempfile.mkdtemp(prefix="diavlos-evals-"))).resolve()
    numbers = range(1, options.runs + 1)
    failed = False
    with ThreadPoolExecutor(options.parallel) as pool:
        work = [
            pool.submit(run_case, name, number, options, skill=skill)
            for number in numbers
            for name in options.what
            if name != "triggers"
            for skill in ([True, False] if options.baseline else [True])
        ]
        entries = json.loads((ROOT / "evals" / "triggers.json").read_text())
        requests = [
            (pool.submit(try_request, entry, number, options), entry["request"], expected == "load")
            for expected, group in entries.items()
            for entry in group
            for number in numbers
            if "triggers" in options.what
        ]
        rows = [future.result() for future in work]
        wrong = Counter(text for tried, text, loads in requests if tried.result().skill != loads)
    if rows:
        rows.sort(key=lambda row: (list(CASES).index(row["case"]), not row["with_skill"]))
        print(f"\n{report(rows)}\nTranscripts: {options.out}")
        failed = any(row["problems"] for row in rows if row["with_skill"])
    if requests:
        print(f"\n{len(requests) - wrong.total()} of {len(requests)} requests were handled right")
        for text, count in wrong.items():
            print(f"wrong {count} times: {text}")
        failed = failed or bool(wrong)
    spent = sum(tried.result().cost for tried, _, _ in requests)
    print(f"Cost: ${sum(row['cost'] for row in rows) + spent:.2f}")
    sys.exit(failed)


if __name__ == "__main__":
    main()
