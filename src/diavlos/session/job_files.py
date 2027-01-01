# SPDX-License-Identifier: Apache-2.0
"""The files of a job, and the shell commands that write, probe, read, and cancel it.

A job is a command that runs in the background of a session and keeps its state in a directory
of files. Any process that reaches the session can therefore find it again:

1. Diavlos writes the command and a runner script to a new directory.
2. The runner records its process, runs the command with its output redirected into the
   directory, and writes the exit code last.
3. A probe reads the recorded process and the exit code, and changes neither.

The runner records its process before it checks for a cancellation, and a cancellation is marked
before it looks for a process. One of the two therefore always sees the other.
"""

import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from diavlos.host_fallbacks import (
    match_process_command,
    now_command,
    process_table_command,
    record_process_command,
)
from diavlos.private_directory import owned_root_command
from diavlos.session.spool import (
    SpoolPaths,
    is_token,
    posix_command,
    scope_script,
    write_files_command,
)

REFUSED = "refused"
"""What a cancel command prints if it can't signal the job without the session's shell."""

ABSENT = "absent"
"""What a probe or cancel command prints first if the files of the job are gone or unusable."""

_POLL_SECONDS = 0.1

_KILL_SECONDS = 2
"""Seconds that the processes of a job get after `SIGKILL` to exit."""

_KEEP_FILES = 'keep_files() { touch -ac -- "$@" 2>/dev/null || :; }\n'
"""Shell function that keeps the host from deleting some files of a job.

Hosts delete the files in `/tmp` that nobody used for some days: macOS after three. Only the access
time changes, because `list_command` sorts by the other one.
"""

_MAX_FILE_BYTES = 2**20
"""The largest size of a job file other than the output. A host accepts no longer command text."""

_READ_FILES = " ".join(f'"$job_dir/{name}"' for name in ("cmd", "run", "pid", "rc", "cancel"))

_JOB_IS_ABSENT = (
    '[ ! -d "$job_dir" ] || [ -L "$job_dir" ] || [ ! -O "$job_dir" ] || '
    '{ [ ! -e "$job_dir/run" ] && [ ! -e "$job_dir/pid" ] && [ ! -s "$job_dir/rc" ]; } || '
    f'[ -n "$(find {_READ_FILES} "$job_dir/out" "$job_dir/err" -prune '
    rf'\( ! -type f -o -size +{_MAX_FILE_BYTES}c ! -name out ! -name err \) 2>/dev/null)" ]'
)
"""Shell that succeeds if `job_dir` can't be used as the directory of a job.

If `/tmp` was cleaned, another user can make the directory again. Its files could then name any
process of this user to signal. The cleaning can also leave only the recent output of a job that
still runs. Without `run` and `pid`, such a job would look as if it never started.

Code in the session can change the files. A look at a FIFO would never end, and a very large file
would fill the memory of the caller.
"""

_READ_PROCESS = r"""
  { read -r job_stat; read -r job_boot; } <"$job_dir/pid"
  job_pid=${job_stat%% *}
  set -- ${job_stat##*) }
  job_group=$3 job_session=$4 job_start=${20}
"""

_MATCH_PROCESS = (
    r"""
job_state=pending
if [ -f "$job_dir/pid" ]; then
  job_state=gone
"""
    + _READ_PROCESS
    + r"""
  now_boot= now_stat=
  if [ -n "$job_pid" ]; then
"""
    + match_process_command(
        '"$job_pid"',
        "now_boot",
        "now_stat",
        with_proc="read -r now_boot </proc/sys/kernel/random/boot_id; "
        '{ read -r now_stat <"/proc/$job_pid/stat"; } 2>/dev/null',
    )
    + r"""
  fi
  if [ "$job_boot" = "$now_boot" ] && [ -n "$now_stat" ]; then
    set -- ${now_stat##*) }
    if [ "${20}" != "$job_start" ]; then job_group=
    else case $1 in Z|X) ;; *) job_state=alive ;; esac
    fi
  fi
  [ "$job_boot" = "$now_boot" ] || job_group=
fi
"""
)
"""Shell that sets `job_state` to `pending`, `alive`, or `gone`, and names the recorded process.

`job_group` is empty if the group of the recorded process can't exist any more. While a group has
members, the host gives its ID to no new process.

A process is the recorded one only if it started at the same time after the same boot, because a
host reuses process IDs. The fields of `/proc/<pid>/stat` are counted after the last `)`, since
the program name before it can hold spaces. `host_fallbacks` prints the same fields.
"""


