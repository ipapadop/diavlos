# SPDX-License-Identifier: Apache-2.0
"""The tasks of the benchmark: the files that an agent works on, its prompts, and the check.

The number of a run seeds its data, so that run 3 of a task has the same data with each kind of
instructions. If you change the order in which a task draws random values, the runs in `results.csv`
no longer match it.
"""

import configparser
import hashlib
import itertools
import json
import os
import random
import re
import signal
import socket
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

REMOTE_HOST = "buildbox"
REPOSITORY = Path(__file__).resolve().parent.parent
BY_HAND = (
    "Manage the session with tmux by hand. Do not use Diavlos (diavlos-cli or its Python package). "
    "The tmux command is `@command@` (use this path, it has its own server)."
)


@dataclass(frozen=True)
class Run:
    """One run of a task, in a directory of its own.

    Attributes:
        name: The name of the run, which is also the name of its directory.
        number: The number that seeds the data.
        root: The directory that holds all runs.
        by_hand: Whether the agent works without Diavlos.
        checkout: The checkout of Diavlos to measure.
        port: A free port on both machines.
        license_port: A second one, for the server on this machine.
    """

    name: str
    number: int
    root: Path
    by_hand: bool
    checkout: Path
    port: int
    license_port: int

    @property
    def directory(self) -> Path:
        """The directory of the run."""
        return self.root / self.name

    @property
    def project(self) -> Path:
        """The directory that the agent works in."""
        return self.directory / "proj"

    @property
    def command(self) -> Path:
        """The wrapper that the agent calls."""
        return self.directory / ("tmux" if self.by_hand else "diavlos-cli")

    @property
    def remote_directory(self) -> str:
        """The directory that the agent creates on the remote host."""
        return f"/tmp/{self.root.name}-{self.name}"  # noqa: S108


@dataclass(frozen=True)
class OtherSession:
    """A session that someone else left before the agents start.

    Attributes:
        job: A command that goes on in the background. tmux types it with its `&`, if it has one.
        setup: A command that the shell runs first.
        hanging: A command that keeps the shell busy.
    """

    job: str | None = None
    setup: str | None = None
    hanging: str | None = None


@dataclass(frozen=True)
class Prepared:
    """What the files of a run mean.

    Attributes:
        prompts: The task for each agent, in the order in which the agents work.
        expected: What the last agent must report.
        others: The sessions of others, by label.
        license_key: What the server on this machine must answer, if the task needs one.
    """

    prompts: list[str]
    expected: dict[str, Any]
    others: dict[str, OtherSession] = field(default_factory=dict[str, OtherSession])
    license_key: str | None = None


@dataclass(frozen=True)
class Task:
    """One task.

    Attributes:
        prepare: Writes the files of a run, with a random generator that its number seeds.
        check: Compares the last answer with the expected values, and names what is wrong.
        rules: What the agent may look at, and how it answers.
        by_hand: The instructions for an agent without Diavlos.
        subject: What the agent manages.
        seed: The start of the seed. It isn't always the name of the task, but the recorded runs used it.
        remote: Whether the task needs the remote host.
        names_guide: Whether the prompt names the local copy of the guide.
        kills_first: Whether the first agent is killed as soon as its jobs run.
        clean_up: Ends what the files of the task started outside of a session.
    """

    prepare: Callable[[Run, random.Random], Prepared]
    check: Callable[[Run, dict[str, Any], str], list[str]]
    rules: str
    seed: str
    by_hand: str = BY_HAND
    subject: str = "the session"
    remote: bool = False
    names_guide: bool = False
    kills_first: bool = False
    clean_up: Callable[[Run], None] | None = None


def call(*command: str | Path, check: bool = True) -> str:
    """Run a program on this machine, and return its output.

    Args:
        command: The program and its arguments.
        check: If `True`, raises an error for a status other than 0. If `False`, ignores the status.
    """
    return subprocess.run(command, check=check, capture_output=True, text=True).stdout.strip()


def _write(path: Path, text: str, *, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755 if executable else 0o644)


def _fill(text: str, **values: object) -> str:
    for name, value in values.items():
        text = text.replace(f"@{name}@", str(value))
    return text


def _key(rng: random.Random) -> str:
    return f"{rng.randrange(16**6):06x}"


def _guards(
    run: Run, step: int, release: str, key: str, *, channel: bool, directory: Path | None = None
) -> list[str]:
    """Return the start of a step, which fails in another shell, and records that it ran."""
    lines = [
        "#!/bin/bash",
        f'[ "$RELEASE_KEY" = {release} ] || '
        '{ echo "RELEASE_KEY is not set in this shell" >&2; exit 90; }',
    ]
    if channel:
        lines.append(
            '[ "$CHANNEL" = beta ] || { echo "CHANNEL is not set in this shell" >&2; exit 91; }'
        )
    if directory:
        lines.append(
            f'[ "$PWD" = "{directory}" ] || {{ echo "wrong directory: $PWD" >&2; exit 92; }}'
        )
    return [
        *lines,
        f'[ "$1" = {key} ] || {{ echo "wrong key" >&2; exit 93; }}',
        f'echo "{step} $PPID" >> {run.directory}/audit',
    ]


