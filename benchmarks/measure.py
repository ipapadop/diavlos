# SPDX-License-Identifier: Apache-2.0
"""Count the tokens of an agent, and compare the runs of each task."""

import csv
import json
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

BASELINES = ("tmux", "tmux-plain")
NOT_FINISHED = "the agent did not finish"


@dataclass(frozen=True)
class Row:
    """What one agent used.

    Attributes:
        task: The task.
        instructions: What the prompt taught the agent.
        model: The model of the agent.
        diavlos: The commit of Diavlos; `-` for an agent that worked by hand.
        run: The number of the run, which seeds its data.
        agent: 1, or 2 for the agent that took over.
        requests: The number of requests to the model.
        tool_calls: The number of tool calls.
        start_context: The tokens of the first request, mostly the system prompt and the tools.
        context_added: The tokens that the agent added to its context after that.
        input_tokens: Input that the cache neither had nor stored.
        cache_write_tokens: Input that the cache stored.
        cache_read_tokens: Input from the cache.
        output_tokens: Output, with the thinking.
        seconds: The time from the first to the last request.
        problems: What was wrong with the result of the run; empty if all was correct.
    """

    task: str
    instructions: str
    model: str
    diavlos: str
    run: int
    agent: int
    requests: int
    tool_calls: int
    start_context: int
    context_added: int
    input_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    output_tokens: int
    seconds: int
    problems: str = ""

    @property
    def cost(self) -> float:
        """The cost in tokens of fresh input, as if the cache always hit.

        A token that enters the context costs 1.25 once, and 0.1 in each later request. A token of
        output costs 5. The real use of the cache depends on the time between requests and on other
        agents, so it would add noise.
        """
        sent = self.input_tokens + self.cache_write_tokens + self.cache_read_tokens
        return 0.1 * sent + 1.15 * self.context_added + 5 * self.output_tokens


def events(lines: Iterable[str]) -> list[dict[str, Any]]:
    """Read the events of a transcript, without a last line that the agent didn't finish.

    Args:
        lines: The lines of the transcript.

    Raises:
        json.JSONDecodeError: If a line other than the last one isn't valid JSON.
    """
    lines = list(lines)
    found: list[dict[str, Any]] = []
    for number, line in enumerate(lines, 1):
        try:
            found.append(json.loads(line))
        except json.JSONDecodeError:
            if number < len(lines):
                raise
    return found


def failure(result: dict[str, Any]) -> str:
    """Say why an agent didn't end by itself, or return an empty string.

    Args:
        result: The last event of the transcript, or nothing if the agent was stopped before it.
    """
    if not result:
        return NOT_FINISHED
    return f"the agent failed: {result.get('subtype')}" if result.get("is_error") else ""


def measure(lines: Iterable[str]) -> tuple[dict[str, int], str, str]:
    """Read the output of `claude --print --output-format stream-json --include-partial-messages`.

    Args:
        lines: The lines of the output.

    Returns:
        The counts of a `Row`, the last answer, and the error, which is empty if the agent ended by
        itself.
    """
    contexts: list[int] = []
    outputs: list[int] = []
    totals = dict.fromkeys(("input_tokens", "cache_write_tokens", "cache_read_tokens"), 0)
    tool_calls = 0
    result: dict[str, Any] = {}
    for event in events(lines):
        if event["type"] == "result":
            result = event
        if event["type"] != "stream_event" or event.get("parent_tool_use_id"):
            continue
        part = event["event"]
        if part["type"] == "message_start":
            usage = part["message"]["usage"]
            used = (
                usage["input_tokens"],
                usage.get("cache_creation_input_tokens") or 0,
                usage.get("cache_read_input_tokens") or 0,
            )
            for name, tokens in zip(totals, used, strict=True):
                totals[name] += tokens
            contexts.append(sum(used))
            outputs.append(0)
        elif part["type"] == "message_delta":
            outputs[-1] = part["usage"]["output_tokens"]
        elif part["type"] == "content_block_start":
            tool_calls += part["content_block"]["type"] == "tool_use"
    counts = {
        "requests": len(contexts),
        "tool_calls": tool_calls,
        "start_context": contexts[0] if contexts else 0,
        "context_added": contexts[-1] + outputs[-1] - contexts[0] if contexts else 0,
        **totals,
        "output_tokens": sum(outputs),
        "seconds": round(result.get("duration_ms", 0) / 1000),
    }
    return counts, str(result.get("result", "")), failure(result)


