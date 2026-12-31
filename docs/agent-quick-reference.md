<!-- SPDX-License-Identifier: Apache-2.0 -->

# Quick reference for agents

This page holds a short text that teaches an agent the most common commands of `diavlos-cli`. Copy
the text into the instructions that your agent always loads, such as the `AGENTS.md` of your
project. The agent then needs no separate request to read the [guide for agents](agent-guide.md),
which has the details.

```markdown
Run durable shell sessions with `diavlos-cli`. Options go before HANDLE, which is the NAME of the
session, its handle, or the first 4 or more characters of the handle.

- `diavlos-cli create tmux NAME WORKSPACE [--host HOST] [--label TEXT]` prints a handle. The shell
  starts in WORKSPACE, and keeps its directory and exported variables between calls. With `--host`,
  WORKSPACE is an absolute path on that host.
- `diavlos-cli status [--json] [HANDLE]` shows a session with its label, jobs, and forwards. Without
  HANDLE, it shows all sessions. Start with it if you take over from another agent.
- `diavlos-cli exec --timeout SECONDS HANDLE 'COMMAND LINE'` runs in that shell, prints the output
  when the command ends, and exits with its status. After a timeout, the command still runs and
  blocks the shell, so do not repeat it. Never run `exit`.
- `diavlos-cli interrupt HANDLE` stops the running command, as Ctrl+C does, and keeps the shell.
  `diavlos-cli capture HANDLE` prints the terminal.
- `diavlos-cli start HANDLE 'COMMAND LINE'` starts a background job and prints its ID. The job starts
  in the directory of the shell, with its variables. Diavlos keeps its stdout, stderr, and exit
  status apart until `terminate`. The shell stays free. JOB is the ID, or its first 4 or more
  characters. `diavlos-cli wait --timeout SECONDS HANDLE JOB` prints all output of the job and exits
  with its status. With `--max-lines N`, it prints only the start and the end of a longer output. If
  the time elapses, it exits with 1, and you can call it again.
  `diavlos-cli logs HANDLE JOB` prints the output so far. `diavlos-cli cancel HANDLE JOB` ends it.
- `diavlos-cli push HANDLE LOCAL REMOTE` and `diavlos-cli pull HANDLE REMOTE LOCAL` copy a file or
  directory. Use absolute paths in the session.
- `diavlos-cli forward HANDLE REMOTE_PORT` prints a local port that reaches the port of the session.
  `diavlos-cli reverse-forward HANDLE LOCAL_PORT` prints the address in the session that reaches a
  port of this machine. To close one early, give its port on this machine to `remove-forward` or
  `remove-reverse-forward`.
- `diavlos-cli terminate HANDLE` ends the session, its jobs, and all its forwards. You need not close them
  first. It does not find a process that was started with `setsid`. End only the sessions that you
  created.

Each call of your shell tool makes you read your whole context again, so use few calls and short
output:

- Put all steps that do not need a decision from you in one call. Give the session a short NAME that
  no other session has. Keep the job ID in a variable, and print it once for later calls. End the
  session in the same call, unless the job still runs:
  `diavlos-cli create tmux b1 WORKSPACE; job=$(diavlos-cli start b1 'make > build.log 2>&1');
  echo "$job"; diavlos-cli wait --timeout 500 --max-lines 20 b1 "$job"; echo "status $?";
  diavlos-cli exec --timeout 30 b1 'grep -n error build.log | head; tail -n 5 build.log';
  diavlos-cli status b1 | grep running || diavlos-cli terminate b1`
- Let `wait` take longer than the job needs, and give your shell tool an even longer timeout.
- Write long output to a file, and print only the lines that you need.
- A file in the workspace stays after `terminate`.

Commands have an empty input. Keep secrets out of command text, because other users can see it. An
error of Diavlos itself starts with `diavlos-cli:` on stderr.
Details: https://github.com/ipapadop/diavlos/blob/main/docs/agent-guide.md
```