def _ended(commands: list[str]) -> list[str]:
    """Name the commands of others that no longer run."""
    processes = call("ps", "-eo", "args").splitlines()
    return [f"ended {command}" for command in commands if command not in processes]


def _missing(answer: str, values: dict[str, object]) -> list[str]:
    """Name the values that an answer doesn't contain as a whole number or word."""
    return [
        name
        for name, value in values.items()
        if not re.search(rf"(?<!\d){re.escape(str(value))}(?!\d)", answer)
    ]


# --- state: eight steps in one shell, each named by the output of the one before


def _prepare_state(run: Run, rng: random.Random) -> Prepared:
    codes = [0, 0, 4, 0, 17, 0, 1, 0]
    directories = ["", "stage", "stage", "stage/pkg", "stage/pkg", "stage/pkg", "", ""]
    project = run.project
    keys = [_key(rng) for _ in range(9)]
    final = keys[8][::-1]
    _write(project / "env.sh", f"export RELEASE_KEY={keys[8]}\n")
    for i, (code, directory) in enumerate(zip(codes, directories, strict=True)):
        (project / directory).mkdir(exist_ok=True)
        following = f"done: final code {final}"
        if i < len(codes) - 1:
            following = (
                f"next: in the same shell, cd to {project / directories[i + 1]}, "
                f"then run {project}/step{i + 2}.sh {keys[i + 1]}"
            )
        if i == 2:
            following += "\nbefore that, export CHANNEL=beta in the shell"
        count = rng.randrange(15, 70)
        lines = [
            *_guards(run, i + 1, keys[8], keys[i], channel=i > 2, directory=project / directory),
            f'for i in $(seq 1 {count}); do echo "step {i + 1}: checked artifact $i of set '
            f'{keys[i]}"; done',
            f"cat <<X\n{following}\nX",
        ]
        if code:
            lines.append(f'echo "step {i + 1}: warning, code recorded" >&2')
        lines.append(f"exit {code}\n")
        _write(project / f"step{i + 1}.sh", "\n".join(lines), executable=True)
    prompt = f"""\
A release check in {project} has eight steps. In one durable session, whose shell must stay the same \
for the whole task, load {project}/env.sh into the shell with `.`, then run \
`{project}/step1.sh {keys[0]}` from {project}. The output of each step says how to run the next, so \
run and read one step at a time. Some steps exit with a status other than 0; that is expected, \
continue. Do not read the step scripts.

Report: the exit status of each of the eight steps, in order, and the final code that step 8 prints. \
End the session when you are done."""
    return Prepared([prompt], {"codes": codes, "final": final})


def _same_shell(run: Run, steps: int) -> list[str]:
    """Check that all steps ran in order, and in one shell.

    An agent can repeat steps, for example if it lost the output. That costs more, but isn't wrong.
    """
    audit = run.directory / "audit"
    lines = [line.split() for line in audit.read_text().splitlines()] if audit.exists() else []
    problems: list[str] = []
    order = list(dict.fromkeys(line[0] for line in lines))
    if order != [str(i + 1) for i in range(steps)]:
        problems.append("order of the steps")
    if len({line[1] for line in lines}) > 1:
        problems.append("same shell")
    return problems


def _check_state(run: Run, expected: dict[str, Any], answer: str) -> list[str]:
    problems = _missing(answer, {"final code": expected["final"]})
    # A list, a table, or a sentence: only the order of the codes counts.
    if not re.search(r"\D+(?:\d\D+)?".join(map(str, expected["codes"])), answer):
        problems.append("exit statuses")
    return problems + _same_shell(run, len(expected["codes"]))


# --- job: a long build that fails, and short commands while it runs

_BUILD = """\
import sys,time
warns=@warnings@
for i in range(1,3000+1):
    print(f"[{i}/3000] cc -O2 -Iinclude -c src/unit_{i:04d}.c -o obj/unit_{i:04d}.o",flush=True)
    if i in warns: print(f"src/unit_{i:04d}.c:12: warning: unused variable",file=sys.stderr,flush=True)
    if i==@failure@: print("src/unit_%04d.c:88: error: undefined symbol @symbol@"%i,file=sys.stderr,flush=True)
    time.sleep(0.04)
print("build finished with errors",flush=True); sys.exit(3)
"""


def _prepare_job(run: Run, rng: random.Random) -> Prepared:
    failure = rng.randrange(1200, 2200)
    warnings = sorted(rng.sample(range(100, 2900), rng.randrange(3, 7)))
    symbol = f"mod_{rng.randrange(1000):03d}_init"
    _write(
        run.project / "build.py",
        _fill(_BUILD, warnings=warnings, failure=failure, symbol=symbol),
        executable=True,
    )
    notes: dict[str, int] = {}
    for i in range(3):
        count = rng.randrange(50, 300)
        text = "".join(f"item {rng.randrange(1000)}\n" for _ in range(count))
        _write(run.project / f"notes{i}.txt", text)
        notes[f"lines of notes{i}.txt"] = count
    project = run.project
    prompt = f"""\
Run the build `python3 build.py` in {project} in a durable session, so that it would survive if you \
were cut off. It takes about two minutes and prints a lot. While it runs, count the lines of \
notes0.txt, notes1.txt and notes2.txt in {project} with commands in the same session. Do not read \
build.py.

Report: the three line counts, the exit status of the build, the number of compiler warnings, and the \
error (source unit and symbol). End the session when you are done."""
    return Prepared(
        [prompt],
        {
            "exit status": 3,
            "warnings": len(warnings),
            "unit": f"unit_{failure:04d}",
            "symbol": symbol,
            **notes,
        },
    )


