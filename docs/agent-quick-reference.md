<!-- SPDX-License-Identifier: Apache-2.0 -->

# Quick reference for agents

This page holds a short text that teaches an agent the most common commands of `diavlos-cli`. Copy
the text into the instructions that your agent always loads, such as the `AGENTS.md` of your
project. The agent then needs no separate request to read the [skill](../skills/diavlos/SKILL.md),
which has the details. If only some of the work needs sessions, [install the skill](agent-skill.md)
instead.

```markdown
Run durable shell sessions with `diavlos-cli`. Options go before HANDLE, which is the handle of the
session, its first 4 or more characters, or the name of the session.

- `diavlos-cli create auto WORKSPACE [--host HOST] [--label TEXT]` prints a handle. The shell
  starts in WORKSPACE, and keeps its directory and exported variables between calls. With `--host`,
  WORKSPACE is an absolute path on that host. It picks tmux, screen, or dtach, and names it on
  stderr. `diavlos-cli tools [--host HOST]` shows which work.
- Use `diavlos-cli create tmux NAME WORKSPACE` only for a session that a person attaches to by NAME.
- `diavlos-cli status [--json] [HANDLE]` shows a session with its label, jobs, and forwards. Without
  HANDLE, it shows all sessions. Start with it if you take over from another agent.
- `diavlos-cli exec --timeout SECONDS HANDLE 'COMMAND LINE'` runs in that shell, prints the output
  when the command ends, and exits with its status. After a timeout, the command still runs and
  blocks the shell, so do not repeat it. Never run `exit`.
- `diavlos-cli interrupt HANDLE` stops the running command, as Ctrl+C does, and keeps the shell. It
  fails in screen, so create the session with `--need interrupt` if you may need it.
  `diavlos-cli capture HANDLE` prints the terminal. A dtach session has it only with
  `--need capture`.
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
  created. If the registry file is lost, `diavlos-cli list --unrecorded [--host HOST]` finds the
  sessions, also those of others, and `diavlos-cli terminate --unrecorded [--host HOST] HANDLE` ends
  one.

Each call of your shell tool makes you read your whole context again, so use few calls and short
output:

- Put all steps that do not need a decision from you in one call. Keep the handle and the job ID in
  variables, and print them once for later calls. End the session in the same call, unless the job
  still runs:
  `s=$(diavlos-cli create auto WORKSPACE); job=$(diavlos-cli start "$s" 'make > build.log 2>&1');
  echo "$s $job"; diavlos-cli wait --timeout 500 --max-lines 20 "$s" "$job"; echo "status $?";
  diavlos-cli exec --timeout 30 "$s" 'grep -n error build.log | head; tail -n 5 build.log';
  diavlos-cli status "$s" | grep finished && diavlos-cli terminate "$s"`
- Let `wait` take longer than the job needs, and give your shell tool an even longer timeout.
- Write long output to a file, and print only the lines that you need.
- A file in the workspace stays after `terminate`.

Commands have an empty input. Keep secrets out of command text, because other users can see it. An
error of Diavlos itself starts with `diavlos-cli:` on stderr.
Details: https://github.com/ipapadop/diavlos/blob/main/skills/diavlos/SKILL.md
```
