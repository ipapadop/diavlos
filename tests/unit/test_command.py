# SPDX-License-Identifier: Apache-2.0
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from diavlos import CommandResult
from diavlos.command import (
    PARTIAL_OUTPUT_BYTES,
    OutputEnd,
    enter_directory,
    partial_text,
    validate_command_scope,
)
from diavlos.exceptions import SessionExecutionError
from diavlos.runtime import DtachStartCommand, TmuxNewSessionCommand
from diavlos.runtime.screen import ScreenStartCommand
from tests.unit.fakes import SHELLS, dtach_feed


@pytest.mark.parametrize(
    ("workspace", "enter"),
    [
        ("/a b", "cd -- '/a b'"),
        ("-x", "cd -- ./-x"),
        ("-", "cd -- ./-"),
        ("sub/dir", "cd -- ./sub/dir"),
        ("./sub", "cd -- ./sub"),
        ("", "cd -- ./"),
    ],
)
def test_start_enters_exactly_the_workspace(workspace: str, enter: str) -> None:
    """A workspace is one argument of `cd`, which searches neither `$OLDPWD` nor `$CDPATH`."""
    dtach = DtachStartCommand("/s", "/f", workspace=workspace, owner="h")
    screen = ScreenStartCommand("/s", "name", workspace, owner="h")
    tmux = TmuxNewSessionCommand("name", workspace, owner="h")

    assert dtach.render().startswith(f"{enter} && DIAVLOS_SESSION=h dtach -n /s ")
    assert screen.render().startswith(
        f"{enter} && unset COLORTERM && DIAVLOS_SESSION=h SCREENDIR=/s screen "
    )
    assert tmux.render().startswith(f"{enter} && diavlos_tmux_pane=$(tmux new-session ")


def test_tmux_quotes_values() -> None:
    """A session name or workspace with shell metacharacters stays one argument.

    The tag is set in the command list that creates the session, which runs uninterrupted.
    """
    cmd = TmuxNewSessionCommand(session_name="my session; rm -rf /", workspace="/ws dir", owner="h")

    assert cmd.render() == (
        "cd -- '/ws dir' && diavlos_tmux_pane=$(tmux new-session -d -P -F '#{pane_id}' "
        "-s 'my session; rm -rf /' ';' set-option -t '=my session; rm -rf /:' @diavlos-handle h) "
        "&& tmux set-option -t '=my session; rm -rf /:' @diavlos-pane \"$diavlos_tmux_pane\""
    )


def test_dtach_quotes_values() -> None:
    """A socket, FIFO, or shell path with metacharacters stays one argument."""
    cmd = DtachStartCommand(socket="/tmp/a b.sock", fifo="/tmp/a b.fifo", shell="/bin/ba sh")

    feed = dtach_feed("'/tmp/a b.fifo'")
    inner = f"{feed} | '/bin/ba sh'"
    assert cmd.render() == f"dtach -n '/tmp/a b.sock' '/bin/ba sh' -c {shlex.quote(inner)}"


def test_tmux_owner_is_keyword_only() -> None:
    """A positional third argument stays the executable rather than becoming the tag."""
    with pytest.raises(TypeError):
        TmuxNewSessionCommand("s", "/ws", "/opt/bin/tmux")  # type: ignore[call-arg]


def test_command_result_reports_success() -> None:
    """A zero exit is the only success, and check() hands the result straight back."""
    result = CommandResult("true", 0, "out", "")

    assert result.ok is True
    assert result.check() is result


def test_check_raises_with_detail() -> None:
    """The message carries whichever stream explains the failure."""
    with pytest.raises(SessionExecutionError, match="exit code 2: boom") as error:
        CommandResult("false", 2, "", "boom\n").check()
    assert error.value.exit_code == 2


def test_check_falls_back_to_stdout() -> None:
    """A command that failed quietly on stderr still explains itself."""
    with pytest.raises(SessionExecutionError, match="exit code 1: nope"):
        CommandResult("false", 1, "nope\n", "").check()


@pytest.mark.parametrize("cwd", ["", "work", "~/work", "./work"])
def test_directory_must_be_absolute(cwd: str) -> None:
    with pytest.raises(ValueError, match="cwd must be an absolute path"):
        validate_command_scope(cwd, None)


@pytest.mark.parametrize("name", ["", "1A", "A-B", "A=B", "A;reboot", "A\n", "É"])
def test_variable_names(name: str) -> None:
    """The name is written into shell text, so one that is not a name could run as code."""
    with pytest.raises(ValueError, match="invalid variable name") as error:
        validate_command_scope(None, {name: "s3cret"})
    assert "s3cret" not in str(error.value)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (b"short \xc3\xa9", "short é"),
        # Only a full read can start in the middle of a character.
        (b"\x82\xac" + b"x" * PARTIAL_OUTPUT_BYTES, "x" * PARTIAL_OUTPUT_BYTES),
        (b"\x82\xac" + b"x" * (PARTIAL_OUTPUT_BYTES - 2), "x" * (PARTIAL_OUTPUT_BYTES - 2)),
        (b"\xff\xfe", "\ufffd\ufffd"),
    ],
    ids=["whole", "longer", "cut-character", "binary"],
)
def test_partial_text(output: bytes, expected: str) -> None:
    assert partial_text(output) == expected


@pytest.mark.parametrize(
    ("limit", "expected"),
    [(None, "é€ab"), (7, "é€ab"), (6, "€ab"), (4, "ab"), (1, "b"), (0, "")],
)
def test_output_end(limit: int | None, expected: str) -> None:
    end = OutputEnd(limit)
    for byte in "é€ab".encode():
        end.extend(bytes([byte]))

    assert (end.size, end.text()) == (7, expected)


def test_partial_text_while_the_buffer_shrinks() -> None:
    """After a timeout, the thread of a Docker command still changes the buffer."""

    class Shrinking(bytearray):
        def __len__(self) -> int:
            size = super().__len__()
            del self[: size - 4]
            return size

    assert partial_text(Shrinking(b"x" * 100 + b"last"), 4) == "last"


def test_output_end_drops_the_rest() -> None:
    """A long output must not stay in memory."""
    end = OutputEnd(10)
    for _ in range(100):
        end.extend(b"x" * 9_999 + b"y")

    assert end.size == 1_000_000
    assert end.text() == "x" * 9 + "y"
    assert len(end.data) < 2 * PARTIAL_OUTPUT_BYTES


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("name", [b"a\xff b", b"%s'\\\xfe$(x)", b"\xff\n"])
def test_enter_directory_that_is_not_utf8(tmp_path: Path, shell: str, name: bytes) -> None:
    """The command stays UTF-8, because the `timeout` of uutils refuses another argument."""
    directory = tmp_path / os.fsdecode(name)
    try:
        directory.mkdir()
    except OSError:
        pytest.skip("the file system takes only UTF-8 names, as on macOS")

    command = enter_directory(str(directory))

    command.encode()
    output = subprocess.check_output([shell, "-c", f"{command} && printf '%s' \"$PWD\""])
    assert output == os.fsencode(directory)
