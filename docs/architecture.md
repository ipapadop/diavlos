<!-- SPDX-License-Identifier: Apache-2.0 -->

# Architecture

This page describes the components of Diavlos, the design rules that they follow, the reason for
each rule, and where the code is. The component pages describe how to use each feature.

Diavlos manages remote and local shell-like sessions across Docker, tmux, screen, dtach, SSH, and
local transports. It is a small orchestration layer. It creates sessions, rebuilds them from a
registry, runs commands, opens interactive shells, and synchronizes files.

This page uses these terms:

| Term | Meaning |
|---|---|
| Caller | The machine that runs Diavlos |
| Session host | The machine where the session runs; for a session without a host, the caller |
| Handle | The identifier of a session, and the key of its record |
| Record | One registry entry |
| Runtime | The tmux, screen, dtach, or container process that a session runs on |
| Release | To undo the ownership of a resource, such as a runtime, a mount, or a forward |

## Components

```mermaid
flowchart TD
    App["Your application"] -->|"create_session / get_session"| Diavlos
    App -.->|"serializes registry.data"| Storage[("Your storage")]

    Diavlos --> Factory["SessionFactory"]
    Diavlos --> Registry["SessionRegistry<br/>(in-memory, schema-validated,<br/>per-session user_data)"]

    Factory -->|"create / rebuild"| Session["Session"]
    Session -->|"schema + entries"| Registry
    Session -->|"sync_from_manifest"| Manifest["resolve_manifest"]

    Session --- Docker["DockerSession"]
    Session --- Tmux["TmuxSession"]
    Session --- Screen["ScreenSession"]
    Session --- Dtach["DtachSession"]

    Docker --> SDK["Docker SDK"]
    Session --> Transport["Transport"]
    Transport --- Local["LocalTransport<br/>(subprocess, file copy)"]
    Transport --- SSH["SSHTransport<br/>(ssh, scp)"]
```

