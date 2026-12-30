<!-- SPDX-License-Identifier: Apache-2.0 -->

# Concurrency and cancellation

This page describes which work Diavlos overlaps, how to use its objects from an event loop, and what
a cancelled call leaves behind.

## Concurrency

Diavlos runs on one asyncio event loop and starts no thread pool. A command, a transfer, or a probe
is a child process that the loop waits for. Independent work therefore overlaps when you `await` it
together, for example with `asyncio.gather()`.

Use the objects of one registry from one event loop. Do not share them between threads: the lock
that separates two changes to the mounts and forwards of a session is a lock between tasks. Calls
that block, which are calls into the Docker SDK and local file copies, each run in a daemon thread
of their own.

### Work that Diavlos overlaps

- `Session.sync_from_manifest()` runs up to `max_workers` transfers at once, four by default. It
  reports failures in manifest order, but transfers can finish in any order. If entries overwrite
  one another, such as a file copied over a directory copied earlier, pass `max_workers=1` to run
  them in manifest order.
- Mount health probes and forward health checks run concurrently when a session owns several mounts
  or forwards.
- `Diavlos.reconcile()` probes up to `max_workers` runtimes at once, four by default.

A `Session` subclass that overrides `sync_local_to_remote()` must let several calls run at once.

### Work that stays sequential

Mount setup, forward setup, and every release stay sequential, because their order makes cleanup
crash-safe.

## Cancellation

A cancelled call kills the `ssh`, `scp`, or local process that it was waiting for. `asyncio.run()`
also delivers Ctrl-C as a cancellation. What else happens depends on the call:

| You cancel | Result |
|---|---|
| [A command](#commands) | The local process ends. A command that was started in a session keeps running. |
| [A creation or an addition](#creations-and-additions) | Diavlos releases what the call made, then raises the cancellation. |
| [A release or a removal](#releases-and-removals) | The record shows what is left, and a retry continues. |
| [A copy](#copies) | The copy stops. A local copy first finishes the file in progress. |

### The 10-second wait

Some steps get 10 seconds to end before a cancellation takes effect, because what they run could
still happen after a cleanup has looked for it:

- Creating the session root or another directory.
- Making a mount.
- Starting the runtime.
- Starting the SSH master of a forward.

A second cancellation ends that wait. The start of a container and the release of a runtime have
other limits, which the sections below state.

### Commands

- **`exec_cmd()` and Docker `run_cmd()`**: The command that the call started in a session keeps
  running, as it does after a timeout. In a tmux session, the call that starts the command gets the
  10 seconds above, so a command that you cancel at its start can still run.
- **`LocalTransport.run()`**: The command runs in a session of its own, without a terminal and with
  an empty standard input. The processes that it started are killed with it, except one in a session
  of its own, such as one started with `setsid`.
- **`SSHTransport` with `batch_mode=True`**: Commands and copies also run in a session of their own,
  so Ctrl-C at a terminal reaches them only as the cancellation. Without `batch_mode`, Ctrl-C also
  ends the `ssh` at once. Use `batch_mode=True` unless `ssh` must prompt.
- **`interactive()` and `interactive_shell()`**: An `interactive()` command shares the terminal with
  your program. It gets SIGHUP and one second to restore the terminal settings, and is then killed.
  `interactive_shell()` ends its attach in this way.
- **`LocalTransport.interactive()` with a compound command**: Only the shell of the command is
  killed. Start the last program with `exec`, so that it takes the place of the shell.

### Creations and additions

A cancelled `create_session()`, `add_mounts()`, `add_forwards()`, or `add_reverse_forwards()`
releases what it made, as a failed one does, and then raises the cancellation. Three cases differ.

**The release does not finish.** If the release fails, or is itself cancelled and does not end
within 10 seconds, Diavlos keeps the record. `Diavlos.cleanup_session()` releases the remainder. A
warning in the log names a mount or forward that was left.

**A step may still take effect.** A step on the session host can fail after the cancellation, or not
end in time. Diavlos then releases nothing and keeps the record. A warning names a session that was
being created. `Diavlos.cleanup_session()` releases it once the host answers again.

If the call was `add_mounts()`, the mount in progress stays recorded in the running session:

- `remove_mount()` releases it.
- `reconcile_mounts()` and the next `get_session()` keep the mount if it exists.
  Otherwise, they give it up.
- Mounts that the call had already made stay.

`remove_mount()`, `reconcile_mounts()`, `get_session()`, and a release first stop an `sshfs` that is
still connecting on the session host.

**A container is starting.** Nothing can stop the start of a container, which may pull the image
first. A cancelled call waits for the start, however long it takes. If the start fails, Diavlos
releases it as if the call had not been cancelled. A second Ctrl-C under `asyncio.run()` skips that
wait and keeps the record.

### Releases and removals

**A cancelled release** stops between two steps. Its record shows how far it went, and
`Diavlos.terminate_session()` continues it. Two parts of a release have a limit of their own:

- Releasing a runtime and killing the processes that outlive it is one step. It gets 10 seconds plus
  twice the `stop_timeout` of the session. If it does not end in time, a retry kills the processes
  that are left.
- Nothing can stop the removal of a container. It is part of that step and has the same limit.

**A cancelled removal** with `remove_mount()`, `remove_forward()`, or `remove_reverse_forward()` is
one step. It gets the same 10 seconds as the steps above. If it does not end in time, the mount or
forward stays recorded.

**A host that stopped answering** does not block a release forever. Each command over SSH that
releases something fails after the `cleanup_timeout` of its `SSHTransport`, 60 seconds by default,
plus the `stop_timeout` of the session. If you set the `timeout` of the transport, it applies to
every non-interactive command and replaces that limit. `cleanup_timeout=None` removes the limit. See
[SSHTransport parameters](transports.md#sshtransport-parameters).

### Copies

- A local copy stops after the file in progress.
- A copy over SSH ends with its `scp`.
- A cancelled copy to or from a container also stops the `docker cp` on the Docker host, before it
  removes the staged files.

## Related pages

- [Architecture](architecture.md#asyncio-and-cancellation): the design behind these rules.
- [Sessions](sessions.md#ending-a-session): how to end a session, and its stop timeouts.
- [Registry](registry.md#interrupted-sessions): how to clean up an interrupted session.
- [Transports](transports.md): the time limits of `SSHTransport`.
- [SSHFS mounts](sshfs-mounts.md#adding-and-removing-mounts-later): mounts of a running session.
