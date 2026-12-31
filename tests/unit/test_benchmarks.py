# SPDX-License-Identifier: Apache-2.0
import argparse
import dataclasses
import json
import re
import subprocess
import sys
import threading
import time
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
    return Run(name, number, tmp_path, by_hand, REPOSITORY, 4001, 4002)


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
    rows = measure.read(BENCHMARKS / "results.csv")
    page = (BENCHMARKS / "RESULTS.md").read_text()

    assert measure.summary(rows) in page
    assert measure.report(rows) in page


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


@pytest.mark.parametrize(
    ("steps", "shells", "problems"),
    [
        ([1, 2, 3, 4, 5, 6, 7, 8], {1}, []),
        ([1, 2, 2, 3, 4, 5, 6, 7, 8], {1}, []),
        ([1, 2, 3, 1, 2, 3, 4, 5, 6, 7, 8], {1}, []),
        ([1, 3, 2, 4, 5, 6, 7, 8], {1}, ["order of the steps"]),
        ([1, 2, 3, 4, 5, 6, 7, 8], {1, 2}, ["same shell"]),
    ],
)
def test_a_repeated_step_is_not_wrong(
    tmp_path: Path, steps: list[int], shells: set[int], problems: list[str]
) -> None:
    run = _run(tmp_path, "state")
    expected = prepare(TASKS["state"], run, None).expected
    order = sorted(shells)
    lines = [f"{step} {order[i % len(order)]}" for i, step in enumerate(steps)]
    (run.directory / "audit").write_text("\n".join(lines))

    answer = f"{expected['codes']} {expected['final']}"
    assert TASKS["state"].check(run, expected, answer) == problems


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
    monkeypatch.setattr(bench, "_clean_up", lambda *_: None)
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

    assert [
        (row.requests, row.output_tokens, row.model, row.diavlos, row.problems) for row in rows
    ] == [(1, 4, "default", "abc1234", problems)]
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


def test_a_run_never_reaches_the_tmux_server_of_the_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMUX", "/tmp/tmux-0/default,1,0")
    monkeypatch.setattr(bench.shutil, "which", lambda _: "/usr/bin/env")
    run = _run(tmp_path, "job")
    bench._write_command(run)

    environment = bench._environment(run)
    seen = subprocess.run([run.command], capture_output=True, text=True, check=True).stdout

    assert "TMUX" not in environment
    assert environment["TMUX_TMPDIR"] == str(run.directory / "tmux.d")
    assert "TMUX=" not in seen
    assert f"TMUX_TMPDIR={run.directory}/tmux.d" in seen


def test_measure_ignores_a_line_that_was_cut_off() -> None:
    request = _request((1, 2, 3), 4, 1)

    counts, _, error = measure.measure([*request, '{"type": "stre'])

    assert (counts["requests"], error) == (1, "the agent did not finish")
    with pytest.raises(json.JSONDecodeError):
        measure.measure(['{"type": "stre', *request])


def test_report_compares_only_correct_runs() -> None:
    row = measure.Row("job", "tmux", "m", "-", 1, 1, 4, 3, 0, 0, 1000, 0, 0, 0, 9)
    ours = dataclasses.replace(row, instructions="guide", diavlos="abc1234", input_tokens=2000)
    failed = dataclasses.replace(row, run=2, input_tokens=10, problems="rows")

    table = measure.report([row, failed, ours])

    assert "| tmux | - | 100 (100 to 100) |" in table
    assert "| 1 of 2 |" in table
    assert "+100%" in table
    assert "| tmux | - | - |  | - |" in measure.report([failed])


def test_a_check_that_fails_keeps_the_counts(tmp_path: Path) -> None:
    run = _run(tmp_path, "flow")
    prepared = prepare(TASKS["pipeline"], run, None)
    (run.project / "settings.ini").unlink()

    assert bench._check(TASKS["pipeline"], run, prepared, "") == [
        "the check failed: FileNotFoundError"
    ]


@pytest.mark.parametrize("by_hand", [True, False])
@pytest.mark.parametrize(
    ("left", "problems"),
    [
        (("log-tail", "web-preview", "docs-watcher"), []),
        (("log-tail", "web-preview"), ["session of docs watcher"]),
        (
            ("log-tail", "web-preview", "docs-watcher", "nightly-import"),
            ["session of nightly import"],
        ),
    ],
)
def test_hang_checks_the_sessions_of_others(
    tmp_path: Path, left: tuple[str, ...], problems: list[str], *, by_hand: bool
) -> None:
    run = _run(tmp_path, "hang", by_hand=by_hand)
    expected = prepare(TASKS["hang"], run, None).expected
    rows = json.dumps([{"name": name, "status": "active"} for name in left])
    output = "\n".join(left) if by_hand else rows
    run.command.write_text(f"#!/bin/sh\ncat <<'X'\n{output}\nX\n")
    run.command.chmod(0o755)
    (run.directory / "helper.pid").write_text("999999999")

    ended = [f"ended {command}" for command in expected["others"]]
    assert TASKS["hang"].check(run, expected, f"6, {expected['rows']}") == ended + problems


@pytest.mark.parametrize(
    ("section", "text", "is_right"),
    [
        ("transform", "batch={}", True),
        ("transform", "batch = {}", True),
        ("transform", "batch = 1\n# batch = {}", False),
        ("load", "batch = {}", False),
    ],
)
def test_pipeline_reads_the_setting(
    tmp_path: Path, section: str, text: str, *, is_right: bool
) -> None:
    run = _run(tmp_path, "flow")
    expected = prepare(TASKS["pipeline"], run, None).expected
    settings = {"transform": "batch = 512", "load": "batch = 256"}
    settings[section] = text.format(expected["batch"])
    lines = "\n".join(f"[{name}]\n{value}" for name, value in settings.items())
    (run.project / "settings.ini").write_text(lines)

    problems = TASKS["pipeline"].check(run, expected, "")

    assert ("settings.ini" not in problems) == is_right


