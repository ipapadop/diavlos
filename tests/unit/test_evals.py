# SPDX-License-Identifier: Apache-2.0
"""The evaluation costs money, so these tests check what it needs without an agent."""

import json
from pathlib import Path

import evals.__main__ as evals


def _lines(*events: dict[str, object]) -> list[str]:
    return [json.dumps(event) for event in events]


def _use(name: str, **arguments: str) -> dict[str, object]:
    use = {"type": "tool_use", "name": name, "input": arguments}
    return {"type": "assistant", "message": {"content": [use]}}


def test_reads_what_an_agent_did() -> None:
    result = {"type": "result", "result": "done", "total_cost_usd": 0.25}
    lines = _lines(
        _use("Skill", skill="diavlos:diavlos"),
        _use("Bash", command="diavlos-cli status"),
        result,
    )

    assert evals._read(lines) == evals.Outcome("done", 0.25, 2, skill=True, diavlos=True)


def test_loading_the_skill_is_not_using_it() -> None:
    """An agent that was killed also leaves half a line."""
    events = [_use("Skill", skill="diavlos:diavlos"), _use("Bash", command="nohup make &")]
    outcome = evals._read([*_lines(*events), '{"type": "ass'])

    assert (outcome.skill, outcome.diavlos, outcome.answer) == (True, False, "")
    assert outcome.error == "the agent did not finish"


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