def read(path: Path) -> list[Row]:
    """Read a file of results.

    Args:
        path: The file.
    """
    numbers = {field.name for field in fields(Row) if field.type is int}
    with path.open(newline="") as file:
        rows: list[dict[str, Any]] = [
            {name: int(value) if name in numbers else value for name, value in row.items()}
            for row in csv.DictReader(file)
        ]
    return [Row(**row) for row in rows]


def append(path: Path, rows: Iterable[Row]) -> None:
    """Add results to a file, which is created if it doesn't exist.

    Args:
        path: The file.
        rows: The results.
    """
    is_new = not path.exists()
    with path.open("a", newline="") as file:
        writer = csv.DictWriter(file, [field.name for field in fields(Row)], lineterminator="\n")
        if is_new:
            writer.writeheader()
        writer.writerows(asdict(row) for row in rows)


def summary(rows: Iterable[Row]) -> str:
    """Compare the median cost with the quick reference to that with tmux, for each task and model.

    Args:
        rows: The results.

    Returns:
        A Markdown table with a line for each task and a column for each model.
    """
    costs: dict[tuple[str, str, str], dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for row in rows:
        costs[row.task, row.model, row.instructions][row.run] += row.cost
    tasks = list(dict.fromkeys(task for task, _, _ in costs))
    models = list(dict.fromkeys(model for _, model, _ in costs))
    lines = [f"| Task | {' | '.join(models)} |"]
    lines.append(f"|---|{'---:|' * len(models)}")
    for task in tasks:
        medians = [
            [
                statistics.median(costs[task, model, name].values())
                for name in ("quick-reference", "tmux")
            ]
            for model in models
        ]
        changes = [f"{round(100 * ours / base - 100):+d}%" for ours, base in medians]
        lines.append(f"| `{task}` | {' | '.join(changes)} |")
    return "\n".join(lines) + "\n"


def report(rows: Iterable[Row]) -> str:
    """Compare the runs of each task in Markdown tables.

    A run with two agents counts as one, with the sum of both.

    Args:
        rows: The results.

    Returns:
        A table for each task and model, with the median and the range of its correct runs.
    """
    tasks: dict[tuple[str, str], dict[tuple[str, str], dict[int, list[Row]]]] = defaultdict(dict)
    for row in rows:
        groups = tasks[row.task, row.model]
        runs = groups.setdefault((row.instructions, row.diavlos), defaultdict(list))
        runs[row.run].append(row)
    return "\n".join(
        _table(f"{task}, model {model}", groups) for (task, model), groups in tasks.items()
    )


def _table(title: str, groups: dict[tuple[str, str], dict[int, list[Row]]]) -> str:
    def values(runs: dict[int, list[Row]], value: Callable[[Row], float]) -> list[float]:
        return [sum(map(value, rows)) for rows in runs.values()]

    def spread(runs: dict[int, list[Row]], value: Callable[[Row], float]) -> str:
        numbers = values(runs, value)
        if not numbers:
            return "-"
        return f"{statistics.median(numbers):,.0f} ({min(numbers):,.0f} to {max(numbers):,.0f})"

    # An agent that gave up early isn't cheap, so only correct runs count.
    correct = {
        key: {run: rows for run, rows in runs.items() if not any(row.problems for row in rows)}
        for key, runs in groups.items()
    }
    costs = {
        key: statistics.median(values(runs, lambda row: row.cost))
        for key, runs in correct.items()
        if runs
    }
    base = next((costs[name, "-"] for name in BASELINES if (name, "-") in costs), None)
    lines = [
        f"### {title}\n",
        "| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output "
        "| Seconds | Correct |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key, runs in correct.items():
        change = (
            ""
            if base is None or key not in costs or key[1] == "-"
            else f"{round(100 * costs[key] / base - 100):+d}%"
        )
        cells = (
            *key,
            spread(runs, lambda row: row.cost),
            change,
            spread(runs, lambda row: row.requests),
            spread(runs, lambda row: row.context_added),
            spread(runs, lambda row: row.output_tokens),
            spread(runs, lambda row: row.seconds),
            f"{len(runs)} of {len(groups[key])}",
        )
        lines.append(f"| {' | '.join(cells)} |")
    return "\n".join(lines) + "\n"
