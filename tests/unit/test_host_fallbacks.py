# SPDX-License-Identifier: Apache-2.0
"""The commands for a host without the programs of Linux.

The tests of the sessions and jobs run them on macOS.
"""

import os
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from diavlos import host_fallbacks
from diavlos.exceptions import TransportError
from diavlos.runtime.process_sessions import ProcessSessions
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.transport import LocalTransport
from tests.processes import linux_commands
from tests.unit.fakes import SHELLS

needs_perl = pytest.mark.skipif(
    not Path(host_fallbacks.PERL).exists(), reason=f"{host_fallbacks.PERL} missing"
)


@needs_perl
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("command", "status"),
    [
        ("timeout 0.2 sleep 5", 124),
        # A process that the command started must not hold the output open.
        ("timeout 0.2 sh -c 'sleep 5; :'", 124),
        ("timeout 5 sh -c 'exit 3'", 3),
        ("timeout 5 sh -c 'kill -KILL $$'", 128 + 9),
        ("timeout 5 no-such-program", 127),
        # As with GNU `timeout`, `SIGKILL` also ends the program that limits the time.
        ("timeout -sKILL 0.2 sh -c 'trap \"\" TERM; sleep 5; :'", 128 + 9),
        ("timeout -sINT 0.2 sleep 5", 124),
        ("timeout -sKILL 5 sh -c 'exit 3'", 3),
    ],
)
def test_timeout_fallback(tmp_path: Path, shell: str, command: str, status: int) -> None:
    for name in ("sh", "sleep"):
        (tmp_path / name).symlink_to(str(shutil.which(name)))

    done = subprocess.run(
        [str(shutil.which(shell)), "-c", host_fallbacks.timeout_fallback("timeout") + command],
        check=False,
        capture_output=True,
        env={"PATH": str(tmp_path)},
        timeout=4,
    )

    assert done.returncode == status


@needs_perl
@pytest.mark.parametrize("shell", SHELLS)
def test_perl_settings_of_the_user(tmp_path: Path, shell: str) -> None:
    """They can load modules for another Perl, and still belong to the command."""
    (tmp_path / "Time").mkdir()
    (tmp_path / "Time" / "HiRes.pm").write_text("die 'for another Perl';")
    for name in ("sh", "sleep"):
        (tmp_path / name).symlink_to(str(shutil.which(name)))
    command = """timeout 5 sh -c 'echo "$PERL5LIB $PERL5OPT ${PERL_UNICODE-unset}"'"""

    done = subprocess.run(
        [str(shutil.which(shell)), "-c", host_fallbacks.timeout_fallback("timeout") + command],
        check=True,
        capture_output=True,
        env={"PATH": str(tmp_path), "PERL5LIB": str(tmp_path), "PERL5OPT": "-MNo::Such -w"},
        text=True,
    )

    assert done.stdout == f"{tmp_path} -MNo::Such -w unset\n"


