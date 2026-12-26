# SPDX-License-Identifier: MIT
import shlex

import pytest

from diavlos import CommandResult
from diavlos.command import validate_command_scope
from diavlos.exceptions import SessionExecutionError
from diavlos.runtime import DtachStartCommand, TmuxNewSessionCommand


def test_tmux_command_tags_the_session_in_the_same_command_list() -> None:
    """The tag is set in the command list that creates the session, which runs uninterrupted."""
    cmd = TmuxNewSessionCommand(session_name="test", workspace="/ws", owner="h-1")
    assert cmd.render() == (
        "tmux new-session -d -s test -c /ws ';' set-option -t =test: @diavlos-handle h-1"
    )


def test_dtach_command_render() -> None:
    """Test the rendering of the dtach start command."""
    cmd = DtachStartCommand(socket="/tmp/sock", fifo="/tmp/fifo", shell="/bin/bash")
    expected = "dtach -n /tmp/sock /bin/bash -c 'tail -f /tmp/fifo | /bin/bash'"
    assert cmd.render() == expected


def test_tmux_command_quotes_every_interpolated_value() -> None:
    """A session name or workspace with shell metacharacters stays one argument."""
    cmd = TmuxNewSessionCommand(session_name="my session; rm -rf /", workspace="/ws dir", owner="h")

    assert cmd.render() == (
        "tmux new-session -d -s 'my session; rm -rf /' -c '/ws dir' ';' "
        "set-option -t '=my session; rm -rf /:' @diavlos-handle h"
    )


def test_dtach_command_quotes_every_interpolated_value() -> None:
    """A socket, FIFO, or shell path with metacharacters stays one argument."""
    cmd = DtachStartCommand(socket="/tmp/a b.sock", fifo="/tmp/a b.fifo", shell="/bin/ba sh")

    inner = "tail -f '/tmp/a b.fifo' | '/bin/ba sh'"
    assert cmd.render() == f"dtach -n '/tmp/a b.sock' '/bin/ba sh' -c {shlex.quote(inner)}"


def test_commands_compare_by_value() -> None:
    """Rendering commands are values, so equal inputs render equal commands."""
    tmux = TmuxNewSessionCommand("s", "/ws", owner="h")
    assert tmux == TmuxNewSessionCommand("s", "/ws", owner="h")
    assert DtachStartCommand("/s", "/f") == DtachStartCommand("/s", "/f")
    assert DtachStartCommand("/s", "/f") != DtachStartCommand("/s", "/g")


def test_tmux_command_takes_its_owner_only_by_keyword() -> None:
    """A positional third argument stays the executable rather than becoming the tag."""
    with pytest.raises(TypeError):
        TmuxNewSessionCommand("s", "/ws", "/opt/bin/tmux")  # type: ignore[call-arg]


def test_command_result_reports_success() -> None:
    """A zero exit is the only success, and check() hands the result straight back."""
    result = CommandResult("true", 0, "out", "")

    assert result.ok is True
    assert result.check() is result


def test_command_result_check_raises_with_the_failure_detail() -> None:
    """The message carries whichever stream explains the failure."""
    with pytest.raises(SessionExecutionError, match="exit code 2: boom"):
        CommandResult("false", 2, "", "boom\n").check()


def test_command_result_check_falls_back_to_stdout() -> None:
    """A command that failed quietly on stderr still explains itself."""
    with pytest.raises(SessionExecutionError, match="exit code 1: nope"):
        CommandResult("false", 1, "nope\n", "").check()


def test_command_results_compare_by_value() -> None:
    """Results are values, so two identical outcomes are the same result."""
    assert CommandResult("c", 0, "o", "e") == CommandResult("c", 0, "o", "e")
    assert CommandResult("c", 0, "o", "e") != CommandResult("c", 1, "o", "e")


@pytest.mark.parametrize("cwd", ["", "work", "~/work", "./work"])
def test_a_command_directory_must_be_absolute(cwd: str) -> None:
    with pytest.raises(ValueError, match="cwd must be an absolute path"):
        validate_command_scope(cwd, None)


@pytest.mark.parametrize("name", ["", "1A", "A-B", "A=B", "A;reboot", "A\n", "É"])
def test_a_variable_name_must_be_one_a_shell_can_assign(name: str) -> None:
    """The name is written into shell text, so one that is not a name could run as code."""
    with pytest.raises(ValueError, match="invalid variable name") as error:
        validate_command_scope(None, {name: "s3cret"})
    assert "s3cret" not in str(error.value)