@dataclass(frozen=True, slots=True)
class JobPaths(SpoolPaths):
    """The files of one job: those of a spooled command, and those that manage its process.

    The directory is named by the ID of the job.
    """

    @property
    def run(self) -> str:
        """The script that runs the command and records its process and exit code."""
        return str(self.directory / "run")

    @property
    def process(self) -> str:
        """The file identifying the process of the job, written when it starts."""
        return str(self.directory / "pid")

    @property
    def partial_process(self) -> str:
        """The file the process is written to before being moved into place."""
        return str(self.directory / "pid.part")

    @property
    def cancel(self) -> str:
        """The file marking that the job was cancelled."""
        return str(self.directory / "cancel")


def validate_job_id(job_id: str) -> str:
    """Return a job ID, which names a directory that a removal deletes.

    Args:
        job_id: The ID to check.

    Returns:
        The same ID.

    Raises:
        ValueError: If it isn't 32 lowercase hexadecimal digits.
    """
    if not is_token(job_id):
        msg = f"Invalid job ID: {job_id!r}"
        raise ValueError(msg)
    return job_id


def write_job_command(
    paths: JobPaths, command: str, cwd: str | None, env: Mapping[str, str] | None
) -> str:
    """Render the command creating the files of a job that hasn't started.

    Args:
        paths: The files of the job.
        command: The command text to store.
        cwd: The absolute path of the directory to run the command in, or `None`.
        env: The environment variables to set for the command, or `None`.

    Returns:
        The shell command.
    """
    scope = scope_script(paths.script, cwd, env)
    scripts = {
        paths.script: command,
        paths.run: _runner(paths, paths.script if scope is None else paths.scope),
    }
    if scope is not None:
        scripts[paths.scope] = scope
    outputs = (paths.stdout, paths.stderr, paths.partial_process, paths.partial_exit_code)
    return write_files_command(paths.directory, paths.root, outputs, scripts, paths.directory.name)


def _runner(paths: JobPaths, script: str) -> str:
    """Render the script that a job runs as.

    The shell of the session sources it, so an option or alias of the user must not change it:
    `>|` overrides `noclobber`, a backslash bypasses an alias, and `set +e` lets a failed command
    still report. `$$` names the shell of the session in a subshell, so the process ID comes from
    a child.

    On a full disk, a file is made but stays empty. A job whose process can't be recorded doesn't
    run, since nothing could cancel it. An exit code that can't be written stays missing.

    Args:
        paths: The files of the job.
        script: The file to source: the command, or its scope.

    Returns:
        The text of the script.
    """
    process, exit_code = shlex.quote(paths.process), shlex.quote(paths.exit_code)
    process_part = shlex.quote(paths.partial_process)
    exit_code_part = shlex.quote(paths.partial_exit_code)
    record = record_process_command(
        '"$job_pid"',
        with_proc='\\cat "/proc/$job_pid/stat" /proc/sys/kernel/random/boot_id',
    )
    return (
        "set +e\n"
        "job_pid=$(exec sh -c 'echo \"$PPID\"')\n"
        f"{record} >| {process_part}; job_recorded=$?\n"
        f'\\mv -f -- {process_part} {process} && [ "$job_recorded" = 0 ] || exit\n'
        f"[ ! -e {shlex.quote(paths.cancel)} ] || exit\n"
        f"( . {shlex.quote(script)} ) </dev/null "
        f">| {shlex.quote(paths.stdout)} 2>| {shlex.quote(paths.stderr)}\n"
        f"printf '%s' $? >| {exit_code_part}\n"
        f"[ ! -s {exit_code_part} ] || \\mv -f -- {exit_code_part} {exit_code}"
    )