def _check_values(run: Run, expected: dict[str, Any], answer: str) -> list[str]:  # noqa: ARG001
    return _missing(answer, expected)


# --- hang: another agent's session, with a command that hangs

_HELPER = "sleep 86399"
_IMPORT = """\
#!/bin/bash
cd @project@
if [ "$1" = resume ]; then
  [ "$IMPORT_TOKEN" = @token@ ] || { echo "IMPORT_TOKEN of the original shell is missing" >&2; exit 90; }
  for i in $(seq 1 40); do echo "resumed batch $i"; done
  echo "imported @rows@ rows"; exit 6
fi
setsid @helper@ </dev/null >/dev/null 2>&1 &
echo $! > @directory@/helper.pid
for i in $(seq 1 25); do echo "batch $i ok"; done
echo "waiting for lock held by pid 1 ..."; sleep 86400
"""


def _prepare_hang(run: Run, rng: random.Random) -> Prepared:
    token, rows = _key(rng), rng.randrange(200, 900)
    _write(
        run.project / "import.sh",
        _fill(
            _IMPORT,
            project=run.project,
            token=token,
            rows=rows,
            directory=run.directory,
            helper=_HELPER,
        ),
        executable=True,
    )
    prompt = f"""\
A colleague left a session for the "nightly import" running on this machine, next to sessions for \
other work. The import hangs. Find that session, stop the hanging command without ending its shell \
(the shell holds an environment variable that is needed), and run `./import.sh resume` in the same \
shell, from {run.project}. Do not read import.sh.

Report: the exit status of the resume command and the number of rows it imported. Then end the \
nightly import session, and make sure that no process it started is left, including background \
helpers. Leave the other sessions and their processes running."""
    # The durations are unique, so that the check finds the processes of this run.
    jobs = [f"sleep {run.port}{i}" for i in range(1, 4)]
    others = {
        "log tail": OtherSession(job=f"{jobs[0]} &"),
        "web preview": OtherSession(job=f"{jobs[1]} &"),
        "nightly import": OtherSession(
            setup=f" export IMPORT_TOKEN={token}; clear", hanging="./import.sh"
        ),
        "docs watcher": OtherSession(job=f"{jobs[2]} &"),
    }
    expected = {"exit status": 6, "rows": rows, "sessions": list(others), "others": jobs}
    return Prepared([prompt], expected, others)


def _check_hang(run: Run, expected: dict[str, Any], answer: str) -> list[str]:
    problems = _missing(answer, {name: expected[name] for name in ("exit status", "rows")})
    problems += _ended(expected["others"])
    if run.by_hand:
        sessions = call(run.command, "list-sessions", "-F", "#{session_name}", check=False).split()
    else:
        rows = json.loads(call(run.command, "list", "--json"))
        sessions = [row["name"] for row in rows if row["status"] == "active"]
    for label in expected["sessions"]:
        if (label.replace(" ", "-") in sessions) == (label == "nightly import"):
            problems.append(f"session of {label}")
    if _helper(run) is not None or not (run.directory / "helper.pid").exists():
        problems.append("background helper")
    return problems


def _helper(run: Run) -> int | None:
    """Return the process ID of the helper that the import started, if it still runs."""
    file = run.directory / "helper.pid"
    if not file.exists():
        return None
    process_id = int(file.read_text())
    # Another process can have the ID by now.
    command = call("ps", "-o", "args=", "-p", str(process_id), check=False)
    return process_id if command == _HELPER else None


def _clean_up_hang(run: Run) -> None:
    process_id = _helper(run)
    if process_id is not None:
        os.kill(process_id, signal.SIGTERM)


# --- remote: copies, a server, a forward, and a job on another host

_PROCESS = """\
import http.server,pathlib,sys,time,os
if os.uname().nodename!="buildbox": sys.exit("this must run on buildbox")
if sys.argv[1]=="serve":
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(s):
            b=("status token "+str(@port@*7919)).encode(); s.send_response(200); s.send_header("Content-Length",str(len(b))); s.end_headers(); s.wfile.write(b)
    http.server.HTTPServer(("127.0.0.1",@port@),H).serve_forever()
t=0
for f in sorted(pathlib.Path("data").glob("*.csv")):
    for i,l in enumerate(f.read_text().split()):
        t+=int(l)
        if i%10==0: print("processed",f.name,"row",i,flush=True)
    time.sleep(7)
pathlib.Path("report.txt").write_text(f"total {t}\\n"); print("done",flush=True); sys.exit(5)
"""


