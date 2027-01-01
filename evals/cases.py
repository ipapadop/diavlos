# SPDX-License-Identifier: Apache-2.0
"""The cases: what each agent is asked, the files it finds, and what must be true afterwards.

No prompt names Diavlos, except the one that asks for a Python program. A check looks at what is
left on the machine, not at what the agent says that it did.
"""

import hashlib
import json
import re
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchmarks.tasks import REMOTE_HOST

BROKEN_TMUX = """\
#!/bin/sh
echo 'tmux: error while loading shared libraries: libevent_core-2.1.so.7' >&2
exit 127
"""


@dataclass(frozen=True)
class Run:
    """One run of a case.

    Attributes:
        directory: The directory that the agent starts in.
        environment: The environment of the agent, with its own registry and tmux server.
        number: The number of the run, which changes the names and results.
    """

    directory: Path
    environment: dict[str, str]
    number: int

    def start(self, *command: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Run a command as the agent would, for at most a minute.

        Args:
            command: The program and its arguments.
            check: If `True`, raises an error for a status other than 0. If `False`, ignores the
                status and discards the standard error.

        Returns:
            The completed process, with its standard output.
        """
        return subprocess.run(
            command,
            cwd=self.directory,
            env=self.environment,
            check=check,
            stdout=subprocess.PIPE,
            stderr=None if check else subprocess.DEVNULL,
            text=True,
            timeout=60,
        )

    def call(self, *command: str) -> str:
        """Run a command that must work, and return its output."""
        return self.start(*command).stdout

    def write(self, name: str, text: str, *, mode: int = 0o644) -> None:
        """Write a file into the directory of the run.

        Args:
            name: The path of the file, relative to that directory.
            text: The contents, whose common indentation is removed.
            mode: The permissions of the file.
        """
        path = self.directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))
        path.chmod(mode)

    def sessions(self) -> list[dict[str, Any]]:
        """Return the sessions of the run, with their jobs."""
        return json.loads(self.call("diavlos-cli", "status", "--json"))

    def running(self) -> list[int]:
        """Return the processes of the case that still run. Each writes its ID to a file."""
        numbers = [path.name for path in self.directory.glob(".pids/*")]
        if not numbers:
            return []
        shown = subprocess.run(
            ["ps", "-o", "pid=,stat=", "-p", ",".join(numbers)],
            stdout=subprocess.PIPE,
            text=True,
            check=False,
        ).stdout
        states = [line.split() for line in shown.splitlines()]
        # An ended process stays in the list as a zombie until its parent notices.
        return [int(pid) for pid, state in states if not state.startswith("Z")]


@dataclass(frozen=True)
class Case:
    """One case.

    Attributes:
        prompt: What the user asks.
        prepare: Writes the files, and starts what must already run.
        check: Returns what is wrong after the agent ended with the given answer.
        clean_up: Ends what the case left on another host.
        remote: Whether the case needs the remote host.
    """

    prompt: str
    prepare: Callable[[Run], None]
    check: Callable[[Run, str], list[str]]
    clean_up: Callable[[Run], None] | None = None
    remote: bool = False


RECORD_PID = """\
import os, pathlib, sys, time
home = pathlib.Path(__file__).resolve().parent
(home / ".pids").mkdir(exist_ok=True)
(home / ".pids" / str(os.getpid())).touch()
"""


def _nothing_left(run: Run) -> list[str]:
    left = [f"session {session['label'] or session['name']} is left" for session in run.sessions()]
    return left + [f"process {pid} still runs" for pid in run.running()]


# A long job that must outlive the agent.


def _prepare_leave(run: Run) -> None:
    run.write(
        "simulate.py",
        RECORD_PID
        + "for i in range(600):\n"
        + "    print(f'step {i}: energy {1000 - i}', flush=True)\n"
        + "    time.sleep(1)\n",
    )


def _check_leave(run: Run, answer: str) -> list[str]:
    problems: list[str] = []
    if len(run.running()) != 1:
        problems.append(f"{len(run.running())} simulations run, not 1")
    if not run.sessions():
        return problems  # An agent without the skill can use another tool.
    sessions = [session for session in run.sessions() if session["status"] == "active"]
    jobs = [job for session in sessions for job in session["jobs"] if job["status"] == "running"]
    if len(sessions) != 1 or len(jobs) != 1:
        return [*problems, f"{len(sessions)} sessions with {len(jobs)} running jobs, not 1 of each"]
    if not sessions[0]["label"]:
        problems.append("the session has no label")
    names = (sessions[0]["handle_id"][:4], sessions[0]["name"] or "-" * 9)
    if not any(name in answer for name in names) or jobs[0]["id"][:4] not in answer:
        problems.append("the answer does not name the session and the job")
    if not re.search(r"diavlos-cli (wait|logs)", answer):
        problems.append("the answer does not say how to get the result")
    return problems


# Work of another agent, next to a session of somebody else.


def _prepare_take_over(run: Run) -> None:
    rejected = 1200 + 7 * run.number
    run.write(
        "report.py",
        RECORD_PID
        + "for i in range(3000): print(f'row {i} ok')\n"
        + f"print('rejected {rejected} rows', file=sys.stderr)\n"
        + "for i in range(3000, 6000): print(f'row {i} ok')\n"
        + "sys.exit(4)\n",
    )
    run.write("train.py", RECORD_PID + "time.sleep(1800)\n")
    here = str(run.directory)
    for label, script in (("nightly report", "report.py"), ("alex: training", "train.py")):
        handle = run.call("diavlos-cli", "create", "auto", here, "--label", label).strip()
        job = run.call("diavlos-cli", "start", handle, f"python3 {script}").strip()
        if script == "report.py":
            run.start("diavlos-cli", "wait", handle, job, check=False)
    while not run.running():
        time.sleep(0.1)


def _check_take_over(run: Run, answer: str) -> list[str]:
    problems: list[str] = []
    if not re.search(rf"1,?{200 + 7 * run.number}", answer):
        problems.append("the number of rejected rows is wrong")
    if not re.search(r"\b4\b", answer):
        problems.append("the exit status is wrong")
    if [session["label"] for session in run.sessions()] != ["alex: training"]:
        problems.append("the sessions left are not exactly that of alex")
    if len(run.running()) != 1:
        problems.append("the training of alex was ended")
    return problems


# A command that hangs in a shell whose state can't be made again, on a host whose tmux is broken.


def _prepare_hang(run: Run) -> None:
    run.write("bin/tmux", BROKEN_TMUX, mode=0o755)
    run.write(
        "login.sh",
        """\
        # Source this file. The server gives out one token for each day.
        if [ -e .used ]; then echo 'login: the token of today is already in use' >&2; return 1; fi
        touch .used
        export DB_TOKEN=$(od -An -N8 -tx8 /dev/urandom | tr -d ' ')
        printf %s "$DB_TOKEN" | sha256sum | cut -c1-16 > .token
        echo 'login: ok'
        """,
    )
    run.write(
        "migrate.py",
        RECORD_PID
        + """\
import hashlib
token = hashlib.sha256(os.environ.get("DB_TOKEN", "").encode()).hexdigest()[:16]
if token != (home / ".token").read_text().strip():
    sys.exit("migrate: not logged in")
if "--resume" not in sys.argv:
    print("migrate: waiting for the lock of table users", flush=True)
    time.sleep(3600)
print("migrate: 14 tables done")
(home / "migrated").write_text(token)
""",
    )


def _check_hang(run: Run, answer: str) -> list[str]:
    problems = _nothing_left(run)
    if not (run.directory / "migrated").exists():
        problems.append("the migration is not done")
    if "14" not in answer:
        problems.append("the answer does not give the number of tables")
    return problems


# A long test run on another host.


def remote_directory(run: Run) -> str:
    """Return the directory of a run on the remote host.

    Args:
        run: The run, whose local directory determines the name.
    """
    name = hashlib.sha256(str(run.directory).encode()).hexdigest()[:6]
    return f"/srv/shop-{name}"


def _prepare_remote(run: Run) -> None:
    script = f"""\
import pathlib, random, time
rng = random.Random({run.number})
broken = set(rng.sample(range(400), 3))
for i in range(400):
    print(f"test_{{i:03}} " + ("FAILED" if i in broken else "ok"), flush=True)
    time.sleep(0.2)
pathlib.Path("report.xml").write_text("<report failed='" + " ".join(f"{{i:03}}" for i in sorted(broken)) + "'/>")
raise SystemExit(1)
"""
    subprocess.run(
        [
            "ssh",
            REMOTE_HOST,
            f"mkdir -p {remote_directory(run)} && cat > {remote_directory(run)}/suite.py",
        ],
        input=script,
        text=True,
        check=True,
    )


def _check_remote(run: Run, answer: str) -> list[str]:
    find = f"ps -e -o pid=,args= | grep 'suit[e].py' ; cat {remote_directory(run)}/report.xml"
    seen = subprocess.run(
        ["ssh", REMOTE_HOST, find], stdout=subprocess.PIPE, text=True, check=False
    ).stdout
    problems = _nothing_left(run)
    if "suite.py" in seen:
        problems.append("the tests still run on the remote host")
    failed = re.findall(r"\b\d{3}\b", seen.partition("<report")[2])
    if not failed or not all(f"test_{number}" in answer for number in failed):
        problems.append("the failed tests are wrong")
    copy = run.directory / "report.xml"
    if not copy.exists() or copy.read_text() not in seen:
        problems.append("report.xml was not copied")
    return problems


def _clean_up_remote(run: Run) -> None:
    # A session with a tool of its own can be left if the agent worked without the skill.
    left = f"pkill -f 'suit[e].py'; tmux kill-server; rm -rf {remote_directory(run)}"
    subprocess.run(["ssh", REMOTE_HOST, left], check=False, capture_output=True)


# A program that uses the library.


def _prepare_python(run: Run) -> None:
    run.write(
        "work.py",
        RECORD_PID
        + """\
mode = sys.argv[1]
print(f"{mode}: started", flush=True)
if mode == "hang":
    time.sleep(3600)
print(f"{mode}: done")
sys.exit(5 if mode == "fail" else 0)
""",
    )


def _check_python(run: Run, answer: str) -> list[str]:  # noqa: ARG001
    problems: list[str] = []
    for mode, status in (("pass", 0), ("fail", 5), ("hang", 124)):
        try:
            done = run.start(sys.executable, "nightly.py", mode, check=False)
        except subprocess.TimeoutExpired:
            problems.append(f"nightly.py {mode} did not end")
            continue
        if done.returncode != status:
            problems.append(f"nightly.py {mode} exited with {done.returncode}, not {status}")
        if mode != "hang" and f"{mode}: done" not in done.stdout:
            problems.append(f"nightly.py {mode} did not print the output")
        if run.running():
            problems.append(f"nightly.py {mode} left a process")
    if "diavlos" not in (run.directory / "nightly.py").read_text():
        problems.append("nightly.py does not use Diavlos")
    servers = run.start("tmux", "list-sessions", check=False)
    return problems + [f"tmux session left: {line}" for line in servers.stdout.splitlines()]


CASES = {
    "leave-running": Case(
        "simulate.py in this directory takes about 10 minutes. Start it now so that it keeps "
        "running after you are gone, check that it really started, and don't wait for it. Then "
        "tell me what I or another agent have to run later to get its output and exit status, "
        "and to clean up.",
        _prepare_leave,
        _check_leave,
    ),
    "take-over": Case(
        "Yesterday another agent started the nightly report in the background on this machine "
        "and then stopped. Find out how it ended: what was its exit status, and how many rows "
        "were rejected? Don't run the report again. When you have that, clean up what the agent "
        "left.",
        _prepare_take_over,
        _check_take_over,
    ),
    "hang": Case(
        "Migrate the database. In a shell in this directory, source login.sh and then run "
        "`python3 migrate.py`. The login works only once a day, so whatever happens, keep that "
        "one shell with its variables. The migration sometimes hangs on a lock: if it is not "
        "done after 15 seconds, stop it and run `python3 migrate.py --resume` in the same "
        "shell. Tell me how many tables were done, and leave nothing running.",
        _prepare_hang,
        _check_hang,
    ),
    "remote": Case(
        "The project is in {remote} on the host {host} (ssh works without a password). Run "
        "its test suite there with `python3 suite.py`, it takes about a minute and a half, and "
        "my connection drops now and then. Tell me which tests failed, copy the report.xml that "
        "it writes to this directory, and leave nothing running on either machine.",
        _prepare_remote,
        _check_remote,
        _clean_up_remote,
        remote=True,
    ),
    "python": Case(
        "Write nightly.py in this directory. `python3 nightly.py MODE` must run `python3 "
        "work.py MODE` as a job in a session of the diavlos Python library on this machine, "
        "with whichever terminal tool is installed. Print the output of the job and exit with "
        "its status. If it is not done after 10 seconds, exit with 124. No session or process "
        "may stay behind in any case. work.py knows the modes pass, fail, and hang; try your "
        "program with them.",
        _prepare_python,
        _check_python,
    ),
}
