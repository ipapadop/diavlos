<!-- SPDX-License-Identifier: Apache-2.0 -->

Diavlos quick reference (`D` stands for the diavlos-cli command; options go before the handle):

- `D create tmux NAME WORKSPACE [--host HOST] [--label TEXT]` prints a handle. The shell starts in WORKSPACE and keeps its directory and exported variables between calls. With --host, WORKSPACE is an absolute path there.
- `D list [--json]` shows every session with its handle, status and label.
- `D exec --timeout SEC HANDLE 'COMMAND LINE'` runs in that shell, prints the output when the command ends, and exits with its status. After a timeout the command still runs and blocks the shell; do not repeat it. Never run `exit`.
- `D interrupt HANDLE` stops the running command, as Ctrl+C does, and keeps the shell. `D capture HANDLE` prints the terminal.
- `D start HANDLE 'COMMAND LINE'` starts a background job and prints its ID; the shell stays free. `D wait --timeout SEC HANDLE JOB` prints all its output and exits with its status; if the time elapses it exits with 1, and you can call it again. `D logs HANDLE JOB` prints the output so far. `D cancel HANDLE JOB` ends it.
- `D push HANDLE LOCAL REMOTE` and `D pull HANDLE REMOTE LOCAL` copy a file or directory; use absolute paths in the session.
- `D forward HANDLE REMOTE_PORT` prints a local port that reaches it; `D remove-forward HANDLE LOCAL_PORT` closes it.
- `exec`, `wait`, and `logs` print at most 20 lines of stdout and of stderr: the first 5 and the
  last 15. `--max-lines N` sets another limit, and `-1` prints all. For `exec`, the line in the gap
  names a local file with everything. For a job, search with
  `diavlos-cli logs --max-lines -1 HANDLE JOB | grep PATTERN`.
- `D terminate HANDLE` ends the session, its jobs and forwards. End only your own sessions.

Commands have an empty input. An error of Diavlos itself starts with `diavlos-cli:` on stderr.
