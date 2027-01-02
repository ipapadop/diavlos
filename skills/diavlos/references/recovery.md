<!-- SPDX-License-Identifier: Apache-2.0 -->

# Errors and recovery

- [Errors](#errors)
- [Get the result after a lost connection](#get-the-result-after-a-lost-connection)
- [Stop a command that hangs](#stop-a-command-that-hangs)
- [Find your sessions again](#find-your-sessions-again)
- [Find sessions after the registry is lost](#find-sessions-after-the-registry-is-lost)

## Errors

`exec` exits with the status of the command. Diavlos itself exits with 1 or 2, as a command can too,
so check stderr to tell the two apart:

| Exit status | Stderr | Meaning | Next step |
|---|---|---|---|
| Not 0 | No line that starts with `diavlos-cli`, except a warning | The command failed | Read its output |
| 1 | `diavlos-cli: Command did not finish within ...` | The timeout elapsed, and the command still runs. Its output so far is printed | Wait, or [interrupt it](#stop-a-command-that-hangs). Do not run it again |
| 1 | `diavlos-cli: Job ... did not end within ...` | The timeout of `wait` elapsed, and the job still runs | Call `wait` again |
| 1 | `diavlos-cli: The session did not answer within ...` | The timeout elapsed before the command started, so it did not run | Run it again, with a longer timeout |
| 1 | `diavlos-cli: Session ... is in use by another command` | Another command changes the session or connects to it, so this one did not run | Run it again after a second |
| 1 | `diavlos-cli: Session ... no longer runs` | The session ended, so the command did not run | [Get the output of its jobs](#find-your-sessions-again), then create a new session |
| 1 | `diavlos-cli: Session ended before reporting ...` | The session ended while the command ran, for example because of `exit` or `set -e`. The output so far is printed | Check what the command did, then create a new session |
| 1 | `diavlos-cli: Session ended before it took ...` | The session ended first, so the command did not run | [Get the output of its jobs](#find-your-sessions-again), then create a new session |
| 1 | `diavlos-cli: Could not get the result of the command, which may still run ...` | The host was unreachable for a minute, until the timeout, or when the command started | [Get the result](#get-the-result-after-a-lost-connection). Do not run the command again first |
| 1 | `diavlos-cli: No session has the handle ...` | The handle is wrong, or the session was ended | Run `diavlos-cli list --json`. If it lacks a session that you created, see [below](#find-sessions-after-the-registry-is-lost) |
| 1 | `diavlos-cli: Can't read the record: ...` | The session is `unusable`, and nothing was done | See [Find your sessions again](#find-your-sessions-again) |
| 1 | `diavlos-cli: The session ran something else ...` | In tmux, other text ran in place of the command, which did not run | Look at the terminal with `capture`, then run the command again |
| 1 | `diavlos-cli: exec does not forward standard input ...` | You sent data to the input of `exec`, so the command did not run | Put the pipe inside the line, or send the data with `push` |
| Any | `diavlos-cli: warning: exec ignores standard input ...` | Your shell tool keeps the input open. The command ran as usual | Read the result. To avoid the warning, add `</dev/null` to `exec` |
| 2 | A line that starts with `usage: diavlos-cli`, then a line with `error:` | The arguments of `diavlos-cli` are wrong, and no command ran | Correct the arguments. Options go before the handle |

After a timeout in tmux, screen, or dtach, the next command waits until the first one ends. In
Docker, both run at the same time.

## Get the result after a lost connection

The error names a directory on the session host, here in place of `DIR`. When the host answers again,
read the exit code and the output from it:

```shell
diavlos-cli exec --timeout 120 HANDLE 'cat DIR/rc; echo; cat DIR/out DIR/err'
```

The first line is the exit code. Do this soon, because the files do not stay forever. For how long, and
what it means if they do not exist, see [Lost connection during a
command](https://github.com/ipapadop/diavlos/blob/main/docs/sessions.md#lost-connection-during-a-command).

## Stop a command that hangs

The status `active` does not show that the shell is free. In tmux and dtach, `diavlos-cli interrupt
HANDLE` stops the command, as Ctrl+C does. The session and its jobs go on, but the rest of the
command line does not run. If it exits with 1 because the connection failed, run it again. Otherwise,
the command ignored the interrupt, so end the session.

In screen, `interrupt` fails, so end the session and create one with `--need interrupt`. In Docker,
commands do not block each other, and `interrupt` fails.

`diavlos-cli capture HANDLE` prints what the terminal shows, for example a prompt that waits for an
answer. A dtach session has it only if it was created with `--need capture`.

## Find your sessions again

If your process was interrupted, run `diavlos-cli list --json`. It gives the name, type, host,
status, time of creation, and label of each session. `diavlos-cli inspect HANDLE` prints the record.

| Status | Meaning | What to do |
|---|---|---|
| `active` | The session runs | Continue to use its handle |
| `ended` | Its runtime is gone. Version 0.2.0 prints `vanished` | Read its jobs with `jobs` and `logs`, and `cancel` those that still run. Then `diavlos-cli terminate HANDLE` releases what is left and deletes their output |
| `incomplete` | It is being created, or its creation or release was interrupted | If no process still works on it, run `diavlos-cli terminate HANDLE` |
| `unusable` | Its record cannot be read, for example because another version of Diavlos wrote it. The session can still run | Report it to the user with the `error`. Other sessions are not affected |
| `unreachable` | Its host did not answer; `error` gives the reason | Keep it, and try again later |

**Caution:** `diavlos-cli reconcile` releases every ended session in the registry file, not only
yours. To keep your sessions apart, set `DIAVLOS_REGISTRY` to a file of your own, and use the same
value in every call. Use a registry file from one machine only.

## Find sessions after the registry is lost

If the registry file is gone, for example because your container was replaced, the sessions still
run. Find them on their host, and end one by its whole handle:

```shell
diavlos-cli list --unrecorded --host user@host
diavlos-cli terminate --unrecorded --host user@host HANDLE
```

Without `--host`, both look on this machine. **Caution:** The list also shows sessions that are in the
registry of another agent or of the user. End only one that you created, for example because its handle
is in your notes. Otherwise, ask the user. You cannot run commands in such a session; you can only end
it, which deletes the output of its jobs.

More: [durable jobs](https://github.com/ipapadop/diavlos/blob/main/docs/sessions.md#durable-jobs),
[registry file](https://github.com/ipapadop/diavlos/blob/main/docs/cli.md#registry-file).
