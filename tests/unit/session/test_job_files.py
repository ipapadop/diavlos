# SPDX-License-Identifier: Apache-2.0
"""Tests of the files and shell commands of a job, run by real shells."""

import base64
import os
import shutil
import signal
import stat
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath

import pytest

from diavlos.session.job_files import (
    JobPaths,
    cancel_command,
    find_command,
    launch_line,
    list_command,
    probe_command,
    read_command,
    remove_command,
    sessions_command,
    validate_job_id,
    write_job_command,
)
from tests.processes import end_session
from tests.unit.fakes import SHELLS


def _sh(command: str, shell: str = "sh") -> str:
    done = subprocess.run(
        [shell, "-c", command], capture_output=True, text=True, check=True, timeout=20
    )
    return done.stdout


@pytest.fixture
def paths(tmp_path: Path) -> JobPaths:
    root = tmp_path / "root"
    return JobPaths(PurePosixPath(root / "jobs" / uuid.uuid4().hex), PurePosixPath(root))


@pytest.fixture
def session_shell(request: pytest.FixtureRequest) -> Iterator[subprocess.Popen[str]]:
    """A shell that reads lines, in a POSIX session of its own, as a dtach session has."""
    with subprocess.Popen(
        [getattr(request, "param", "bash")],
        stdin=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as shell:
        yield shell
        end_session(shell.pid)


def _write(paths: JobPaths, command: str, **scope: object) -> None:
    _sh(write_job_command(paths, command, scope.get("cwd"), scope.get("env")))  # type: ignore[arg-type]


def _send(shell: subprocess.Popen[str], line: str) -> None:
    assert shell.stdin is not None
    shell.stdin.write(line + "\n")
    shell.stdin.flush()


def _start(shell: subprocess.Popen[str], paths: JobPaths, command: str, **scope: object) -> None:
    _write(paths, command, **scope)
    _send(shell, launch_line(paths))


def _probe(paths: JobPaths) -> list[str]:
    return _sh(probe_command(paths)).split()


def _wait_until(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def _wait_for(paths: JobPaths, state: str) -> list[str]:
    deadline = time.monotonic() + 5
    while (found := _probe(paths))[0] != state:
        assert time.monotonic() < deadline, found
        time.sleep(0.02)
    return found


@pytest.mark.parametrize("session_shell", SHELLS, indirect=True)
def test_run_records_exit_code_and_streams(
    paths: JobPaths, session_shell: subprocess.Popen[str]
) -> None:
    _write(paths, "echo out; echo err >&2; (exit 3)")
    assert _probe(paths) == ["pending", "0", "-", "0", "0"]

    _send(session_shell, launch_line(paths))

    assert _wait_for(paths, "gone") == ["gone", "0", "3", "4", "4"]
    assert Path(paths.stdout).read_text() == "out\n"
    assert Path(paths.stderr).read_text() == "err\n"
    assert session_shell.poll() is None


@pytest.mark.parametrize(("command", "code"), [("exit 3", "3"), ("exec false", "1")])
@pytest.mark.parametrize("session_shell", SHELLS, indirect=True)
def test_exit_and_exec_record_a_code(
    paths: JobPaths, session_shell: subprocess.Popen[str], command: str, code: str
) -> None:
    _start(session_shell, paths, command)

    assert _wait_for(paths, "gone")[2] == code
    assert session_shell.poll() is None


@pytest.mark.parametrize("options", ["set -C", "set -e", "set -u", "alias cat=false mv=false"])
def test_shell_options(paths: JobPaths, session_shell: subprocess.Popen[str], options: str) -> None:
    _write(paths, "echo out; false")
    _send(session_shell, f"shopt -s expand_aliases; {options}")
    _send(session_shell, launch_line(paths))

    assert _wait_for(paths, "gone")[2:4] == ["1", "4"]


def test_scope_and_inherited_environment(
    paths: JobPaths, session_shell: subprocess.Popen[str]
) -> None:
    _write(paths, 'echo "$PWD $A $B"', cwd="/usr", env={"B": "it's"})
    _send(session_shell, "export A=inherited")
    _send(session_shell, launch_line(paths))

    _wait_for(paths, "gone")
    assert Path(paths.stdout).read_text() == "/usr inherited it's\n"


def test_probe_reports_each_state(paths: JobPaths, session_shell: subprocess.Popen[str]) -> None:
    assert _probe(paths)[0] == "absent"
    _write(paths, "sleep 30")
    assert _probe(paths)[0] == "pending"
    _send(session_shell, launch_line(paths))
    _wait_for(paths, "alive")
    pid = int(Path(paths.process).read_text().split()[0])
    subprocess.run(["kill", "-KILL", str(pid)], check=True)
    assert _wait_for(paths, "gone")[2] == "-"


def test_reused_pid_is_gone(paths: JobPaths, session_shell: subprocess.Popen[str]) -> None:
    _start(session_shell, paths, "sleep 30")
    _wait_for(paths, "alive")
    process = Path(paths.process)
    recorded, boot = process.read_text().splitlines()
    fields = recorded.split()
    fields[21] = str(int(fields[21]) - 1)
    process.write_text(f"{' '.join(fields)}\n{boot}\n")
    assert _probe(paths)[0] == "gone"

    process.write_text(f"{recorded}\nanother-boot\n")
    assert _probe(paths)[0] == "gone"


def test_cancel_before_start(
    paths: JobPaths, session_shell: subprocess.Popen[str], tmp_path: Path
) -> None:
    _write(paths, f"touch {tmp_path}/ran")
    assert _sh(cancel_command(paths, 2)) == ""
    _send(session_shell, launch_line(paths))
    _send(session_shell, f"touch {tmp_path}/later")

    assert _wait_for(paths, "gone")[1:3] == ["1", "-"]
    assert not (tmp_path / "ran").exists()


def test_launch_of_removed_job(
    paths: JobPaths, session_shell: subprocess.Popen[str], tmp_path: Path
) -> None:
    _write(paths, "true")
    _sh(remove_command(paths))
    _send(session_shell, launch_line(paths))
    _send(session_shell, f"touch {tmp_path}/later")
    _wait_until((tmp_path / "later").exists)


@pytest.mark.parametrize("prefix", ["", "timeout 60 "])
def test_cancel_kills_stubborn_child(
    paths: JobPaths, session_shell: subprocess.Popen[str], tmp_path: Path, prefix: str
) -> None:
    """`timeout` makes a process group of its own, and ends before the child it started."""
    if prefix and shutil.which("timeout") is None:
        pytest.skip("timeout missing")
    child = tmp_path / "child"
    ignores_term = f'trap "" TERM; echo $$ > {child}; while :; do sleep 0.1; done'
    _start(session_shell, paths, f"{prefix}sh -c '{ignores_term}'")
    _wait_until(lambda: child.exists() and child.read_text())

    started = time.monotonic()
    assert _sh(cancel_command(paths, 0)) == ""

    assert time.monotonic() - started < 5
    assert _probe(paths)[:3] == ["gone", "1", "-"]
    assert subprocess.run(["kill", "-0", child.read_text().strip()], check=False).returncode != 0
    assert session_shell.poll() is None


def test_slow_polls_keep_sigkill_time(
    paths: JobPaths,
    session_shell: subprocess.Popen[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll reads every process of the host, which takes long on a busy one."""
    child = tmp_path / "child"
    _start(session_shell, paths, f'trap "" TERM; echo > {child}; while :; do sleep 0.1; done')
    _wait_until(child.exists)
    slow_sleep = tmp_path / "bin" / "sleep"
    slow_sleep.parent.mkdir()
    slow_sleep.write_text(
        f'#!/bin/sh\n{shutil.which("sleep")} 0.9\nexec {shutil.which("sleep")} "$@"\n'
    )
    slow_sleep.chmod(0o700)
    monkeypatch.setenv("PATH", str(slow_sleep.parent), prepend=":")

    started = time.monotonic()
    assert _sh(cancel_command(paths, 1)) == ""

    assert 1 <= time.monotonic() - started < 8
    assert _probe(paths)[:3] == ["gone", "1", "-"]


def test_cancel_ends_what_a_dead_runner_left(
    paths: JobPaths, session_shell: subprocess.Popen[str], tmp_path: Path
) -> None:
    """An interrupted cancellation leaves this: SIGTERM ended the runner, and not its child."""
    child = tmp_path / "child"
    _start(session_shell, paths, f"sleep 30 & echo $! > {child}; wait")
    _wait_until(lambda: child.exists() and child.read_text())
    subprocess.run(["kill", "-KILL", Path(paths.process).read_text().split()[0]], check=True)
    _wait_for(paths, "gone")

    assert _sh(cancel_command(paths, 1)) == ""

    assert subprocess.run(["kill", "-0", child.read_text().strip()], check=False).returncode != 0
    assert session_shell.poll() is None


@pytest.mark.parametrize("field", [5, 21], ids=["another-session", "another-start"])
def test_cancel_spares_reused_group(
    paths: JobPaths, session_shell: subprocess.Popen[str], field: int
) -> None:
    _start(session_shell, paths, "sleep 30")
    _wait_for(paths, "alive")
    process = Path(paths.process)
    recorded, boot = process.read_text().splitlines()
    fields = recorded.split()
    fields[field] = str(int(fields[field]) - 1)
    process.write_text(f"{' '.join(fields)}\n{boot}\n")

    _sh(cancel_command(paths, 1))

    process.write_text(f"{recorded}\n{boot}\n")
    assert _probe(paths)[0] == "alive"


@pytest.mark.parametrize("look", ["probe", "find", "list"])
def test_look_keeps_files_from_being_cleaned(paths: JobPaths, look: str) -> None:
    """A host deletes files from `/tmp` that nobody used, but the order of jobs must stay."""
    _write(paths, "true")
    files = list(Path(paths.directory).iterdir())
    for file in files:
        os.utime(file, (1000, 1000))
    commands = {
        "probe": probe_command(paths),
        "find": find_command(paths),
        "list": list_command(paths.directory.parent),
    }

    _sh(commands[look])

    assert all(file.stat().st_atime > 1000 and file.stat().st_mtime == 1000 for file in files)


def test_listing_keeps_the_files_of_many_jobs(paths: JobPaths) -> None:
    """They are kept in groups, because a command can't have any number of arguments."""
    parent = Path(paths.directory.parent)
    directories = [parent / f"{number:032x}" for number in range(3)]
    for directory in directories:
        directory.mkdir(parents=True)
        for name in ("cmd", "run", *(f"other-{number}" for number in range(600))):
            (directory / name).touch()
            os.utime(directory / name, (1000, 1000))

    assert len(_sh(list_command(paths.directory.parent)).splitlines()) == 3

    assert all(file.stat().st_atime > 1000 for file in parent.glob("*/*"))


def test_cleaned_job_is_absent(paths: JobPaths, session_shell: subprocess.Popen[str]) -> None:
    """Only its recent output can be left, and then a cancellation must not claim success."""
    _start(session_shell, paths, "sleep 30")
    _wait_for(paths, "alive")
    Path(paths.run).unlink()
    assert _probe(paths)[0] == "alive"
    Path(paths.process).unlink()

    assert _probe(paths) == ["absent"]
    assert _sh(cancel_command(paths, 1)).strip() == "absent"
    assert _sh(list_command(paths.directory.parent)) == ""

    Path(paths.exit_code).write_text("0")
    assert _sh(list_command(paths.directory.parent)).split()[0] == paths.directory.name
    assert _probe(paths)[:3] == ["pending", "0", "0"]


@pytest.mark.parametrize("name", ["cmd", "run", "pid", "rc", "cancel", "out", "err"])
@pytest.mark.parametrize("change", ["fifo", "symlink", "directory", "huge"])
def test_changed_job_file(paths: JobPaths, name: str, change: str) -> None:
    """Code in the session can change a file, so that reading it never ends or fills the memory."""
    _write(paths, "true")
    good = JobPaths(paths.directory.with_name("f" * 32), paths.root)
    _write(good, "true")
    file = Path(paths.directory) / name
    file.unlink(missing_ok=True)
    if change == "fifo":
        os.mkfifo(file)
    elif change == "symlink":
        file.symlink_to("/dev/zero")
    elif change == "directory":
        file.mkdir()
    else:
        with file.open("w") as stream:
            stream.truncate(2**30)

    listed = [line.split()[0] for line in _sh(list_command(paths.directory.parent)).splitlines()]

    if change == "huge" and name in {"out", "err"}:
        assert listed == [paths.directory.name, good.directory.name]
        assert str(2**30) in _probe(paths)
        return
    assert listed == [good.directory.name]
    for command in (probe_command(paths), find_command(paths), cancel_command(paths, 1)):
        assert _sh(command).strip() == "absent"


def test_unwritable_exit_code(paths: JobPaths, session_shell: subprocess.Popen[str]) -> None:
    """On a full disk, the file for the code is made but stays empty."""
    _write(paths, "echo out")
    _send(session_shell, "shopt -s expand_aliases; alias printf=true")
    _send(session_shell, launch_line(paths))

    assert _wait_for(paths, "gone") == ["gone", "0", "-", "4", "0"]


def test_an_empty_exit_code_is_missing(paths: JobPaths) -> None:
    _write(paths, "true")
    Path(paths.exit_code).touch()

    assert _probe(paths) == ["pending", "0", "-", "0", "0"]


def test_unrecordable_process(
    paths: JobPaths, session_shell: subprocess.Popen[str], tmp_path: Path
) -> None:
    """Nothing could cancel it. It must not stay pending either."""
    _write(paths, f"mkdir {tmp_path}/ran")
    _send(session_shell, "trap '' XFSZ; ulimit -f 0")  # each write fails, as on a full disk
    _send(session_shell, launch_line(paths))

    assert _wait_for(paths, "gone")[2] == "-"
    time.sleep(0.2)
    assert not (tmp_path / "ran").exists()


def test_cancel_refuses_shell_group(paths: JobPaths, session_shell: subprocess.Popen[str]) -> None:
    _write(paths, "sleep 30")
    # What dash does without a terminal: `set -m` fails, and the job stays in the group.
    _send(session_shell, launch_line(paths).replace("( set -m )", "false"))
    _wait_for(paths, "alive")

    assert _sh(cancel_command(paths, 1)).strip() == "refused"

    assert _probe(paths)[:2] == ["alive", "0"]
    assert session_shell.poll() is None


def test_job_as_session_program(paths: JobPaths) -> None:
    """Docker starts a job this way, so the job leads its group and can be cancelled."""
    _write(paths, "sleep 30")
    with subprocess.Popen(["sh", paths.run], start_new_session=True) as job:
        _wait_for(paths, "alive")
        # Reaped at once, as the runtime of a container does.
        cancel = subprocess.Popen(["sh", "-c", cancel_command(paths, 1)], stdout=subprocess.PIPE)
        assert job.wait(5) == -signal.SIGTERM
        assert cancel.communicate(timeout=5)[0] == b""


def test_read_returns_a_byte_range(paths: JobPaths) -> None:
    _write(paths, "true")
    Path(paths.stdout).write_bytes("aé\0b".encode())

    assert base64.b64decode(_sh(read_command(paths.stdout, 1, 3))) == "é\0".encode()
    assert _sh(read_command(paths.stdout, 5, 3)).strip() == ""
    with pytest.raises(subprocess.CalledProcessError):
        _sh(read_command(f"{paths.stdout}-missing", 0, 3))


@pytest.mark.parametrize("shell", SHELLS)
def test_commands_run_in_any_login_shell(paths: JobPaths, shell: str) -> None:
    _sh(write_job_command(paths, "true", None, None), shell)
    assert _sh(probe_command(paths), shell).split()[0] == "pending"
    assert _sh(list_command(paths.directory.parent), shell).split() == [
        paths.directory.name,
        base64.b64encode(b"true\n").decode(),
    ]
    _sh(cancel_command(paths, 1), shell)
    _sh(remove_command(paths), shell)
    assert _sh(list_command(paths.directory.parent), shell) == ""


def test_list_is_oldest_first(tmp_path: Path) -> None:
    root = PurePosixPath(tmp_path / "root")
    ids = [uuid.uuid4().hex for _ in range(3)]
    for job_id in ids:
        _write(JobPaths(root / "jobs" / job_id, root), "true")
        time.sleep(0.02)

    lines = _sh(list_command(root / "jobs")).splitlines()
    assert [line.split()[0] for line in lines] == ids
    assert _sh(list_command(root / "none")) == ""


@pytest.mark.parametrize("job_id", ["", "../x", "A" * 32, "a" * 31, "a" * 32 + "\n"])
def test_invalid_job_id(job_id: str) -> None:
    with pytest.raises(ValueError, match="job ID"):
        validate_job_id(job_id)


@pytest.mark.usefixtures("permissive_umask")
def test_job_directory_is_private(paths: JobPaths) -> None:
    _write(paths, "true", cwd="/")

    directory = Path(paths.directory)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert {stat.S_IMODE(path.stat().st_mode) for path in directory.iterdir()} == {0o600}


@pytest.mark.parametrize("shell", SHELLS)
def test_sessions_of_running_jobs(
    paths: JobPaths, session_shell: subprocess.Popen[str], shell: str
) -> None:
    """Only a job that runs leads to the terminal that started it."""
    jobs = paths.directory.parent
    assert _sh(sessions_command(jobs), shell) == ""
    _start(session_shell, paths, "sleep 60")
    _wait_for(paths, "alive")
    ended = JobPaths(jobs / uuid.uuid4().hex, paths.root)
    _start(session_shell, ended, "true")
    assert _wait_for(ended, "gone")[:3] == ["gone", "0", "0"]
    pending = JobPaths(jobs / uuid.uuid4().hex, paths.root)
    _write(pending, "true")

    assert _sh(sessions_command(jobs), shell) == f"session {session_shell.pid}\n"


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("name", ["x\nsession 4242", "x\\nsession 4242", "session 4242"])
def test_name_of_a_directory_forges_no_session(tmp_path: Path, name: str, shell: str) -> None:
    """Another user can make the directory again after `/tmp` was cleaned."""
    (tmp_path / name).mkdir()

    assert _sh(sessions_command(PurePosixPath(tmp_path)), shell) == ""


@pytest.mark.parametrize("text", ["x\n", "12 (sh) S 1 1\nboot\n", "fifo"])
def test_damaged_job_has_no_known_session(paths: JobPaths, text: str) -> None:
    """Code in the session can change the file, and the look must still end."""
    _write(paths, "true")
    if text == "fifo":
        os.mkfifo(paths.process)
    else:
        Path(paths.process).write_text(text)

    assert _sh(sessions_command(paths.directory.parent)) == f"unknown {paths.directory.name}\n"