def launch_line(paths: JobPaths) -> str:
    """Render the line that has the shell of a session start a job in the background.

    The outer subshell keeps the job out of the job table of an interactive shell, which would
    otherwise print a notice. `set -m` gives the job a process group of its own, for
    `cancel_command`. It is tried in a subshell first, because without a terminal it ends a zsh that
    runs it. The check of the file keeps `.` from ending a shell such as dash if the job was removed
    before the line ran. The leading space keeps the line out of the history of a shell that
    ignores such lines. The `:` at the end takes words that a terminal could not clear.

    Args:
        paths: The files of the job.

    Returns:
        The shell line.
    """
    run = shlex.quote(paths.run)
    monitor = "( set -m ) 2>/dev/null && set -m 2>/dev/null"
    return f" [ ! -f {run} ] || ( {monitor}; ( . {run} ) & ); : "


def probe_command(paths: JobPaths) -> str:
    """Render the command that reports the state of a job.

    It prints `<state> <cancelled> <exit code> <stdout size> <stderr size>`, or only `ABSENT`. The
    state is `pending`, `alive`, or `gone`; the exit code is `-` if there is none. The exit code
    is read after the process is looked up, so a job that ends in between isn't taken for one
    that reported nothing. The sizes are read last, so they cover all of its output.

    Args:
        paths: The files of the job.

    Returns:
        The shell command.
    """
    return posix_command(
        f"{_owned_directory(paths)}{_MATCH_PROCESS}"
        "job_cancelled=0 job_code=-\n"
        '[ ! -e "$job_dir/cancel" ] || job_cancelled=1\n'
        '[ ! -s "$job_dir/rc" ] || read -r job_code <"$job_dir/rc" || :\n'
        'job_out=$(wc -c <"$job_dir/out") && job_err=$(wc -c <"$job_dir/err") || exit 1\n'
        'echo "$job_state" "$job_cancelled" "$job_code" $job_out $job_err'
    )


def find_command(paths: JobPaths) -> str:
    """Render the command that prints the command text of a job as base64, or `ABSENT`.

    Args:
        paths: The files of the job.

    Returns:
        The shell command.
    """
    return posix_command(f'{_owned_directory(paths)}base64 <"$job_dir/cmd"')


def read_command(path: str, offset: int, limit: int) -> str:
    """Render the command that reads a part of an output file as base64.

    A transport decodes what a command prints, which would damage a character that a part cuts.

    Args:
        path: The output file.
        offset: The number of bytes to skip.
        limit: The largest number of bytes to read.

    Returns:
        The shell command, which fails if the file is missing.
    """
    return f"{{ tail -c +{offset + 1} | head -c {limit} | base64; }} <{shlex.quote(path)}"