@needs_perl
def test_timeout_fallback_passes_signals_on() -> None:
    program = host_fallbacks._perl(
        host_fallbacks._TIMEOUT, "30", "sh", "-c", shlex.quote("echo; exec sleep 30")
    )
    with subprocess.Popen(shlex.split(program), stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        process.stdout.readline()
        process.terminate()

        assert process.wait(timeout=5) == 128 + signal.SIGTERM


@needs_perl
@pytest.mark.parametrize("before", ["for my $name", "POSIX::sigsuspend"])
def test_timeout_fallback_keeps_an_early_signal(before: str) -> None:
    """A signal can arrive before the handlers are set, or just before the program waits."""
    assert host_fallbacks._TIMEOUT.count(before) == 1
    slow = host_fallbacks._TIMEOUT.replace(before, f"select(undef, undef, undef, 0.5); {before}")
    program = host_fallbacks._perl(slow, "30", "sh", "-c", shlex.quote("echo; exec sleep 30"))
    with subprocess.Popen(shlex.split(program), stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        process.stdout.readline()
        process.terminate()

        assert process.wait(timeout=5) == 128 + signal.SIGTERM
        assert select.select([process.stdout], [], [], 5)[0], "the command still runs"
        assert process.stdout.read() == b""


@needs_perl
def test_timeout_fallback_unblocks_signals_for_the_command() -> None:
    """Otherwise the command could not be interrupted."""
    script = "import signal; print(signal.pthread_sigmask(signal.SIG_BLOCK, []))"
    program = host_fallbacks._perl(
        host_fallbacks._TIMEOUT, "30", sys.executable, "-c", shlex.quote(script)
    )
    done = subprocess.run(shlex.split(program), check=True, capture_output=True, text=True)

    assert done.stdout == "set()\n"


def test_installed_timeout_is_used(tmp_path: Path) -> None:
    (tmp_path / "timeout").write_text("#!/bin/sh\nexit 42\n")
    (tmp_path / "timeout").chmod(0o700)

    done = subprocess.run(
        ["/bin/sh", "-c", host_fallbacks.timeout_fallback("timeout") + "timeout 1 true"],
        check=False,
        env={"PATH": str(tmp_path)},
    )

    assert done.returncode == 42


@pytest.mark.skipif(sys.platform != "darwin", reason="asks the kernel of macOS")
def test_catches_interrupt() -> None:
    """Python catches `SIGINT`, and `sleep` leaves it at its default."""

    def catches(pid: int) -> bool:
        command = host_fallbacks.catches_interrupt_command(str(pid), with_proc=":")
        return subprocess.run(["sh", "-c", command], check=False).returncode == 0

    with subprocess.Popen(["sleep", "30"]) as sleeping:
        try:
            assert catches(os.getpid())
            assert not catches(sleeping.pid)
        finally:
            sleeping.kill()


def test_configured_timeout_has_no_fallback() -> None:
    assert host_fallbacks.timeout_fallback("/opt/bin/timeout") == ""


@needs_perl
@pytest.mark.skipif(sys.platform == "darwin", reason="needs a host that is not macOS")
@pytest.mark.parametrize(
    "command",
    [
        host_fallbacks.record_process_command("$$", with_proc=":"),
        host_fallbacks.match_process_command("$$", "boot", "stat", with_proc=":"),
        host_fallbacks.catches_interrupt_command("$$", with_proc=":"),
        host_fallbacks.process_table_command("2", "2", "table", with_proc=":"),
        host_fallbacks.seen_now_command(with_proc=":"),
        host_fallbacks.still_running_command("boot", 1, "2", with_proc=":"),
        host_fallbacks.kill_sessions_command("2", 0, 0, with_proc=":"),
        host_fallbacks.mount_sources_command("/", findmnt="diavlos-no-findmnt"),
    ],
)
def test_other_systems_are_refused(command: str) -> None:
    """The system calls have other meanings there, so nothing may look ended or unmounted."""
    command = command.replace(host_fallbacks.HAS_PROC, "false")
    script = f'{command}; echo "$?"'  # a command that sets a variable exits the shell before
    done = subprocess.run(["sh", "-c", script], check=False, capture_output=True, text=True)

    assert done.stdout not in {"0\n", "1\n"}
    assert "\n" not in done.stdout.removesuffix("\n")
    assert "not macOS" in done.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")
async def test_failing_perl_ends_no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host that can't list its processes must not read as "no process is left"."""
    monkeypatch.setattr(host_fallbacks, "PERL", "/usr/bin/false")

    with pytest.raises(TransportError):
        await TmuxRuntime.kill_process_sessions(LocalTransport(), [2**22 + 1], 0)


def test_lookup_finds_its_own_ancestors() -> None:
    """Diavlos can run inside the session that it looks for."""
    command = TmuxRuntime.own_processes_command("diavlos-test-ances[t]or")
    script = f"echo $$; {command}; :"  # the last command keeps the shell from becoming the lookup

    done = subprocess.run(
        ["sh", "-c", host_fallbacks.timeout_fallback("timeout") + script, "diavlos-test-ancestor"],
        check=True,
        capture_output=True,
        text=True,
    )

    shell, *found = done.stdout.split()
    assert shell in found


needs_macos = pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")


@needs_macos
def test_job_of_another_user() -> None:
    """A root shell in the session can start one, and it must not look ended."""
    command = host_fallbacks.match_process_command("1", "boot", "stat", with_proc=":")
    lines = {
        subprocess.run(
            ["sh", "-c", f'{command}; echo "$stat"'],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        for _ in range(2)
    }

    (line,) = lines
    fields = line.rpartition(")")[2].split()
    assert int(fields[19]) > 0


@needs_macos
def test_start_of_another_user_is_unreadable() -> None:
    program = (
        host_fallbacks._PROCESSES + "print defined start(1) ? 'read' : 'unread', defined born(1);"
    )

    done = subprocess.run(
        ["sh", "-c", host_fallbacks._perl(program)], check=True, capture_output=True, text=True
    )

    assert done.stdout == "unread1"


@needs_macos
async def test_unreadable_start_is_not_another_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retry must not forget the process of another user, whose start only root can read."""
    with subprocess.Popen(["sleep", "30"], start_new_session=True) as process:
        try:
            recorded = await ProcessSessions.seen_now(LocalTransport(), [process.pid])
            assert await recorded.still_running(LocalTransport(), "pgrep") == ([process.pid], [])

            unreadable = "{ no warnings; *start = sub { return undef } }\n"
            monkeypatch.setattr(
                host_fallbacks, "_PROCESSES", host_fallbacks._PROCESSES + unreadable
            )
            with pytest.raises(TransportError, match="recorded one"):
                await recorded.still_running(LocalTransport(), "pgrep")
            # A first release looks for a mark, and leaves what it can't tell.
            assert await recorded.still_running(LocalTransport(), "pgrep", mark="^A=b$") == (
                [],
                [process.pid],
            )
        finally:
            process.kill()


@needs_macos
def test_mount_sources(tmp_path: Path) -> None:
    def sources(path: str) -> subprocess.CompletedProcess[str]:
        command = host_fallbacks.mount_sources_command(path, findmnt="findmnt")
        return subprocess.run(
            ["/bin/sh", "-c", command], check=False, capture_output=True, text=True
        )

    (tmp_path / "link").symlink_to("/")
    (tmp_path / "loop").symlink_to("loop")
    assert sources("/DEV").stdout == "devfs\n"  # the volume ignores case
    assert sources(f"{tmp_path}/loop/child").returncode == 2
    assert sources("/").stdout.startswith("/dev/disk")
    assert sources("/dev").stdout == "devfs\n"
    assert sources(f"{tmp_path}/link/dev").stdout == "devfs\n"
    for path in (str(tmp_path), f"{tmp_path}/absent/child"):
        absent = sources(path)
        assert (absent.returncode, absent.stdout, absent.stderr) == (1, "", "")


@linux_commands
@pytest.mark.parametrize("shell", SHELLS)
def test_proc_clock(shell: str) -> None:
    """The commands that end a session run in the login shell of the user."""
    now = host_fallbacks.proc_now_command("now")
    script = f'{now}; first=$now; sleep 0.2; {now}; echo "$now_rate" "$((now - first))" "$first"'

    before = time.clock_gettime(time.CLOCK_BOOTTIME)
    done = subprocess.run([shell, "-c", script], check=True, capture_output=True, text=True)

    rate, passed, first = map(int, done.stdout.split())
    assert rate == os.sysconf("SC_CLK_TCK")
    assert 18 <= passed < 200
    assert abs(first / 100 - before) < 2
    assert done.stderr == ""


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("start", ["0", "unknown"])
def test_stopped_proc_clock(tmp_path: Path, shell: str, start: str) -> None:
    """A wait by a clock that stands still would never end."""
    fields = " ".join(["S", *["1"] * 18, start, "1"])
    (tmp_path / "cat").write_text(f"#!/bin/sh\necho '7 (cat) {fields}'\n")
    (tmp_path / "cat").chmod(0o700)
    script = f"{host_fallbacks.proc_now_command('now')}; echo went on"

    done = subprocess.run(
        [str(shutil.which(shell)), "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": str(tmp_path)},
    )

    assert (done.returncode, done.stdout) == (1, "")


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("getconf", "rate"),
    [(None, "100"), ("echo undefined", "100"), ("echo 0", "100"), ("echo 250", "250")],
)
def test_tick_rate(tmp_path: Path, shell: str, getconf: str | None, rate: str) -> None:
    """A small image can lack `getconf`."""
    if getconf is not None:
        (tmp_path / "getconf").write_text(f"#!/bin/sh\n{getconf}\n")
        (tmp_path / "getconf").chmod(0o700)
    script = f'{host_fallbacks._tick_rate_command("rate")}; echo "$rate"'

    done = subprocess.run(
        [str(shutil.which(shell)), "-c", script],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": str(tmp_path)},
    )

    assert done.stdout == f"{rate}\n"
