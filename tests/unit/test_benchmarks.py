# SPDX-License-Identifier: Apache-2.0
import argparse
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from benchmarks import __main__ as bench
from benchmarks import measure
from benchmarks.tasks import REPOSITORY, TASKS, Run, prepare

BENCHMARKS = Path(bench.__file__).parent


def _stream(kind: str, **values: object) -> str:
    return json.dumps({"type": "stream_event", "event": {"type": kind, **values}})


def _request(sent: tuple[int, int, int], output: int, tools: int) -> list[str]:
    names = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    usage = {**dict(zip(names, sent, strict=True)), "output_tokens": 1}
    return [
        _stream("message_start", message={"usage": usage}),
        *[_stream("content_block_start", content_block={"type": "tool_use"})] * tools,
        _stream("message_delta", usage={"output_tokens": output}),
    ]


def _result(answer: str, **values: object) -> str:
    return json.dumps({"type": "result", "result": answer, "duration_ms": 2400, **values})


def _run(tmp_path: Path, name: str, number: int = 1, *, by_hand: bool = True) -> Run:
    command = tmp_path / name / "tool"
    return Run(name, number, tmp_path, command, by_hand, REPOSITORY, "/tmp/x", 4001, 4002)


def test_measure_uses_the_final_output_of_each_request() -> None:
    lines = [*_request((2, 100, 1000), 50, 2), *_request((3, 60, 1100), 10, 0), _result("done")]

    counts, answer, error = measure.measure(lines)

    assert (answer, error) == ("done", "")
    assert counts == {
        "requests": 2,
        "tool_calls": 2,
        "start_context": 1102,
        "context_added": 1163 + 10 - 1102,
        "input_tokens": 5,
        "cache_write_tokens": 160,
        "cache_read_tokens": 2100,
        "output_tokens": 60,
        "seconds": 2,
    }


@pytest.mark.parametrize(
    ("lines", "error"),
    [
        ([], "the agent did not finish"),
        ([_result("", is_error=True, subtype="limit")], "the agent failed: limit"),
    ],
)
def test_measure_reports_an_agent_that_failed(lines: list[str], error: str) -> None:
    assert measure.measure(lines)[2] == error


def test_the_page_shows_the_recorded_results() -> None:
    table = measure.report(measure.read(BENCHMARKS / "results.csv"))

    assert table in (BENCHMARKS / "RESULTS.md").read_text()


def test_the_quick_reference_comes_from_the_checkout(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/agent-quick-reference.md").write_text("Intro\n```markdown\nTEXT\n```\n")

    assert bench.read_instructions("quick-reference", tmp_path) == "TEXT"
    assert bench.read_instructions("quick-reference", REPOSITORY)


@pytest.mark.parametrize("name", TASKS)
def test_the_number_of_a_run_fixes_its_data(name: str, tmp_path: Path) -> None:
    first, again, other = (
        prepare(TASKS[name], _run(tmp_path / part, name, number), "TEXT")
        for part, number in (("a", 1), ("b", 1), ("c", 2))
    )

    assert first.expected == again.expected
    assert first.expected != other.expected
    assert all("TEXT" in prompt and "@" not in prompt for prompt in first.prompts)


def test_an_agent_with_diavlos_does_not_get_the_tmux_command(tmp_path: Path) -> None:
    prompt = prepare(TASKS["job"], _run(tmp_path, "job", by_hand=False), None).prompts[0]

    assert "Manage the session with Diavlos" in prompt
    assert "Read its guide first" in prompt


def test_the_steps_of_state_lead_to_the_end(tmp_path: Path) -> None:
    run = _run(tmp_path, "state")
    prepared = prepare(TASKS["state"], run, None)
    first = re.search(r"`(\S+/step1\.sh \w+)`", prepared.prompts[0])
    assert first
    script = f"""
        cd {run.project} && . ./env.sh && export CHANNEL=beta
        command='{first[1]}'
        while [ "$command" ]; do
            output=$($command 2>/dev/null)
            echo "$?"
            directory=$(echo "$output" | sed -n 's/.*cd to \\(.*\\), then run.*/\\1/p')
            command=$(echo "$output" | sed -n 's/.*then run //p')
            cd "${{directory:-.}}" || exit
        done
        echo "$output" | tail -n 1
    """

    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    codes = [str(code) for code in prepared.expected["codes"]]
    assert result.stdout.split() == [
        *codes,
        *f"done: final code {prepared.expected['final']}".split(),
    ]
    assert (run.directory / "audit").read_text().count("\n") == len(codes)


def test_check_names_each_wrong_value(tmp_path: Path) -> None:
    run = _run(tmp_path, "job")
    expected = prepare(TASKS["job"], run, None).expected
    answer = ", ".join(str(value) for name, value in expected.items() if name != "warnings")

    assert TASKS["job"].check(run, expected, answer) == ["warnings"]


@pytest.mark.parametrize(("is_right", "problems"), [(True, ""), (False, "exit status")])
def test_run_once_measures_and_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, is_right: bool, problems: str
) -> None:
    expected = prepare(TASKS["job"], _run(tmp_path / "other", "job"), None).expected
    answer = " ".join(
        str(value) for name, value in expected.items() if is_right or name != "exit status"
    )
    transcript = tmp_path / "transcript"
    transcript.write_text("\n".join([*_request((1, 2, 3), 4, 1), _result(answer)]))
    copy = "import pathlib,sys; print(pathlib.Path(sys.argv[1]).read_text())"
    monkeypatch.setattr(bench, "AGENT", (sys.executable, "-c", copy, str(transcript)))
    monkeypatch.setattr(bench, "_clean_up", lambda _: None)
    options = argparse.Namespace(
        out=tmp_path / "runs",
        checkout=REPOSITORY,
        commit="abc1234",
        model=None,
        max_usd=1,
        dry_run=False,
    )
    options.out.mkdir()

    rows = bench.run_once("job", "guide", 1, options)

    assert [(row.requests, row.output_tokens, row.diavlos, row.problems) for row in rows] == [
        (1, 4, "abc1234", problems)
    ]
    results = tmp_path / "results.csv"
    measure.append(results, rows)
    measure.append(results, rows)
    assert measure.read(results) == rows * 2


def test_the_license_server_answers_with_the_key() -> None:
    port = bench._free_port()

    with (
        bench._license_server(port, "secret"),
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as reply,
    ):
        assert reply.read() == b"secret"