def _find_processes_function() -> str:
    """Render the shell function `find_processes`, which fails if no process of a job is left.

    It starts from the groups in `job_groups`, and adds the group of each descendant that it finds.
    """
    # Read from /proc, because an image can lack pgrep. A process that wasn't reaped has ended.
    # The groups 0 and 1 are never added, because `kill` takes -0 and -1 for other processes.
    table = process_table_command(
        '"$job_root"',
        '"$job_session"',
        "job_table",
        with_proc="for job_file in /proc/[0-9]*/stat; do\n"
        '    { read -r now_stat <"$job_file"; } 2>/dev/null || continue\n'
        "    set -- ${now_stat##*) }\n"
        "    case $1 in Z|X) continue ;; esac\n"
        '    [ "$3" != "$job_root" ] || [ "$4" = "$job_session" ] || continue\n'
        '    job_table="$job_table ${now_stat%% *}:$2:$3"\n'
        "  done",
    )
    return (
        "find_processes() {\n"
        "  job_table=\n"
        f"  {table}\n"
        "  job_found=' ' job_grew=1\n"
        '  while [ "$job_grew" = 1 ]; do\n'
        "    job_grew=0\n"
        "    for job_entry in $job_table; do\n"
        "      now_pid=${job_entry%%:*} now_group=${job_entry##*:}\n"
        "      now_parent=${job_entry#*:} now_parent=${now_parent%:*}\n"
        '      case $job_found in *" $now_pid "*) continue ;; esac\n'
        '      case "$job_groups|$job_found" in\n'
        '        *" $now_group "*"|"*|*"|"*" $now_parent "*) ;;\n'
        "        *) continue ;;\n"
        "      esac\n"
        '      job_found="$job_found$now_pid " job_grew=1\n'
        '      case "$job_groups 0 1 $job_session " in\n'
        '        *" $now_group "*) ;;\n'
        '        *) job_groups="$job_groups$now_group " ;;\n'
        "      esac\n"
        "    done\n"
        "  done\n"
        "  [ \"$job_found\" != ' ' ]\n"
        "}\n"
    )


def _end_processes_function() -> str:
    """Render the shell function `end_processes SIGNAL SECONDS`, which ends the processes of a job.

    It signals each group once, and fails if a process is left after the time. It calls
    `find_processes`.
    """
    # Elapsed time, not a count of polls, because each poll reads every process of the host. The
    # last look at the processes starts after the time has passed, however long a look takes.
    return (
        f"read_now() {{ {now_command('job_now')}; }}\n"
        "end_processes() {\n"
        "  job_signalled=' ' job_end= job_late=0\n"
        "  while find_processes; do\n"
        "    for job_group in $job_groups; do\n"
        '      case $job_signalled in *" $job_group "*) continue ;; esac\n'
        '      job_signalled="$job_signalled$job_group "\n'
        '      kill -s "$1" -- "-$job_group" 2>/dev/null\n'
        "    done\n"
        '    [ "$job_late" = 0 ] || return 1\n'
        '    [ -n "$job_end" ] || { read_now; job_end=$((job_now + $2 * 100)); }\n'
        f"    sleep {_POLL_SECONDS}; read_now\n"
        '    [ "$job_now" -lt "$job_end" ] || job_late=1\n'
        "  done\n"
        "}\n"
    )


def cancel_command(paths: JobPaths, grace_seconds: int) -> str:
    """Render the command that keeps a job from starting, or ends the processes that it runs.

    It signals the process group of the job and those of its descendants, because a program such as
    `timeout` makes a group of its own. `SIGKILL` follows after `grace_seconds`. A group stays on
    the list once it is found, so a process is still signalled after the parent that led to it is
    gone. If only the runner of the job is gone, the rest of its group is ended too. A group in
    another POSIX session is a new one with the same ID, and is left alone.

    If the shell gave the job no group of its own, the group is the one that the session's shell
    runs in. The command then prints `REFUSED` and leaves the job as it was. If the files of the
    job are gone or unusable, it prints `ABSENT`.

    Args:
        paths: The files of the job.
        grace_seconds: The number of seconds that the processes have to exit on `SIGTERM`.

    Returns:
        The shell command, which fails if a process survives.
    """
    return posix_command(
        f"{_owned_directory(paths)}{_find_processes_function()}{_end_processes_function()}"
        '[ ! -s "$job_dir/rc" ] || exit 0\n'
        'umask 077; : >"$job_dir/cancel" || exit 1\n'
        f"{_MATCH_PROCESS}"
        '[ "$job_state" != pending ] && [ -n "$job_group" ] || exit 0\n'
        'if [ "$job_group" = "$job_session" ] && [ "$job_group" != "$job_pid" ]; then\n'
        '  [ "$job_state" = alive ] || exit 0\n'
        f'  rm -f -- "$job_dir/cancel"; echo {REFUSED}; exit 0\n'
        "fi\n"
        'job_root=$job_group job_groups=" $job_group "\n'
        f"end_processes TERM {grace_seconds} && exit 0\n"
        f"end_processes KILL {_KILL_SECONDS} && exit 0\n"
        "echo 'diavlos: a process of the job survived SIGKILL' >&2; exit 1"
    )