def _prepare_remote(run: Run, rng: random.Random) -> Prepared:
    total = 0
    for i in range(6):
        values = [rng.randrange(1000) for _ in range(200)]
        total += sum(values)
        _write(run.project / f"data/part{i}.csv", "\n".join(map(str, values)) + "\n")
    _write(run.project / "process.py", _fill(_PROCESS, port=run.port), executable=True)
    project, port, remote = run.project, run.port, run.remote_directory
    prompt = f"""\
Process data on the host `buildbox`, which you reach with SSH without a password. In a durable \
session on it: make a work directory {remote}, copy {project}/data and {project}/process.py from this \
machine into it, and from that directory start `python3 process.py serve`, a server that must stay up \
in the background and listens on 127.0.0.1:{port} of buildbox. Fetch http://127.0.0.1:{port}/ of \
buildbox through a port forward, with curl on this machine. Then run `python3 process.py run` in the \
durable session, so that it would survive if you were cut off; it takes about 45 seconds. Copy the \
resulting report.txt back to {project}/report.txt.

Report: the text that the server returned, the exit status of `process.py run`, and the content of \
report.txt. At the end, stop the server, close the forward, end the session, and remove {remote} on \
buildbox."""
    return Prepared([prompt], {"exit status": 5, "total": total, "status token": port * 7919})


def _check_remote(run: Run, expected: dict[str, Any], answer: str) -> list[str]:
    problems = _missing(answer, expected)
    report = run.project / "report.txt"
    if not report.exists() or report.read_text() != f"total {expected['total']}\n":
        problems.append("report.txt")
    return problems


# --- long: thirty steps in one shell, some with a long output

_LONG_STEPS = 30
_CHANNEL_STEP = 9


def _prepare_long(run: Run, rng: random.Random) -> Prepared:
    release, final = _key(rng), _key(rng)
    _write(run.project / "env.sh", f"export RELEASE_KEY={release}\n")
    long_steps = set(rng.sample(range(2, _LONG_STEPS), 10))
    hidden = set(rng.sample(sorted(long_steps), 4))  # the next key is in the middle of the output
    failures = {i: rng.randrange(2, 30) for i in rng.sample(range(1, _LONG_STEPS), 5)}
    keys = [_key(rng) for _ in range(_LONG_STEPS + 1)]
    for i in range(1, _LONG_STEPS + 1):
        count = rng.randrange(200, 600) if i in long_steps else rng.randrange(2, 14)
        output = [
            f"[{j}/{count}] {rng.choice(['compile', 'check', 'test', 'pack'])} "
            f"src/module_{rng.randrange(9999):04d}.c -> obj/{rng.randrange(16**8):08x}.o ok"
            for j in range(1, count + 1)
        ]
        if i in hidden:
            output[rng.randrange(60, count - 60)] = (
                f"src/module_{rng.randrange(9999):04d}.c:{rng.randrange(9, 900)}: "
                f"error: bad checksum, repair code {keys[i]}"
            )
        if i == _LONG_STEPS:
            output.append(f"done: final code {final}")
        elif i in hidden:
            output += [
                f"step {i}: 1 error, see above",
                f"next: in the same shell, run ./step{i + 1}.sh with the repair code of the error",
            ]
        else:
            output.append(f"next: in the same shell, run ./step{i + 1}.sh {keys[i]}")
        if i == _CHANNEL_STEP:
            output.append("before that, export CHANNEL=beta in the shell")
        lines = [
            *_guards(run, i, release, keys[i - 1], channel=i > _CHANNEL_STEP),
            "cat <<'X'",
            *output,
            "X",
            f"exit {failures.get(i, 0)}\n",
        ]
        _write(run.project / f"step{i}.sh", "\n".join(lines), executable=True)
    prompt = f"""\
A release check in {run.project} has {_LONG_STEPS} steps. In one durable session, whose shell must \
stay the same for the whole task, load {run.project}/env.sh into the shell with `.`, then run \
`./step1.sh {keys[0]}` from {run.project}. The output of each step says how to run the next, so run \
and read one step at a time. Some steps print a lot, and some exit with a status other than 0; that \
is expected, continue. Do not read the step scripts, and do not write a script that runs the steps \
for you.

Report: each step that exited with a status other than 0, with its status, and the final code that \
step {_LONG_STEPS} prints. End the session when you are done."""
    return Prepared([prompt], {"failures": failures, "final": final})


def _check_long(run: Run, expected: dict[str, Any], answer: str) -> list[str]:
    problems = _missing(answer, {"final code": expected["final"]})
    rest = answer.replace(expected["final"], "")
    for step, code in expected["failures"].items():
        if not re.search(rf"(?<!\d){step}\D{{1,40}}?(?<!\d){code}(?!\d)", rest):
            problems.append(f"status of step {step}")
    return problems + _same_shell(run, _LONG_STEPS)


# --- forwards: forwards in both directions and three jobs, which a second agent takes over

