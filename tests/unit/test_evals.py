# SPDX-License-Identifier: Apache-2.0
"""The evaluation costs money, so these tests check what it needs without an agent."""

import json
from pathlib import Path

import evals.__main__ as evals


def _write(path: Path, *events: dict[str, object], end: str = "") -> Path:
    path.write_text("".join(json.dumps(event) + "\n" for event in events) + end)
    return path


def _use(name: str, **arguments: str) -> dict[str, object]:
    use = {"type": "tool_use", "name": name, "input": arguments}
    return {"type": "assistant", "message": {"content": [use]}}


def test_reads_what_an_agent_did(tmp_path: Path) -> None:
    result = {"type": "result", "result": "done", "total_cost_usd": 0.25}
    transcript = _write(
        tmp_path / "agent.jsonl",
        _use("Skill", skill="diavlos:diavlos"),
        _use("Bash", command="diavlos-cli status"),
        result,
    )

    assert evals._read(transcript) == evals.Outcome("done", 0.25, 2, skill=True, diavlos=True)


def test_loading_the_skill_is_not_using_it(tmp_path: Path) -> None:
    """An agent that was killed also leaves half a line."""
    events = [_use("Skill", skill="diavlos:diavlos"), _use("Bash", command="nohup make &")]
    outcome = evals._read(_write(tmp_path / "agent.jsonl", *events, end='{"type": "ass'))

    assert (outcome.skill, outcome.diavlos, outcome.answer) == (True, False, "")


def test_requests_are_complete() -> None:
    entries = json.loads((evals.ROOT / "evals" / "triggers.json").read_text())

    assert set(entries) == {"load", "ignore"}
    requests = [entry["request"] for group in entries.values() for entry in group]
    assert len(requests) == len(set(requests))
    for group in entries.values():
        for entry in group:
            assert all(not Path(name).is_absolute() for name in entry["files"])


def test_report_counts_the_correct_runs() -> None:
    row = {"case": "hang", "with_skill": True, "skill": True, "calls": 3, "cost": 0.1}

    table = evals.report([{**row, "problems": []}, {**row, "problems": ["wrong"], "calls": 5}])

    assert "| `hang` | yes | 1/2 | 2/2 | 4.0 | $0.10 |" in table
