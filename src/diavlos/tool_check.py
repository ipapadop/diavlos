# SPDX-License-Identifier: Apache-2.0
"""One command that checks the shell tools of a host.

Each runtime supplies a snippet and reads its output. The command runs each snippet with a time
limit, between markers that name the session type, so that a tool that fails or hangs does not
affect the others.
"""

import shlex
from collections.abc import Sequence
from dataclasses import dataclass

from diavlos.exceptions import TransportError
from diavlos.host_fallbacks import has_timeout, timeout_fallback
from diavlos.runtime.runtime import Runtime
from diavlos.tools import ToolStatus
from diavlos.transport import Transport

TOOL_SECONDS = 5
"""The most seconds that the check of one tool takes."""

_TOOL_MARKER = "__DIAVLOS_TOOL__"
_EXIT_MARKER = "__DIAVLOS_EXIT__"
_WORKSPACE_MARKER = "__DIAVLOS_WORKSPACE__"
_TIMED_OUT_STATUS = 124


@dataclass(frozen=True, slots=True)
class HostCheck:
    """What one check of a host found.

    Attributes:
        tools: The status of each checked tool by its session type, in the order of the runtimes.
        workspace_ok: `True` if the workspace is a directory that can be entered, `False` if it is
            not, or `None` if no workspace was asked for.
    """

    tools: dict[str, ToolStatus]
    workspace_ok: bool | None


async def check_host(
    transport: Transport, runtimes: Sequence[type[Runtime]], *, workspace: str | None = None
) -> HostCheck:
    """Check the shell tools, and optionally a workspace, with one command.

    A runtime whose `check_command()` returns `None` is left out.

    Args:
        transport: The transport reaching the host.
        runtimes: The runtimes to check.
        workspace: A directory on the host to check too, or `None`.

    Returns:
        The status of each tool and of the workspace.

    Raises:
        TransportError: If the command fails, or does not print what was asked for.
    """
    checks = [
        (runtime, snippet)
        for runtime in runtimes
        if (snippet := runtime.check_command()) is not None
    ]
    if not checks and workspace is None:
        return HostCheck({}, None)
    seconds = _tool_seconds(transport.call_time_limit(), len(checks))
    parts = [_tool_command(runtime, snippet, seconds) for runtime, snippet in checks]
    if workspace is not None:
        parts.append(_workspace_command(workspace))
    lines = (await transport.run("\n".join(parts))).splitlines()

    tools: dict[str, ToolStatus] = {}
    for runtime, _ in checks:
        output, status = _tool_block(lines, runtime.session_type)
        tools[runtime.session_type] = _tool_status(runtime, output, status, seconds)
    workspace_ok = None
    if workspace is not None:
        answer = f"{_WORKSPACE_MARKER} yes"
        if answer not in lines and f"{_WORKSPACE_MARKER} no" not in lines:
            msg = "The tool check printed no result for the workspace"
            raise TransportError(msg)
        workspace_ok = answer in lines
    return HostCheck(tools, workspace_ok)


def _tool_seconds(limit: float | None, tools: int) -> int:
    """Return the seconds for each tool, so that all of them fit the limit of the transport."""
    if limit is None:
        return TOOL_SECONDS
    return max(1, min(TOOL_SECONDS, int(limit / (tools + 1))))


def _tool_command(runtime: type[Runtime], snippet: str, seconds: int) -> str:
    """Render the check of one tool between its markers."""
    timeout = runtime.timeout_executable
    bounded = shlex.join([timeout, str(seconds), "sh", "-c", snippet])
    missing = shlex.quote(f"missing {timeout}")
    return (
        f"printf '%s\\n' {shlex.quote(f'{_TOOL_MARKER} {runtime.session_type}')}\n"
        f"{timeout_fallback(timeout)}"
        f"if {has_timeout(timeout)}; then {bounded} </dev/null; "
        f"else printf '%s\\n' {missing}; fi\n"
        # The output of the tool can end without a newline.
        f"printf '\\n%s %s\\n' {_EXIT_MARKER} \"$?\""
    )


def _workspace_command(workspace: str) -> str:
    """Render the check that the workspace is a directory that can be entered."""
    # `cd -- -` enters the previous directory, not the one named `-`.
    path = "./-" if workspace == "-" else workspace
    return (
        f"if ( cd -- {shlex.quote(path)} ) >/dev/null 2>&1; "
        f"then echo '{_WORKSPACE_MARKER} yes'; else echo '{_WORKSPACE_MARKER} no'; fi"
    )


def _tool_block(lines: list[str], session_type: str) -> tuple[str, int]:
    """Return the output and the exit status of one tool.

    Raises:
        TransportError: If the lines lack a marker of the tool.
    """
    try:
        start = lines.index(f"{_TOOL_MARKER} {session_type}") + 1
        end = next(i for i in range(start, len(lines)) if lines[i].startswith(_EXIT_MARKER))
    except (ValueError, StopIteration) as exc:
        msg = f"The tool check printed no result for {session_type}"
        raise TransportError(msg) from exc
    return "\n".join(lines[start:end]), int(lines[end].removeprefix(_EXIT_MARKER))


def _tool_status(runtime: type[Runtime], output: str, status: int, seconds: int) -> ToolStatus:
    """Return the status of one tool from the output and exit status of its snippet."""
    if status == 0:
        return runtime.read_check(output)
    reason = (
        f"did not answer within {seconds} seconds"
        if status == _TIMED_OUT_STATUS
        else f"the check failed with status {status}"
    )
    return ToolStatus(
        runtime.session_type, usable=False, version=None, features=runtime.features, reason=reason
    )