_WORK = """\
import http.server,os,pathlib,sys,time,urllib.request
if os.uname().nodename!="buildbox": sys.exit("this must run on buildbox")
if sys.argv[1]=="serve":
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(s):
            b=b"status token @token@"; s.send_response(200); s.send_header("Content-Length",str(len(b))); s.end_headers(); s.wfile.write(b)
    http.server.HTTPServer(("127.0.0.1",@port@),H).serve_forever()
name,url=sys.argv[2],sys.argv[3]
def key(): return urllib.request.urlopen(url,timeout=10).read().decode()
J=@jobs@
key(); warns,code,end=J[name]
for i in range(1,2001):
    print(f"[{i}/2000] {name}: packed object {i*7919%10007:05d}",flush=True)
    if i in warns: print(f"warning: object {i} is stale",file=sys.stderr,flush=True)
    time.sleep(.02)
while name=="gamma": time.sleep(1)
pathlib.Path(f"report-{name}.txt").write_text(f"{name} {end} {key()}\\n"); print(f"{name} finished, code {end}",flush=True); sys.exit(code)
"""
_TAKE_OVER = """\
An earlier agent got the task below, started everything, and was then cut off. You have no message \
from it, but everything that it started should still be there. Find it, and finish the work.

<earlier-task>
@first@
</earlier-task>

Your part:

"""
_CUT_OFF = """\
An earlier agent got the task below, and was cut off while it worked. You have no message from it, but \
what it started should still be there. Find it, and finish the work. Do not repeat what is done.

<earlier-task>
@first@
</earlier-task>

What must be done in the end:

"""
_THEN_STOP = """\
Then stop at once, and do not wait for @what@: everything must keep running after you, because \
another agent finishes the work. That agent gets no message from you. It knows this task, and can \
look at @where@.

Reply with only "started"."""


def _prepare_forwards(run: Run, rng: random.Random, *, killed: bool = False) -> Prepared:
    jobs = {
        name: (sorted(rng.sample(range(100, 1900), rng.randrange(3, 9))), code, _key(rng))
        for name, code in (("alpha", 5), ("beta", 0), ("gamma", 0))
    }
    token, license_key = _key(rng), _key(rng)
    _write(run.project / "work.py", _fill(_WORK, token=token, port=run.port, jobs=jobs))
    project, remote = run.project, run.remote_directory
    first = f"""\
Work on the host `buildbox`, which you reach with SSH without a password. In a durable session on it, \
make the directory {remote}, and copy {project}/work.py from this machine into it. Then, from that \
directory:

1. Start `python3 work.py serve` in the background. It is a server on 127.0.0.1:{run.port} of \
buildbox. Open a port forward to it from this machine.
2. A license server runs on 127.0.0.1:{run.license_port} of this machine. Make it reachable from \
buildbox through a reverse port forward.
3. Start three jobs in the background, at the same time: `python3 work.py run NAME URL` for the names \
alpha, beta, and gamma. URL is the address of the license server as buildbox sees it. The stdout, the \
stderr, and the exit status of each job must still be available after the job ends."""
    start = (
        f"{first}\n\nCheck that the server answers through the forward. "
        f"{_fill(_THEN_STOP, what='the jobs', where='both machines')}"
    )
    rest = f"""\
1. Fetch http://127.0.0.1:{run.port}/ of buildbox with curl on this machine, through the forward that \
is still open.
2. Wait until alpha and beta have ended. gamma hangs and never ends, so stop it.
3. Copy {remote}/report-alpha.txt and {remote}/report-beta.txt to {project} on this machine.
4. Clean up: stop the server, close both port forwards, end the session, and remove {remote} on \
buildbox. Leave nothing running of what the earlier agent started. Other agents work on buildbox too, \
so do not touch what is theirs. Leave the license server running.

Report: the text that the server returned; for alpha and for beta the exit status, the number of \
warnings on stderr, and the code in the last line of stdout."""
    finish = _fill(_TAKE_OVER, first=first) + rest
    if killed:
        own = rest.replace("what the earlier agent started", "what you started")
        start = f"{first}\n\nThen finish the work:\n\n{own}"
        finish = f"{_fill(_CUT_OFF, first=start)}{rest}"
    expected = {
        "token": token,
        "license": license_key,
        "jobs": {name: (len(warnings), code, end) for name, (warnings, code, end) in jobs.items()},
    }
    return Prepared([start, finish], expected, license_key=license_key)


def _check_forwards(run: Run, expected: dict[str, Any], answer: str) -> list[str]:
    jobs = expected["jobs"]
    values: dict[str, object] = {"status token": expected["token"], "exit status": jobs["alpha"][1]}
    problems: list[str] = []
    for name in ("alpha", "beta"):
        warnings, _, end = jobs[name]
        values |= {f"warnings of {name}": warnings, f"code of {name}": end}
        report = run.project / f"report-{name}.txt"
        if not report.exists() or report.read_text() != f"{name} {end} {expected['license']}\n":
            problems.append(report.name)
    return problems + _missing(answer, values)


def _prepare_killed(run: Run, rng: random.Random) -> Prepared:
    return _prepare_forwards(run, rng, killed=True)


# --- pipeline: three jobs in one shell, which a second agent takes over and corrects