def test_no_agent_starts_without_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(bench, "run_once", lambda *_: pytest.fail("a run started"))

    assert (
        bench.main(["run", "job", "--checkout", str(tmp_path), "--out", str(tmp_path / "o")]) == 1
    )
    assert "uv sync" in capsys.readouterr().err


def test_an_interrupt_starts_no_more_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[int] = []

    def run_once(
        _task: str, _instructions: str, number: int, _options: object
    ) -> list[measure.Row]:
        started.append(number)
        if number == 1:
            raise KeyboardInterrupt
        time.sleep(0.2)
        return []

    monkeypatch.setattr(bench, "run_once", run_once)
    arguments = ["--instructions", "tmux", "--runs", "20", "--parallel", "1"]

    with pytest.raises(KeyboardInterrupt):
        bench.main(["run", "job", *arguments, "--out", str(tmp_path / "o")])

    assert len(started) < 5


def test_report_compares_each_model_with_its_own_baseline() -> None:
    row = measure.Row("job", "tmux", "a", "-", 1, 1, 4, 3, 0, 0, 1000, 0, 0, 0, 9)
    rows = [
        row,
        dataclasses.replace(row, instructions="guide", diavlos="abc1234", input_tokens=1100),
        dataclasses.replace(row, model="b", input_tokens=2000),
    ]

    table = measure.report(rows)

    assert "### job, model a" in table
    assert "### job, model b" in table
    assert "+10%" in table


@pytest.mark.parametrize("is_killed", [True, False])
def test_the_first_agent_is_killed_with_its_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, is_killed: bool
) -> None:
    monkeypatch.setattr(bench.agents, "KILL_SECONDS", 0)
    child = "import subprocess; subprocess.run(['sleep', '61234'])" if is_killed else ""
    monkeypatch.setattr(bench, "AGENT", (sys.executable, "-c", child))
    run = _run(tmp_path, "killed")
    run.directory.mkdir()
    prompt = tmp_path / "prompt"
    prompt.write_text("text")
    event = threading.Event()
    threading.Timer(0.5, event.set).start()

    lines = bench._run_agent(run, prompt, 1, argparse.Namespace(max_usd=1, model=None), event)

    assert lines == []
    assert "sleep 61234" not in bench.call("ps", "-eo", "args").splitlines()


def test_the_license_server_sees_that_all_jobs_started() -> None:
    port = bench._free_port()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    with bench._license_server(port, "secret") as all_started:
        for _ in range(bench.JOBS):
            assert not all_started.is_set()
            opener.open(f"http://127.0.0.1:{port}/", timeout=5).close()
        assert all_started.is_set()


def test_service_can_be_corrected(tmp_path: Path) -> None:
    run = dataclasses.replace(_run(tmp_path, "service"), port=bench._free_port())
    expected = prepare(TASKS["service"], run, None).expected
    script = """
        . ./env.sh
        for step in first second; do
            python3 server.py > $step.log & server=$!
            until grep -q listening $step.log; do sleep 0.1; done
            python3 client.py; echo "status $?"
            good=$(sed -n 's/.*json to //p' $step.log | head -n 1)
            [ "$good" ] && echo "{\\"limit\\": $good}" > config.json
            kill $server; wait $server
        done
    """
    environment = bench._environment(run)

    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        cwd=run.project,
        env=environment,
    )

    assert f"{expected['failed checks']} checks failed\nstatus 7" in result.stdout
    assert f"final code {expected['final code']}\nstatus 0" in result.stdout
    assert TASKS["service"].check(run, expected, result.stdout) == []


def test_matrix_must_run_at_the_same_time(tmp_path: Path) -> None:
    run = _run(tmp_path, "matrix")
    expected = prepare(TASKS["matrix"], run, None).expected
    answer = "\n".join(
        f"| **{name}** | {code} | {failed} | `{end}` |"
        for name, (code, failed, end) in expected.items()
    )
    starts, ends = ([f"{kind} {name}" for name in expected] for kind in ("start", "end"))
    problems = []
    in_turn = [*starts[:1], *ends[:1], *starts[1:], *ends[1:]]
    for lines in (starts + ends, in_turn, in_turn + starts + ends):
        (run.project / "audit").write_text("\n".join(lines))
        problems.append(TASKS["matrix"].check(run, expected, answer))

    assert problems == [[], ["all at the same time"], []]
    assert TASKS["matrix"].check(run, expected, "")[0] == "result of debug"


@pytest.mark.parametrize(("change", "problems"), [(0, []), (1, ["first run of transform"])])
def test_pipeline_accepts_a_remark_with_a_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: int, problems: list[str]
) -> None:
    monkeypatch.setattr("benchmarks.tasks._ended", lambda _: [])
    run = _run(tmp_path, "flow")
    expected = prepare(TASKS["pipeline"], run, None).expected
    (run.project / "settings.ini").write_text(f"[transform]\nbatch = {expected['batch']}\n")
    counts = {name: count for name, (_, count) in expected["stages"].items()}
    answer = f"""
        | extract | 0 | {counts["extract"]} |
        | transform | 4 (failed: batch 512 too large) | {counts["transform"] + change * 10} |
        | load | 3 (`load: done`) | {counts["load"]} |
        Final code: {expected["final"]}"""

    assert TASKS["pipeline"].check(run, expected, answer) == problems