def remove_command(paths: JobPaths) -> str:
    """Render the command that deletes the files of a job.

    Args:
        paths: The files of the job.

    Returns:
        The shell command.
    """
    return owned_root_command(paths.directory, f"rm -rf -- {shlex.quote(str(paths.directory))}")


def list_command(parent: PurePosixPath) -> str:
    """Render the command that prints the jobs in a directory, oldest first.

    It prints a line for each job: its ID, and its command text as base64, which can hold spaces. A
    job that is removed at the same time is left out, as is one that `find_command` calls `ABSENT`.

    Args:
        parent: The directory that holds the directory of each job.

    Returns:
        The shell command.
    """
    # The command file is written once, so its time is the one at which the job was made.
    # The text is not quoted, which joins the lines that base64 wraps it into.
    return posix_command(
        f"cd {shlex.quote(str(parent))} 2>/dev/null || exit 0\n"
        f"{_KEEP_FILES}"
        "ls -tr -- */cmd 2>/dev/null | { while IFS=/ read -r job_id job_rest; do\n"
        f"  job_dir=./$job_id\n  if {_JOB_IS_ABSENT}; then continue; fi\n"
        '  job_text=$(base64 <"$job_id/cmd") 2>/dev/null && echo "$job_id" $job_text\n'
        # One process for many jobs, but a command can't have any number of arguments.
        '  set -- "$@" "$job_dir"/*\n'
        '  [ "$#" -lt 1000 ] || { keep_files "$@"; set --; }\n'
        'done; keep_files "$@"; }\n'
        ":"
    )


def sessions_command(parent: PurePosixPath) -> str:
    """Render the command that prints the POSIX sessions in which the jobs of a directory run.

    It prints `session <ID>` for each job that runs, and `unknown <job>` for one whose files don't
    tell its process. The ID is that of the terminal in which the shell started the job.

    Args:
        parent: The directory that holds the directory of each job.

    Returns:
        The shell command, which fails if a process can't be inspected.
    """
    return posix_command(
        f"for job_dir in {shlex.quote(str(parent))}/*; do\n"
        "  job_id=${job_dir##*/}\n"
        # Another user can make the directory again, with a name that reads as a line of its own.
        '  case $job_id in ""|*[!0123456789abcdef]*) continue ;; esac\n'
        f'  if {_JOB_IS_ABSENT}; then echo "unknown $job_id"; continue; fi\n'
        '  [ -s "$job_dir/pid" ] || continue\n'
        f"  ( set -f\n{_READ_PROCESS}"
        '  case "${job_boot:+$job_pid,$job_session,$job_start}" in\n'
        '    ""|,*|*,,*|*,|*[!0-9,]*) echo "unknown $job_id"; exit 0 ;;\n'
        "  esac\n"
        f"{_MATCH_PROCESS}"
        '  [ "$job_state" != alive ] || echo session "$job_session" ) || exit 1\n'
        "done"
    )


def _owned_directory(paths: JobPaths) -> str:
    """Render shell that sets `job_dir`, or prints `ABSENT` and exits if it can't be used.

    The files of a job that is found are kept from the cleaning of `/tmp`.

    Args:
        paths: The files of the job.

    Returns:
        The shell lines.
    """
    return (
        f"job_dir={shlex.quote(str(paths.directory))}\n"
        f"if {_JOB_IS_ABSENT}; then\n"
        f"  echo {ABSENT}; exit 0\n"
        "fi\n"
        f'{_KEEP_FILES}keep_files "$job_dir"/*\n'
    )