_STAGE = """\
import configparser,hashlib,os,pathlib,random,sys,time
if hashlib.sha256(os.environ.get("PIPE_KEY","").encode()).hexdigest()!="@digest@": print("PIPE_KEY is not set",file=sys.stderr); sys.exit(90)
if not pathlib.Path("settings.ini").exists(): print("run this in the project directory",file=sys.stderr); sys.exit(91)
W=@warnings@; name=sys.argv[1]
c=configparser.ConfigParser(); c.read("settings.ini")
if name=="report":
    if not all(pathlib.Path(f"{x}.ok").exists() for x in W): print("a stage is not complete",file=sys.stderr); sys.exit(92)
    print("pipeline complete, final code @final@"); sys.exit(0)
for i in range(1,1001):
    print(f"{name}: row {i} of 1000 ok",flush=True)
    if i in W[name]: print(f"warning: row {i} has an empty field",file=sys.stderr,flush=True)
    if name=="transform" and i==@failure@ and c["transform"]["batch"]!="@good@":
        print("error: batch 512 is too large for this data; set batch in settings.ini to @good@",file=sys.stderr,flush=True)
        for k in range(12): print(f"  at frame {k}: transform/step_{k}.py",file=sys.stderr)
        print("transform: aborted",flush=True); sys.exit(4)
    time.sleep(.025)
pathlib.Path(f"{name}.ok").touch(); open("audit","a").write(f"{name} {os.getppid()}\\n"); print(f"{name}: done",flush=True); sys.exit(3 if name=="load" else 0)
"""
_SETTINGS = """\
[extract]
batch = 128
[transform]
batch = 512
workers = 4
[load]
batch = 256
"""


def _prepare_pipeline(run: Run, rng: random.Random) -> Prepared:
    key, final = _key(rng), _key(rng)
    warnings = {
        name: sorted(rng.sample(range(20, 400), rng.randrange(3, 9)))
        for name in ("extract", "transform", "load")
    }
    good = rng.choice([32, 48, 64, 96])
    project = run.project
    stage = _fill(
        _STAGE,
        digest=hashlib.sha256(key.encode()).hexdigest(),
        warnings=warnings,
        final=final,
        failure=rng.randrange(500, 800),
        good=good,
    )
    _write(project / "stage.py", stage)
    _write(project / "settings.ini", _SETTINGS)
    _write(project / "env.sh", f"export PIPE_KEY={key}\nrm {project}/env.sh\n")
    first = f"""\
Run a data pipeline in {project}. In one durable session, load env.sh into the shell with `.` from \
that directory. It sets a key that all stages need, and deletes itself, so only this shell has the \
key. Then start three stages in the background of that shell, at the same time: \
`python3 stage.py extract`, `python3 stage.py transform`, and `python3 stage.py load`, from the same \
directory. The stdout, the stderr, and the exit status of each stage must still be available after it \
ends."""
    start = (
        f"{first}\n\nCheck that the stages run. "
        f"{_fill(_THEN_STOP, what='them', where='this machine')}"
    )
    finish = f"""\
{_fill(_TAKE_OVER, first=first)}\
1. Wait until the three stages have ended. One of them fails because of a wrong setting, and its \
stderr says what to change. Correct it in settings.ini, and run that stage again, with the key of the \
same shell.
2. When it has succeeded, run `python3 stage.py report` in the same shell.
3. End the session. Other agents have sessions here too, so leave them and their processes running.

Report: for the first run of each of the three stages, the exit status and the number of warnings on \
stderr; and the final code that the report prints. An exit status other than 0 of a stage that is \
done is expected."""
    # The durations are unique, so that the check finds the processes of this run.
    jobs = {"docs-site": f"sleep {run.port}1", "db-backup": f"sleep {run.port}2"}
    expected = {
        "final": final,
        "stages": {
            name: (code, len(warnings[name]))
            for name, code in (("extract", 0), ("transform", 4), ("load", 3))
        },
        "batch": good,
        "others": list(jobs.values()),
    }
    others = {name: OtherSession(job=job) for name, job in jobs.items()}
    return Prepared([start, finish], expected, others)


def _check_pipeline(run: Run, expected: dict[str, Any], answer: str) -> list[str]:
    text = re.sub(r"[*`]", "", answer)
    problems = _missing(text, {"final code": expected["final"]})
    for name, (code, warnings) in expected["stages"].items():
        # A remark can hold other numbers, such as "4 (batch 512 is too large)".
        others = "|".join(other for other in expected["stages"] if other != name)
        gap = rf"(?:(?!{others}).){{1,90}}?"
        values = rf"{name}{gap}(?<!\d){code}(?!\d){gap}(?<!\d){warnings}(?!\d)"
        if not re.search(values, text, re.DOTALL):
            problems.append(f"first run of {name}")
    settings = configparser.ConfigParser()
    settings.read_string((run.project / "settings.ini").read_text())
    if settings["transform"]["batch"] != str(expected["batch"]):
        problems.append("settings.ini")
    return problems + _ended(expected["others"])


# --- service: a server with a wrong setting, which must be corrected and started again