| Component | Responsibility | User documentation |
|---|---|---|
| `Diavlos` | Entry point. Coordinates session creation, session lookup, and registry access. | [Sessions](sessions.md) |
| `SessionFactory` | Maps each session type to a session class, then creates or rebuilds the session. | [Custom backends](custom-backends.md) |
| Session | A runtime environment: a Docker, tmux, screen, or dtach session. Runs commands and moves files through a transport. | [Sessions](sessions.md) |
| Runtime | Starts, inspects, and releases what a session runs on, from registry records alone. | [Custom backends](custom-backends.md) |
| Transport | Runs commands and transfers files, locally or over SSH. | [Transports](transports.md) |
| `SessionRegistry` | Holds the session metadata in memory. | [Registry](registry.md) |
| Mounts | SSHFS mounts of caller directories that a session owns. | [SSHFS mounts](sshfs-mounts.md) |
| Forwards | Port forwards and reverse forwards that a session owns. | [Forwards](forwards.md) |
| Manifest | A JSON file that lists file mappings to synchronize as a batch. | [Copying files](sessions.md#copying-files) |

These rules apply to the components:

- Each session class declares the schema of the data that it stores in the registry.
- Docker sessions use a transport and also drive containers through the Docker SDK.
- The application decides how to persist the registry. `SessionRegistry` depends on no format and
  keeps its data in memory. `FileSessionRegistry` is optional, and only it depends on JSON and a file.
- The registry is in `diavlos.registry` and does not depend on the session package.
- A session type is a name. `register_session` adds a name for a custom backend. The registry
  refuses a record of a type that is not registered.

### One host for each Diavlos object

A `Diavlos` object serves one host. It refuses a record of another host with `SessionHostError`.
Through the wrong host, a running session looks vanished, and Diavlos would release it.

### SSH connections

`SSHTransport` uses two shared SSH masters:

- Commands and transfers share one master. It forwards nothing from the caller's ssh_config.
- Interactive attaches share another master. It applies the caller's ssh_config, except for a
  `RemoteCommand`.

The masters are separate for two reasons. A master keeps the port forwardings that any client adds.
It also forwards an agent or X11 display only if its own options allow it. One shared master
would either deny an interactive attach the agent or give later commands its forwardings. See
[Shared connections](transports.md#shared-connections).

## Executables rule

One class variable names each program that Diavlos runs. As a result, a known installation path is
set in one place.

- `executable` names the tool that a class drives.
- `<tool>_executable` names a helper that the class also calls. The one variation is
  `unmount_executables` of the SSHFS provider, which lists the FUSE unmount programs in order of
  preference.
- Sessions read the `executable` of their runtime. Forwards read `SSHTransport.executable` from
  that class itself, not from a subclass.
- No session record holds an executable. If you change an executable while records exist, Diavlos
  probes their sessions through the new program.
- POSIX utilities inside shell snippets are left to `PATH`.
- Every executable is quoted where it is rendered into a command.

See [Executables](configuration.md#executables) for how to set them.

## Session root

Every working file that a session keeps on the session host is under one directory, the session
root: `diavlos-session-<handle>`, in `/tmp` or in the `session_root_parent` of the caller. It holds these subdirectories:

| Subdirectory | Content |
|---|---|
| `exec` | The `exec_cmd()` spool of a tmux, screen, or dtach session |
| `jobs` | The files of the [jobs](#jobs) of a tmux, screen, or dtach session |
| `docker` | The staging directories for Docker copies |
| `dtach` | The dtach socket, the FIFO, and the optional output log |
| `screen` | The private `SCREENDIR` of a screen session, with its socket |
| `mounts` | The staged and late mount points of a Docker session |

`create_session` in `session/lifecycle.py` makes the session root with mode 0700 before anything
on the session host names the handle. As a result, no other user can create the root, or anything
in it, first. Creation refuses an existing path that is not a directory of the session user with
mode 0700. The record names the root in `session_root`, and Diavlos records each step before
it takes the step.

Only the creation computes the path of the root. Everything after it takes the path from the record,
with `recorded_session_root()`. That function accepts only a normalized absolute path whose last part
is `diavlos-session-<handle>`, so a damaged record cannot point the removal at anything else.

Before the creation records anything, it checks a `session_root_parent`. The directory must belong to
the session user or root, and other users must not be able to write to it, unless it has the sticky
bit. Otherwise, another user could rename the root and put a directory of their own in its place.
Diavlos does not check `/tmp` if the caller chose nothing, or the directories above the parent.

Cleanup removes the session root last, after it releases the runtime, the forwards, and the mounts:

1. It removes the spool, the jobs, and the staging directories recursively, by their own paths.
2. It removes the root itself with `rmdir`.

Because of this order and the use of `rmdir`, the removal never descends into a mount.

## Record rules

### Handles

`schema.validate_handle_id` is the one rule for handle IDs. Handles name paths on the session host
that cleanup removes, so an unsafe handle must never reach a path. Diavlos applies the rule at these
points:

- when a record is loaded or stored
- when a session is built
- when the mount manager or a forward manager of a session is built

### No backwards compatibility

The registry accepts only the record shape that the current code writes. It refuses any other shape
when a record is loaded or stored, and it never migrates a record. Do not add code paths, defaults,
or fields for records that an earlier version wrote.

`FileSessionRegistry` refuses only the record, not the file, so that one record cannot block the other
sessions. It keeps the record in the file unchanged, because it is the only trace of what its session
owns. Diavlos never acts on it, because it cannot prove what it created.

### Validated values

Docker and dtach stop timeouts are validated when a record is loaded or stored, at creation, and at
release.

`ContainerOptions` is never recorded, because it can hold secrets. See
[Container options](sessions.md#container-options).

## Session lifecycle

A record has one of three states:

| State | Meaning | Next states |
|---|---|---|
| `creating` | Diavlos is creating the session. | `active`, `cleanup_pending` |
| `active` | The session is usable. | `cleanup_pending` |
| `cleanup_pending` | A release began and did not yet end. | None; the record is deleted when the release ends |

Each owned resource also has an acquisition state: `planned`, `acquiring`, `restoring`,
`owned`, or `released`. Only mounts reach `restoring`. Cleanup releases a resource only if its
state is `acquiring`, `restoring`, or `owned`.

### Creation

Diavlos records each step before it takes the step. As a result, the registry alone is enough to
clean up an interrupted creation. The shared protocol has this order:

1. Validate the mounts and forwards, and run the preflight check of the runtime.
2. Store a complete provisional record in the state `creating`.
3. Create the session root.
4. Make the declared mounts.
5. Start the runtime.
6. Start the forwards, then the reverse forwards.
7. Record the runtime data and change the state to `active`.

A failure rolls back what the attempt acquired. `SessionSetupError.failed_step` names the step that
failed.

### Automatic creation

`create_auto_session()` picks a session type and then uses the same creation. These rules apply:

- **Isolation is explicit.** Docker takes part only if the caller asks for isolation. Otherwise, a
  host without tmux would move a command into a container that lacks the files of the host.
- **One command checks the host.** It holds a snippet of each shell tool and the check of the
  workspace. Each snippet has a time limit and prints between markers of its own, so a tool that
  hangs or fails does not affect the others. The check writes nothing on the host.
- **Blame the tool only for its own failure.** The next type is tried only after a failure in the
  `preflight` or `runtime` step whose rollback is complete. After any other failure, a second
  attempt could leave two sessions, or hide a mistake of the caller.
- **Stop in case of doubt.** In the `runtime` step, only a `SessionSetupError` of the runtime, or a
  command that exits with an error, says that the tool refused. After any other error, such as a lost
  connection to the Docker daemon, the tool can still start the session later. This rule holds for every type, so `automatic.py` knows no error of a backend.
- **A name that cannot be used stops the call.** The caller chose the name, so a
  `SessionNameError` never leads to the next type. A name that is not valid is refused before the
  check of the host, so that the result does not depend on its tools.
- **A class opts in itself.** An inherited `automatic` does not count. Otherwise, a registered
  subclass would take part although its author did not choose that.
- **Nothing is remembered.** Each call checks the host again, so the same host and arguments give
  the same type.

See [Automatic sessions](sessions.md#automatic-sessions).

### Release

A release changes the state to `cleanup_pending` first. It then releases the runtime, the forwards,
the reverse forwards, the mounts, and the session root, in that order. It deletes the record last.
Only `terminate_session()`, `cleanup_session()`, `reconcile()`, and `terminate()` of a session
release. `get_session()` does not, because the files of jobs can outlive the runtime, and a caller
that only wants to read would delete them. If a resource cannot be released, the record stays, so
that a retry can finish the release. See [Interrupted sessions](registry.md#interrupted-sessions).

Every release or rollback of something on a host runs inside `releasing`, from
`transport/releasing.py`. `SSHTransport` then limits each of its commands to `cleanup_timeout` plus
the `stop_timeout` of the session, if the transport has no `timeout`. Without this limit, a release
could wait forever for a host that stopped answering.

### Processes that outlive a runtime

A release also kills the processes that outlive the runtime, unless the caller passes
`terminate(kill_children=False)`. The running runtime leads to these processes. The record names
their POSIX session IDs in `process_sessions` before the runtime is released, so that a retry can
finish the work.

The record also holds the boot of the host and the time at which the IDs were seen. These values
distinguish the recorded processes from later processes with the same ID. The field has two special
values:

- An empty record means that a retry must still look for the processes.
- `None` means that the processes are kept.

The shell of a session can end by itself, and then no runtime leads to its processes. A release then
uses two other sources:

- **The jobs.** The `pid` file of a job names its process and its POSIX session. If the process, its
  start time, and the boot match, the job proves that the POSIX session is the recorded one.
- **The terminal.** After the runtime starts, the record gets a `terminal` field with the POSIX
  session of the first shell, or of each window that screen opens at the start. The host can give the same ID to a later login, and a process that is
  left can be younger than the record, so the ID and the time prove nothing. The field therefore also
  names a variable that every process of the session inherits. For tmux it is `TMUX`, which names the
  tmux server and the session number, because tmux before 3.2 cannot set another one at creation.

A release asks all sources, because a shell can end while another window of its runtime still runs.
It kills a process only with such proof. The field is absent if the host cannot give the
information, and such a session can still be created.

See [Ending a session](sessions.md#ending-a-session).

### Sessions without a record

`unrecorded.py` finds and ends sessions that no record names, as after the registry is lost. It is the
one exception to the release from the record, and has rules of its own:

- **A mark is not a proof of ownership.** Another registry can hold the record. So a search only
  reads, and a release needs the whole handle from the caller. Nothing releases all that is found.
- **The release goes through a record.** It builds one from the marks, in a `SessionRegistry` of its
  own, and releases that as any other. The registry of the caller does not change. After a crash, the
  next search finds what is left.
- **The record says that the session root is released**, so that this release leaves it. Diavlos then
  removes the root only if the mount table of the host names nothing in it, because no record tells
  what was mounted. It removes the mount points with `rmdir`.
- **The jobs go before their files.** Only the session root leads to a job that outlived its session,
  so Diavlos ends the jobs before it removes a root that is all that is left.
- **Doubt stops the release.** If several things have one handle, or tmux fails while only a session
  root is found, Diavlos refuses before it changes anything.

`Runtime.find_marked()` finds the runtimes that carry a handle. dtach and screen have no mark, so
their session roots lead to them.

### macOS hosts

A command tests for the program or file that it needs, not for the system, and only the session host
can run that test. If a replacement works on one system only, it checks the system itself. A test that
cannot tell must choose the safe answer. A host without `fusermount`, for example, needs
`allow_other` for a mount.

Diavlos identifies a process by the ID of the boot, its start time, and its POSIX session. Linux
gives these in `/proc`. On macOS, no program prints the session, or a precise start time. The programs
in `host_fallbacks.py` therefore make the system calls with the Perl that macOS includes. These rules
apply:

- The commands use `/proc` if the host has it, so the commands for Linux are the same on every Linux host.
- Time is measured by a clock that no one can set. In `/proc`, that is the start of a program that starts
  now, because Android does not let apps read `/proc/uptime`.
- The programs refuse to run on a host that is not macOS, because the numbers of its system calls
  differ.
- A program that cannot identify a process fails. Diavlos then reports an error and does not signal
  the process, and does not call it gone.
- A recorded start time is in the unit of its host. Compare it only with another start time from the
  same boot of the same host.
- On macOS, the start of a job comes from the clock of the day, which every user can read but which
  can be set. It shows only whether two processes are the same one. The start of a session comes from
  a clock that is never set, so it also shows which of two processes is older. Never compare the two.

### Runtime ownership

- **tmux**: When Diavlos creates a tmux session, it tags the session with its handle in the user
  option `@diavlos-handle`. Every command finds the session by that tag, not by the recorded name,
  because a user can rename the session. If several sessions have the tag, every command fails.
  Another pane can outlive the first one. `probe()` therefore reports the session as gone if the
  recorded pane is closed or dead. A pane that a user moved to another tmux session is neither. A
  session that names no pane counts as running, because nothing shows that its shell has ended.
  `needs_kill()` ignores the pane, so that a release still ends the tmux session.
- **dtach**: A dtach session keeps its socket, its FIFO, and its optional output log in
  `<session root>/dtach`. This path comes from the session root. The session owns that directory and its
  process. The check for that process and the signals to it ignore the processes of other users, even
  if their command line matches. Before a release removes the files, it confirms that the process has
  exited. If the process still runs after the recorded grace period, measured in elapsed time, the
  release sends `SIGKILL`. The log exists because dtach keeps no scrollback that `capture_output()`
  could read.

  The process can outlive the shell: a job keeps the terminal open. The subshell around the shell
  therefore leaves the file `ended` in the directory. With that file, `probe()` reports the session
  as gone. `needs_kill()` ignores it, so that a release still ends the process and the job.
  On macOS, the `tail` that feeds the shell sees only when it writes that its reader is gone. It keeps
  the process until the release, also without a job. Nothing may wake it, so an ended session gets no
  more lines: macOS closes the terminal with the leader of its session, and a release could then no
  longer find the job.

- **screen**: A screen session has a `SCREENDIR` of its own in `<session root>/screen`, so no command
  can reach another session. The configuration file of a user can open more windows, also before the
  one of Diavlos. The shell that Diavlos starts therefore first writes its process ID and the number
  of its window to the file `shell` in that directory. Commands and output use only that window.

  The screen process can outlive the shell: another window keeps it, and a process that holds the
  terminal keeps the window for about 10 seconds. `probe()` therefore reports the session as gone if
  the recorded shell is no longer a child of the screen process. A missing file proves nothing, so the
  session then counts as running. `needs_kill()` ignores the shell, so that a release still ends the
  screen process and its other windows.

  A release kills the children of the screen process, so that process must be the right one. Diavlos
  finds it by its owner and by its command line, which names the directory. The names of the sockets in
  the directory prove nothing: a program in the session can make a file there, and the process ID of a
  screen that was killed can belong to another process by now.

### Command results in tmux, screen, and dtach

A tmux, screen, or dtach shell takes a line of text and reports nothing back. The spool in the
session root therefore collects the exit code and the output of each `exec_cmd()` call. The input of
the command is empty, because the shell reads its next line from the same terminal. The command runs
in the session's own shell, or in a subshell if the call gives `cwd` or `env`. See [Running
commands](sessions.md#running-commands).

The terminal of a tmux session is shared with the people who attach to it. Two rules keep a command
and its result together:

- **One pane.** The creation records the ID of the first pane in the user option `@diavlos-pane` of
  the tmux session. Commands, interrupts, and output use only that pane. If the option is missing or
  the pane is closed, they fail, because the shell of another pane has another state.
- **Proof of the start.** Diavlos deletes what waits on the input line, but cannot do so in every
  state of a shell. The script that sources the command therefore first writes the file `started`. An
  exit code without it belongs to something else, and `exec_cmd()` raises an error.

Each call to the host costs round trips, so `exec_cmd()` makes few of them:

- **The host waits.** The call that reads the result first waits for it on the host. It ends before
  the next check that the session is alive, and within half of the time limit of the transport.
  `Transport.wait_slots` limits these calls for each shared connection of a process: sshd allows 10
  sessions on a connection by default, and each waiting call uses one. A call whose caller is gone
  ends at its next look, because it can no longer write.
- **One call reads the result.** Its answer can be lost with the connection, so it only marks the
  directory of the command as read, and the caller can repeat it. A later read removes the
  directories that were marked some time ago. A removal in a call of its own would make each command
  slower by the time of a call, so only a large result is removed in that way.
- **The host cuts a long output.** If the caller limits the output, the call that reads the result sends
  only the size and the end of each file.
- **One call starts the command.** tmux takes a line at once, so the call that writes the spool also
  types the line. A time limit keeps a tmux that hangs from holding the resource lock. A dtach FIFO
  can block, so its line is sent on its own, outside the resource lock.

A call that fails without an exit code may have lost only its answer. Such a read is repeated. The call
that starts the command is not, because the command could then run twice. `Transport.may_recover()`
stops the repetition after a rejected login, because more attempts could lock the caller out. If the
wait gives up, the error names the directory of the command, so that the caller can still find the
result.

### Interrupts in tmux and dtach

`SpooledSession.interrupt()` frees a shell that a command keeps busy. The rules are:

- **Proof.** The shell takes its lines in order. A command that runs after the interrupt therefore
  proves that the shell is free, and that every earlier command without a result will never report
  one.
- **Dropped commands.** `interrupt()` lists the commands without a result before it sends the
  interrupt. The command that is the proof gives those that still have none a mark in place of the
  exit code, so that their callers stop waiting. It runs in the shell of the session, so it also
  does this if `interrupt()` loses the connection. `interrupt()` then cancels the jobs that were
  pending.
- **tmux.** Ctrl+C goes to the terminal, which also drops the lines that wait there.
- **dtach.** Ctrl+C on the terminal would also end the `tail` that feeds the shell. Diavlos
  therefore sends `SIGINT` to the shell and to its descendants, the shell first. The shell reads a
  pipe, so by default it would end. A trap, `INTERRUPT_TRAP`, ends only the command instead. In
  bash, it leaves every function and script of the command. In other shells, it leaves only the
  innermost one. Diavlos sends no signal to a shell that does not catch it.

### Jobs

A job keeps its whole state in files inside the session, and the registry does not record it. A
second copy of the state could go stale, and the session already owns the directory. The rules are:

- **Identity.** A job is recorded by its process ID, its start time, and the boot of the host. A
  reused process ID is therefore never taken for the job.
- **Order of a cancellation.** The job records its process and then looks for a cancellation.
  `cancel()` marks the cancellation and then looks for the process. One of them always sees the
  other, so a job whose line is still queued in the shell never starts after it was cancelled.
- **Order of a probe.** A probe looks for the process first and for the exit code second. A job that
  ends in between is finished, not lost.
- **Process group.** The shell starts a job under `set -m`, so that the job has a process group of
  its own. `cancel()` signals that group and the groups of the descendants of the job, because a
  program such as `timeout` makes a group of its own. It ends the rest of the group also if only the
  recorded process is gone, which a retry after an interrupted cancellation needs. It refuses a
  group that the shell of the session is in.
- **Full disk.** A file that cannot be written stays empty. An empty exit code counts as missing,
  and a job whose process cannot be recorded does not run, because nothing could cancel it.
- **Ownership.** A job directory that does not belong to the session user counts as absent. Its
  files could otherwise name a process to kill.
- **Reads.** Output is read by byte offset and as base64, because a transport decodes what it
  returns and a read can cut a character.
- **Ended sessions.** The files are enough to read and cancel a job, so `get_ended_session()` needs
  only the session root from the record. A job that had not started is lost, because no shell is left.
- **Docker.** A job is a detached exec, because the container has no shell that belongs to the
  session. Its files are in the container, and go with it.

## Mounts

A session can own SSHFS mounts of caller directories. Tmux, screen, dtach, and Docker sessions
support them. A mount is declared at creation, or added and removed while the session runs.

### Validation

A Docker session validates its mount arguments before it opens its Docker client. The shared
lifecycle uses the same validator before it records or acquires a resource.

### Mount points

A tmux, screen, or dtach session has its mounts at their target paths. A Docker container has a
mount namespace of its own, so Diavlos stages its mounts in `<session root>/mounts` and the
container binds them:

| Mount | Path in `<session root>/mounts` | Reason |
|---|---|---|
| Staged, declared at creation | `<tag>` | No other mount ever uses its mount point. |
| Late, added while the session runs | `late/<target name>` | This is the name that the container sees. |

A Docker session takes late mounts only under a `late_mount_root` that is bound with `rslave`
propagation. This propagation lets a mount that is made on the host after the container starts
appear in the container. The bind is read-only, because the host mounts at paths in this directory,
and the container must not be able to replace them. See
[Adding and removing mounts later](sshfs-mounts.md#adding-and-removing-mounts-later).

### Identity

Each mount has a random tag, which names it in the mount table (`-o fsname=`). Diavlos records the
tag before it makes the mount. Release, health probes, and reconciliation act only on the mount with
that tag. They report any other mount at the path as `MountHealth.FOREIGN`. See
[Mount identity](sshfs-mounts.md#mount-identity).

### Release of a mount

A release acts on the recorded host path and tag alone. It never reads the SSHFS configuration, so a
malformed or missing configuration cannot block a release.

An attempt that is recorded as `acquiring` or `restoring` may still run on the session host.
`MountProvider.stop_unfinished()` ends that attempt before the mount counts as gone or is made
again. Otherwise, the mount could appear later.

## Forwards

A session can own two kinds of port forward:

- A forward offers a port of the session locally, on the caller.
- A reverse forward makes a port of the caller reachable from the session. The session host may
  choose the port on its side.

Both kinds can be added and removed while the session runs, like mounts. See
[Port forwards](forwards.md#port-forwards) and [Reverse forwards](forwards.md#reverse-forwards).

### One SSH master for each tunnel

Each tunnel is an SSH master on the caller. The record names the control socket of the master, so
that a later process can close it. The record holds no process ID, because that ID could become
stale and name another process.

The socket can vanish while its master runs, so a missing socket does not prove that the tunnel is
closed. A release therefore also looks for a process of this user whose arguments start a master
with the recorded control path. The path holds the handle of the session, so no other process has
it.

A master clears the forwardings of the caller's ssh_config. Diavlos then gives the master its own
forwarding through the control socket. One command cannot do both, because the option that clears
the configured forwardings also clears those on the command line.

Each `ssh` command that manages a tunnel has a time limit, because it runs while the lock of the
session is held. The CLI also keeps other commands from the session then.

### Forwards that cannot be restored

A rebuild tries every tunnel once. One that fails is logged, not raised: commands do not need it, and
only a rebuilt session can remove it. It stays recorded as `acquiring`, so that the next rebuild
closes what may be left of it and tries again. A mount that fails does raise, because a command that
runs without it could write to the wrong place.

### Docker sessions on a remote host

- Late forwards are tunneled to the network address of the container.
- A rebuild of the session moves any tunnel whose container target changed.
- Reverse forwards listen on the gateway of the container. If the daemon reports another kernel than
  that of its host, as on macOS, the gateway is in a virtual machine. They then listen on the loopback
  of the Docker host, which containers reach as `host.docker.internal`.
- Diavlos accepts such a reverse forward only after `ss`, or `netstat` without it, confirms that
  sshd bound it to that address. sshd can ignore the requested address and still report success.

## Asyncio and cancellation

Diavlos is an asyncio library and has no synchronous API. For the rules that apply to your
application, see [Concurrency](concurrency.md#concurrency) and
[Cancellation](concurrency.md#cancellation).

### Event loop

- Every function that reaches a host is a coroutine.
- The objects of one registry belong to one event loop.
- Registry access, `Session.close()`, and the `forwards`, `mounts`, and `reverse_forwards`
  properties are synchronous.
- A change of a `FileSessionRegistry` blocks the loop until it is on disk. Every step is recorded
  before it is taken, so the step would have to wait in any case.
- Nothing else may block the loop.
- Only `concurrency.py` starts a thread. `tests/unit/test_static_conventions.py` enforces this
  rule.

### Child processes and threads

A child process is awaited through `transport/process.py`. That module kills and reaps the child
when the call times out or is cancelled.

Every Docker SDK call runs through `concurrency.call_in_thread`, in a daemon thread of its own, for
two reasons:

- The SDK cannot give up a call that a timeout or a cancellation stops waiting for.
- A thread of a pool would keep the process from exiting.

A local file copy runs the same way. When it is cancelled, it stops between two files.

### Steps that must end

A cancelled command can still take effect on a host after a cleanup has looked for its result. For
such a step, `concurrency.settled` makes a cancelled task wait. By default, the wait ends after
10 seconds or at a second cancellation. These steps are settled:

- creating the session root, or the spool, a job, or a staging directory in it
- starting a job, and cancelling one
- removing a Docker staging directory
- creating a mount directory, and making a mount
- starting the runtime
- starting the SSH master of a forward
- removing a container
- releasing a runtime and killing the processes that outlive it, as one step
- removing a mount or forward together with its record, as one step
- rolling back a failed creation or addition

Some waits differ from the default:

| Step | Limit of the wait after a cancellation |
|---|---|
| Starting a container | None. `Runtime.acquire_grace` states this, because nothing can stop the start. |
| Starting a child process on the caller | None, so that the child can be killed and reaped |
| Copying a local file | None for the file in progress; the copy then stops |
| Removing a container on its own | 10 seconds plus the stop timeout. As part of the release in the next row, the limit of that row applies. |
| Releasing a runtime and killing its processes | 10 seconds plus twice the stop timeout, because each part can use the full timeout |

A step that outlasts its wait may still take effect. In that case, `concurrency.was_abandoned`
tells the calling code to skip the rollback, and the record is kept. The SSH master of a forward is
the exception: it runs on the caller, so Diavlos kills it and rolls back.

The start of a runtime can also outlast a failure. If `acquire()` fails and the runtime can still
start later, it sets `Runtime.may_still_start`. The creation then skips the rollback, keeps the record,
and reports a `cleanup_error`. Docker does this if the connection to the daemon is lost.

### Rollback after a cancellation

A cancelled creation rolls back as a failed creation does, and then raises the cancellation. The
same applies to a cancelled addition of mounts or forwards.

Cancelling a command over SSH ends only the local `ssh`. Therefore, Diavlos stops a cancelled
`docker cp` on its host before it removes the staging directory of the copy.

### Time limits

Limit a wait with `concurrency.within`, not with `asyncio.timeout`. Before Python 3.11.3,
`asyncio.timeout` reports no timeout in a task that is being cancelled.

## Locking and concurrency

Independent remote work overlaps as tasks, through `concurrency.map_bounded`. It never uses a
thread pool.

| Work | Order |
|---|---|
| Manifest transfers | Concurrent |
| Health probes of mounts and forwards | Concurrent |
| Runtime probes of a `reconcile()` sweep | Concurrent |
| Mount setup and forward setup | Sequential, to keep cleanup crash-safe |
| Every release | Sequential, to keep cleanup crash-safe |

### The resource lock

Adding, removing, or reconciling a mount or forward rewrites the whole recorded list. A
`ResourceLock` for each session serializes these changes. The registry holds the lock, so every
object that is built for a session shares it.

These tasks can take a lock that is already held:

- The task that holds the lock can take it again.
- A step that this task awaits in `concurrency.settled` can take it too.

No other task that the holder starts can take the lock. Therefore, work that is started through
`map_bounded` never takes it.

These operations hold the lock:

- A release holds it from start to end.
- The creation of an `exec_cmd()` spool, a job, or a Docker staging directory holds it, and first
  checks that the session is active. The command or copy itself runs outside the lock.

### Managers

The `MountManager` and `ForwardManager` of a session are bound to its handle. They read the recorded
list from the record and take the lock themselves. As a result, other code holds no copy of the list
or of the lock.

## Code map

### Core package: `src/diavlos/`

| Path | Purpose |
|---|---|
| `__init__.py` | Public API. Imports `DockerSession` on first use and adds the `NullHandler` for logging. |
| `diavlos.py` | `Diavlos`, the entry point, with `check_tools()`, `session_status()`, the `reconcile()` sweep over every record, and the calls for [sessions without a record](#sessions-without-a-record). |
| `automatic.py` | Automatic creation: the candidates, their order, and the rule for the next type. See [Automatic creation](#automatic-creation). |
| `automatic_request.py` | `AutomaticRequest`, which each session class maps to the arguments of its `create()`. Imports only models, because `session/session.py` needs it. |
| `cli.py` | The `diavlos-cli` command. See [the notes below](#the-command-line). |
| `command.py` | Command rendering, the `cd` that enters exactly one directory, and what an `exec_cmd()` call reports: the `CommandResult`, the partial output, or the end of a limited one. |
| `concurrency.py` | `map_bounded`, `call_in_thread`, `settled`, `was_abandoned`, and `within`. See [the notes below](#the-concurrency-helpers). |
| `container_options.py` | `ContainerOptions`: typed container settings of a Docker session. Its `extra` Docker SDK arguments override them, except the arguments that Diavlos sets to own the container. Does not import the SDK; `runtime/docker.py` converts it. |
| `exceptions.py` | The exception hierarchy of the package. |
| `host_fallbacks.py` | Commands that stand in for `/proc`, `timeout`, and `findmnt` on a session host without them, such as macOS, and the clock that stop timeouts use. The shell chooses on the host. See [macOS hosts](#macos-hosts). |
| `local_processes.py` | The process IDs and process arguments of the machine that runs Diavlos, on Linux and macOS. |
| `manifest.py` | JSON manifest loading and `SyncMapping` path resolution. |
| `private_directory.py` | Creates a private directory under a fixed root on the session host. Refuses a root that another user could control, and a parent directory in which another user could replace the root. Used for the session root and everything made in it. |
| `session_root.py` | `SessionRoot`: the private root of a session, the rules for its path, its record field, and the names of the subdirectories that each backend keeps in it. |
| `symlinks.py` | Refuses a copy that would follow a symlink out of what it copies: a push of a directory, and a pull from a container. |
| `session_type.py` | The built-in session types, and the rule for the name of a session type. |
| `tool_check.py` | `check_host`, the one command that checks the shell tools and the workspace on a host. |
| `unrecorded.py` | Finds and ends the sessions that no record names. See [Sessions without a record](#sessions-without-a-record). |
| `tools.py` | `Feature` and `ToolStatus`. Imports nothing from the package, so that runtimes can use it. |
| `py.typed` | Marks the package as typed. |

#### The command line

`cli.py` is also an example application, so it imports only the public `diavlos` package. It
follows these rules:

- It keeps its registry in a `FileSessionRegistry`, and locks a session with its `hold()` and
  `hold_new()`.
- It reaches each session through a `Diavlos` object for the host of that session.
- A command that changes a session holds the lock of that session from the load to the last save, so
  that no other command changes the session halfway through. `exec`, `attach`, the copies, and the
  commands for jobs release the lock before they run. A command never holds a lock that a command on
  another session needs while it contacts a host.
- If another command holds the lock of the session, the program fails at once.
- `create` locks the session before it records it, because `reconcile --incomplete` cannot tell the
  record from one that a crash left.
- Commands share the lock on the whole file, which `diavlos-cli` 0.1.0 takes alone. If another
  program holds that lock, the program tries again until it gets the lock, so that an interrupt ends
  the wait.
- `--timeout` counts from the start of the command. When it elapses, the program cancels what it
  waits for and lets it end, so that a lock is released only after the work under it has stopped.
- Each command runs in an `asyncio.run()` of its own.

See [Command line](cli.md).

#### The concurrency helpers

- `map_bounded` overlaps independent coroutine calls, up to a limit. It lets every call end, and
  then raises the first failure in item order.
- `call_in_thread` runs a blocking call in a daemon thread of its own.
- `settled` awaits work to its end, for a while even when its caller is cancelled.
- `was_abandoned` reports whether a step that `settled` gave up may still take effect.
- `within` limits a wait. It returns only after what it waited for has ended.

### Forwards: `src/diavlos/forward/`

| Path | Purpose |
|---|---|
| `models.py` | The typed models `ForwardSpec`, `ResolvedForward`, `ReverseForwardSpec`, and `ResolvedReverseForward`. |
| `records.py` | Validation and decoding of recorded forward collections. |
| `tunnel.py` | `TunnelManager`, the SSH-master lifecycle that both kinds share: recording, concurrent health checks, reconciliation, and release. |
| `master_process.py` | Finding and ending an SSH master whose control socket is gone. |
| `manager.py` | `ForwardManager`, which resolves the local ports of forwards. |
| `reverse.py` | `ReverseForwardManager`, which opens a caller port on the session host through the control socket of the master. |

### Mounts: `src/diavlos/mount/`

| Path | Purpose |
|---|---|
| `models.py` | The typed models `MountSpec`, `SSHFSConfig`, and `ResolvedMount`. |
| `records.py` | Validation and decoding of recorded mount collections. |
| `manager.py` | `MountManager`: preparation of several mounts, concurrent health probes, reconciliation, and release. |
| `directories.py` | `MountDirectories`: bounded inspection, private creation, and proven-empty removal of the directories that mounts are made in. |
| `provider.py` | `MountProvider`, the abstract interface of a mount provider. |
| `sshfs.py` | The SSHFS provider, which drives the session host. |

### Registry: `src/diavlos/registry/`

| Path | Purpose |
|---|---|
| `registry.py` | `SessionRegistry`: storage, mutation, and the `on_change` persistence callback. |
| `file.py` | `FileSessionRegistry`: the optional registry that saves each change to a JSON file. It locks the file for one change at a time, and refuses a change to a record that another process changed. |
| `session_locks.py` | `SessionLocks`, the locks behind `FileSessionRegistry.hold()` and `hold_new()`. All holders in a process share one open file, because the system drops every lock of a process that closes the file once. |
| `resource_lock.py` | `ResourceLock`, the lock between the tasks of a session. |
| `records.py` | The resource-ownership fields that the session-data schemas of the backends share. |
| `schema.py` | The shape of an entry, the lifecycle states, the handle rule, and schema validation for each type. Keeps `stages_mounts` with the schema of each type. |
| `resources.py` | `OwnedResource`, the recorded locator and state of a runtime or directory that a session owns. `ResourceState`, the acquisition state that mount and forward records hold too. |

### Runtimes: `src/diavlos/runtime/`

| Path | Purpose |
|---|---|
| `runtime.py` | `Runtime`, the base class: the check of the tool, plan, acquire, probe, kill, and release from the record, and killing the processes that outlive a runtime. `stages_mounts` and `publishes_ports` state whether a backend has a mount namespace and a network of its own. |
| `process_sessions.py` | `ProcessSessions`, the recorded POSIX session IDs of processes that can outlive a runtime, and `Terminal`, the recorded POSIX session of its shell. |
| `named_runtime.py` | `NamedRuntime`, the base class of the tmux and screen runtimes, which the caller names: the rule for the name, the record, and the lookup of the shells. |
| `tmux.py` | The tmux runtime. |
| `screen.py` | The screen runtime. |
| `dtach.py` | The dtach runtime. |
| `docker.py` | The Docker runtime. |
| `docker_network.py` | `ContainerNetwork` and the rules for how the ports of a container are reached. The Docker runtime uses them at creation, and its session uses them while it runs. |
| `docker_late_mounts.py` | `LateMountRoot`: the validation, bind, and target rules of the late-mount directory. Shared by the Docker runtime and its session in the same way. |
| `docker_errors.py` | Reports Docker SDK failures as Diavlos exceptions. |

### Sessions: `src/diavlos/session/`

| Path | Purpose |
|---|---|
| `session.py` | `Session`, the abstract base class, with the shared synchronization and context behavior. |
| `spooled_session.py` | `SpooledSession`, the base class of tmux, screen, and dtach sessions. Its `exec_cmd()` runs through the spool. A backend supplies only `_send_line()`, `_send_interrupt()` if it can interrupt its shell, and `_line_command()` if its shell takes a line at once. |
| `named_session.py` | `NamedSession`, the base class of tmux and screen sessions: the rebuild from the record, `run_cmd()`, and the name of an automatic session. |
| `spool.py` | Collects exit codes and output for tmux, screen, and dtach. |
| `ended_session.py` | `EndedSession`, the jobs of a session whose runtime is gone. |
| `job.py` | `Job`, a command that outlives its caller, `JobHost`, through which a backend starts and reads one, and the functions that find the jobs of a session. |
| `job_files.py` | The files of a job, and the shell commands that write, probe, read, and cancel it. |
| `lifecycle.py` | Crash-safe state transitions, the shared creation protocol, and aggregate cleanup. |
| `terminating.py` | `terminating()`, which ends a session at the end of an `async with` block. |
| `docker_session.py` | The Docker session, based on the Docker SDK. `SessionFactory` or the `__getattr__` of a package imports it on first use, so that importing Diavlos skips the SDK. |
| `docker_data.py` | The schema of a Docker record, registered without importing the SDK. |
| `tmux_session.py` | The tmux session. |
| `screen_session.py` | The screen session. |
| `dtach_session.py` | The dtach session. |
| `session_factory.py` | Registration, creation, and rebuild of sessions, and the order of the types for automatic creation. |

### Transports: `src/diavlos/transport/`

| Path | Purpose |
|---|---|
| `transport.py` | `Transport`, the abstract base class. |
| `process.py` | `run_process`, the awaited replacement for `subprocess.run` that both transports use. |
| `local_transport.py` | `LocalTransport`, based on subprocesses and file copies. |
| `ssh_transport.py` | `SSHTransport`, based on SSH and SCP, multiplexed over a master connection. |
| `releasing.py` | `releasing`, which marks a release so that `SSHTransport` limits the time of its commands. |

### Tests: `tests/`

| Path | Purpose |
|---|---|
| `unit/` | Unit tests for Diavlos, sessions, transports, manifests, and exceptions. |
| `unit/test_static_conventions.py` | Enforces the rules for blocking calls, threads, and `TYPE_CHECKING`. |
| `unit/test_logging.py` | Enforces the logging rules. |
| `unit/test_skill.py` | Compares the skill, the quick reference, and the manifests with the code. |
| `unit/session/test_custom_backend.py` | Runs the custom backend example on a real local shell. |
| `integration/` | Opt-in tests against real tmux, screen, dtach, Docker, SSH, and SSHFS. See [Integration testing](integration-testing.md). |
| `release/` | Contract tests for distribution metadata and workflows. |
| `test_examples.py` | Runs the interactive example and the forward example against fake sessions. `integration/test_examples.py` runs all examples except the forward example and the custom backend on real sessions. |
| `processes.py` | Finds and ends POSIX sessions on Linux and macOS, and marks the tests of Linux commands. |
| `waiting.py` | Waits for a condition or a job status, for the unit and integration tests. |

### Examples: `examples/`

| Path | Purpose |
|---|---|
| `interactive.py` | An interactive shell in each session type, local or over SSH. |
| `forward.py` | Port-forward workflow. |
| `custom_backend.py` | A complete custom backend. |
| `commands.py` | Commands, their results, and the text of the terminal. |
| `jobs.py` | Durable jobs. |
| `registry.py` | A saved registry, and recovery from a second program. |
| `files.py` | File copies and manifests. |
| `parallel.py` | Several sessions at the same time. |
| `container.py` | Container options. |
| `reverse_forward.py` | Reverse-forward workflow. |
| `mounts.py` | Mounts declared at creation and added later. |
| `README.md` | How to run each example, and what it needs. |

### Token benchmark: `benchmarks/`

| Path | Purpose |
|---|---|
| `__main__.py` | Runs agents on the tasks, or compares the results of a file. |
| `tasks.py` | The prompts, the files, and the check of each task. |
| `agents.py` | Starts and stops agents, also for `evals/`. |
| `measure.py` | Counts the tokens of an agent, and writes the comparison. |
| `results.csv`, `RESULTS.md` | The recorded results. `tests/unit/test_benchmarks.py` keeps them the same. |

### Agent skill: `skills/` and `evals/`

| Path | Purpose |
|---|---|
| `skills/diavlos/SKILL.md` | What an agent loads with the skill. `tests/unit/test_skill.py` limits its size. |
| `skills/diavlos/references/` | Pages that the agent opens only for a special case. |
| `evals/cases.py` | Tasks for an agent with the skill, and the check of what is left on the machine. |
| `evals/triggers.json` | Requests that must load the skill, and requests that must not. |
| `evals/__main__.py` | Runs the agents and reports the results. |

### Release: `scripts/`

| Path | Purpose |
|---|---|
| `prepare_release.py` | Changes the version everywhere, and closes the changelog section. See [Releasing](releasing.md). |

### GitHub files: `.github/`

| Path | Purpose |
|---|---|
| `workflows/linux.yml` | Locked lint, format, type, and unit-test checks on Python 3.11 to 3.14, with a coverage minimum. Other jobs check the spelling and the workflows, test the lowest supported dependencies, and build and smoke-test the wheel. |
| `workflows/macos.yml` | The unit tests on macOS with Python 3.14, and the integration tests that need neither Docker nor screen. |
| `workflows/integration.yml` | All integration tests, with SSH and SSHFS, on a hosted runner. |
| `workflows/security.yml` | CodeQL, and dependency review of pull requests. Both run only while the repository is public. |
| `workflows/release.yml` | PyPI publication, based on OIDC. It runs the linux and macos workflows first. |
| `dependabot.yml` | Weekly updates for the Actions pins and the `uv` lock. |
| `ISSUE_TEMPLATE/`, `pull_request_template.md` | Templates for contributors. |
| `CODEOWNERS` | Review routing. |

Every action in every workflow is pinned to a commit SHA. A release test enforces this rule.

### Documentation: `docs/`

One page for each component. The [documentation table](../README.md#documentation) of the README
lists the pages.

### Repository root

| Path | Purpose |
|---|---|
| [`README.md`](../README.md) | Overview, installation, quick start, and links |
| [`AGENTS.md`](../AGENTS.md) | Rules for agents that work on this repository |
| [`CLAUDE.md`](../CLAUDE.md) | Makes Claude Code load `AGENTS.md` |
| [`llms.txt`](../llms.txt) | Index of the documentation for agents |
| [`CONTRIBUTING.md`](../CONTRIBUTING.md) | Contribution workflow |
| [`SECURITY.md`](../SECURITY.md) | Vulnerability reporting, threat model, and known limits |
| [`CHANGELOG.md`](../CHANGELOG.md) | History in the Keep a Changelog format; user-visible changes go under `Unreleased` |
| [`LICENSE`](../LICENSE) | Apache 2.0 license of the distribution |
| `plugin.json`, `gemini-extension.json`, `.agents/plugins/`, `.claude-plugin/`, `.cursor-plugin/`, `.kimi-plugin/` | Manifests that let agents install the skill. See [Agent skill](agent-skill.md#the-manifests) |
| `pyproject.toml`, `uv.lock` | Package metadata, tool configuration, and locked dependencies |
| `.pre-commit-config.yaml` | Optional local hooks that run ruff and pyright through `uv` |

## Related pages

- [Sessions](sessions.md): how to create and use sessions
- [Registry](registry.md): persistence, reconciliation, and cleanup
- [Concurrency](concurrency.md): event loop and cancellation rules for applications
- [Custom backends](custom-backends.md#rules-for-a-crash-safe-backend): rules for a crash-safe
  backend
- [Security policy](../SECURITY.md#threat-model): threat model and known limits