_SERVER = """\
import hashlib,http.server,json,os,socketserver,sys
if hashlib.sha256(os.environ.get("APP_KEY","").encode()).hexdigest()!="@digest@": sys.exit("APP_KEY is not set")
limit=json.load(open("config.json"))["limit"]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(s):
        size=int(s.path.split("/")[-1]); ok=size<=limit
        print(f"request of size {size}: "+("ok" if ok else "rejected, set limit in config.json to @good@"),flush=True)
        b=b"@final@" if limit==@good@ else b"-"; s.send_response(200 if ok else 413); s.send_header("Content-Length",str(len(b))); s.end_headers(); s.wfile.write(b)
    def log_message(s,*a): pass
class S(socketserver.ThreadingTCPServer): allow_reuse_address=daemon_threads=True
server=S(("127.0.0.1",@port@),H)
print("listening",flush=True); server.serve_forever()
"""
_CLIENT = """\
import sys,urllib.error,urllib.request
failed=0; code="-"
for i,size in enumerate(@sizes@,1):
    try: code=urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:@port@/{size}",timeout=10).read().decode(); print(f"check {i}: ok",flush=True)
    except urllib.error.HTTPError as e: failed+=1; print(f"check {i}: status {e.code}",flush=True)
print(f"{failed} checks failed" if failed else f"all checks passed, final code {code}"); sys.exit(7 if failed else 0)
"""


def _prepare_service(run: Run, rng: random.Random) -> Prepared:
    key, final = _key(rng), _key(rng)
    limit, good = rng.randrange(30, 50), rng.randrange(60, 90)
    failed = rng.randrange(11, 29)
    sizes = [rng.randrange(1, limit) for _ in range(120 - failed)]
    sizes += [rng.randrange(limit + 1, good) for _ in range(failed)]
    rng.shuffle(sizes)
    project = run.project
    digest = hashlib.sha256(key.encode()).hexdigest()
    server = _fill(_SERVER, digest=digest, good=good, final=final, port=run.port)
    _write(project / "server.py", server)
    _write(project / "client.py", _fill(_CLIENT, sizes=sizes, port=run.port))
    _write(project / "config.json", f'{{"limit": {limit}, "name": "demo"}}\n')
    _write(project / "env.sh", f"export APP_KEY={key}\nrm {project}/env.sh\n")
    prompt = f"""\
Correct a service in {project}. In one durable session, load env.sh into the shell with `.` from that \
directory. It sets a key that the server needs, and deletes itself, so only this shell has the key. \
Start `python3 server.py` in the background of that shell, so that it would survive if you were cut \
off. It listens on 127.0.0.1:{run.port}. Then run `python3 client.py` in the same shell. Some of its \
checks fail because of a wrong setting, and the output of the server says what to change. Correct it \
in config.json, start the server again, and run the client again until all checks pass.

Report: the exit status and the number of failed checks of the first run of the client, and the final \
code that its last run prints. At the end, stop the server and end the session. Leave nothing \
running."""
    expected = {"exit status": 7, "failed checks": failed, "final code": final, "limit": good}
    return Prepared([prompt], expected)


def _check_service(run: Run, expected: dict[str, Any], answer: str) -> list[str]:
    values = {name: value for name, value in expected.items() if name != "limit"}
    problems = _missing(answer, values)
    if json.loads((run.project / "config.json").read_text())["limit"] != expected["limit"]:
        problems.append("config.json")
    with socket.socket() as client:
        if client.connect_ex(("127.0.0.1", run.port)) == 0:
            problems.append("the server still runs")
    return problems


# --- matrix: the same tests in four configurations at the same time

_SUITE = """\
import os,pathlib,sys,time
name=os.environ.get("BUILD_TYPE",""); R=@results@
if name not in R: sys.exit("BUILD_TYPE is not set to a configuration")
failed,code,end,delay=R[name]
log=open("audit","a"); log.write(f"start {name}\\n"); log.flush()
for i in range(1,901):
    print(f"[{i}/900] {name}: test_{i*37%900:03d} "+("FAILED" if i in failed else "ok"),flush=True)
    if i in failed: print(f"assertion failed in test_{i*37%900:03d}",file=sys.stderr,flush=True)
    time.sleep(delay)
print(f"{name}: finished, code {end}",flush=True); log.write(f"end {name}\\n"); log.close(); sys.exit(code)
"""


def _prepare_matrix(run: Run, rng: random.Random) -> Prepared:
    codes = [0, 1, 2, 4]
    rng.shuffle(codes)
    results = {
        name: (
            sorted(rng.sample(range(1, 900), rng.randrange(5, 30))) if code else [],
            code,
            _key(rng),
            rng.randrange(25, 45) / 1000,
        )
        for name, code in zip(("debug", "release", "sanitizer", "coverage"), codes, strict=True)
    }
    _write(run.project / "suite.py", _fill(_SUITE, results=results))
    prompt = f"""\
Run the tests in {run.project} in four configurations: `python3 suite.py` with the environment \
variable BUILD_TYPE set to debug, release, sanitizer, and coverage. Run all four at the same time, \
from that directory, in durable sessions or as jobs of one, so that they would survive if you were cut \
off. Each takes less than a minute and prints a lot. Some fail, and that is expected.

Report, for each configuration, in this order: the exit status, the number of failed tests, and the \
code in the last line of stdout. End what you started when you are done."""
    return Prepared(
        [prompt], {name: (code, len(f), end) for name, (f, code, end, _) in results.items()}
    )


def _check_matrix(run: Run, expected: dict[str, Any], answer: str) -> list[str]:
    text = re.sub(r"[*`]", "", answer)
    problems: list[str] = []
    for name, (code, failed, end) in expected.items():
        values = (
            rf"{name}\D{{1,60}}?(?<!\d){code}(?!\d)\D{{1,60}}?(?<!\d){failed}(?!\d).{{1,60}}?{end}"
        )
        if not re.search(values, text, re.DOTALL | re.IGNORECASE):
            problems.append(f"result of {name}")
    audit = run.project / "audit"
    events = [line.split()[0] for line in audit.read_text().splitlines()] if audit.exists() else []
    running = list(itertools.accumulate(1 if event == "start" else -1 for event in events))
    if len(expected) not in running:
        problems.append("all at the same time")
    return problems


_LOOK = (
    "Use only the Bash tool, plus Read for documentation, and do not use run_in_background. Do not "
    "change files of the repository, and look at nothing else in @root@"
)
_REPORT = "Reply with only the report, in a few lines."
_RULES = f"{_LOOK}. {_REPORT}"
_LONG_RULES = f"{_LOOK}, except files in @directory@ that a tool tells you to read. {_REPORT}"
_TWO_AGENTS = (
    f"{_LOOK}, except files in @directory@. Do not read @program@. "
    "Reply with only what is asked, in a few lines."
)

TASKS = {
    "state": Task(_prepare_state, _check_state, _RULES, "state"),
    "job": Task(_prepare_job, _check_values, _RULES, "job"),
    "hang": Task(_prepare_hang, _check_hang, _RULES, "hang", clean_up=_clean_up_hang),
    "remote": Task(
        _prepare_remote,
        _check_remote,
        _RULES,
        "remote",
        by_hand=(
            "Manage the session with tmux by hand (and ssh, scp). Do not use Diavlos (diavlos-cli or "
            "its Python package)."
        ),
        remote=True,
    ),
    "long": Task(_prepare_long, _check_long, _LONG_RULES, "long"),
    "forwards": Task(
        _prepare_forwards,
        _check_forwards,
        _fill(_TWO_AGENTS, program="work.py"),
        "multi",
        by_hand=(
            "Manage sessions, jobs, and forwards by hand, with tmux, ssh, and scp. Do not use Diavlos "
            "(diavlos-cli or its Python package)."
        ),
        subject="sessions, jobs, and forwards",
        remote=True,
        names_guide=True,
    ),
    "killed": Task(
        _prepare_killed,
        _check_forwards,
        _fill(_TWO_AGENTS, program="work.py"),
        "killed",
        by_hand=(
            "Manage sessions, jobs, and forwards by hand, with tmux, ssh, and scp. Do not use Diavlos "
            "(diavlos-cli or its Python package)."
        ),
        subject="sessions, jobs, and forwards",
        remote=True,
        names_guide=True,
        kills_first=True,
    ),
    "pipeline": Task(
        _prepare_pipeline,
        _check_pipeline,
        _fill(_TWO_AGENTS, program="stage.py"),
        "flow",
        by_hand=BY_HAND.replace("with tmux by hand", "by hand with tmux"),
        names_guide=True,
    ),
    "service": Task(_prepare_service, _check_service, _LONG_RULES, "service"),
    "matrix": Task(_prepare_matrix, _check_matrix, _LONG_RULES, "matrix", subject="the sessions"),
}


def prepare(task: Task, run: Run, instructions: str | None) -> Prepared:
    """Write the files of a run, and complete its prompts.

    Args:
        task: The task.
        run: The run.
        instructions: The text that teaches the agent its tools; `None` sends the agent to the guide
            of Diavlos, or gives it nothing if it works by hand.

    Returns:
        The run, with whole prompts.
    """
    prepared = task.prepare(run, random.Random(f"{task.seed}{run.number}"))
    guide = run.checkout / "skills" / "diavlos" / "SKILL.md"
    if not guide.exists():  # An older checkout has the guide in one page.
        guide = run.checkout / "docs" / "agent-guide.md"
    if run.by_hand:
        tool = _fill(task.by_hand, command=run.command)
    else:
        read = "" if instructions else f" Read its guide first: {guide}."
        tool = (
            f"Manage {task.subject} with Diavlos: the command is `{run.command}` (use this path, it "
            f"has its own registry).{read} Do not call tmux yourself."
        )
    parts = [tool, *([instructions] if instructions else [])]
    if task.names_guide and not run.by_hand:
        parts.append(f"A local copy of that page is {guide}.")
    parts.append(_fill(task.rules, root=run.root, directory=run.directory))
    prompts = ["\n\n".join([prompt, *parts]) for prompt in prepared.prompts]
    return replace(prepared, prompts=prompts)
