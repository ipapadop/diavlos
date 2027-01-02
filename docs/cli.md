<!-- SPDX-License-Identifier: Apache-2.0 -->

# Command line

`diavlos-cli` manages sessions from a shell. It records them in a JSON file, so that a later command
can find them again.

```shell
handle=$(diavlos-cli create auto /srv/project --host user@host)
diavlos-cli exec "$handle" 'make -j8 2>&1 | tail'
diavlos-cli attach "$handle"
diavlos-cli list
diavlos-cli terminate "$handle"
```

## Commands

The form of a command is `diavlos-cli [--registry FILE] [-v] COMMAND ...`. The options in this table
go before `COMMAND`:

| Option | Effect |
|---|---|
| `--registry FILE` | Uses this [registry file](#registry-file) |
| `-v`, `--verbose` | Logs each change. `-vv` logs every step |

| Command | Arguments | Options | Effect |
|---|---|---|---|
| `create auto` | `WORKSPACE` | `--host HOST`, `--label TEXT`, [`--session-root-parent DIR`](#directory-of-the-session-files), `--need FEATURE`, `--image IMAGE` | Creates a session of the first [type that works](#automatic-sessions) on the host, and prints its handle |
| `tools` | | `--host HOST`, `--json` | Shows which [types work](#tools-of-a-host) on a host |
| `create tmux` | `NAME WORKSPACE` | `--host HOST`, `--label TEXT`, [`--session-root-parent DIR`](#directory-of-the-session-files) | Creates a tmux session that starts in `WORKSPACE`, which must exist, and prints its handle |
| `create screen` | `NAME WORKSPACE` | `--host HOST`, `--label TEXT` | Creates a [screen session](sessions.md#screen) that starts in `WORKSPACE`, which must exist, and prints its handle |
| `create dtach` | `WORKSPACE` | `--host HOST`, `--label TEXT`, [`--session-root-parent DIR`](#directory-of-the-session-files), `--keep-log` | Creates a dtach session and prints its handle. The session records `WORKSPACE` but does not enter it. `--keep-log` keeps a log of the output |
| `create docker` | `IMAGE` | `--host HOST`, `--label TEXT`, [`--session-root-parent DIR`](#directory-of-the-session-files), `--name NAME`, `--forward [LOCAL_PORT:]PORT`, [container options](#container-options) | Creates a container from `IMAGE` and prints the handle of its session. `--name` names the container. `--forward` declares a [port forward](#port-forwards), and can be repeated |
| `list` | | `--json`, [`--unrecorded`](#sessions-without-a-record) | Lists the sessions with their name, status, time of creation, and [label](#labels). `--json` prints JSON |
| `status` | `[HANDLE]` | `--json` | Shows a session with its [jobs](#jobs) and [forwards](#port-forwards). Without `HANDLE`, it shows all sessions, but leaves out the jobs and forwards of a running session that has mounts or forwards, because opening it would restore them. `--json` prints JSON |
| `inspect` | `HANDLE` | | Prints the status and the record of a session as JSON |
| `attach` | `HANDLE` | | Attaches the terminal to a session |
| `capture` | `HANDLE` | `--lines N` | Prints the recent output of the terminal, without attaching. `--lines` is 200 by default. A dtach session needs `--keep-log` at creation, or `create auto --need capture`. See [Reading session output](sessions.md#reading-session-output) |
| `exec` | `HANDLE COMMAND...` | `--timeout SECONDS`, `--cwd DIR`, `--env NAME=VALUE`, [`--max-lines N`](#long-output) | Runs a command, prints its output when it ends, and exits with its status. See [Time limits](#time-limits) for `--timeout` |
| `interrupt` | `HANDLE` | `--timeout SECONDS` | Stops the command that keeps a tmux or dtach session busy. Jobs go on. See [Stop a command](#stop-a-command). `--timeout` is 10 by default. See [Time limits](#time-limits) |
| `start` | `HANDLE COMMAND...` | `--cwd DIR`, `--env NAME=VALUE` | Starts a command in the background, and prints the ID of its [job](#jobs) |
| `jobs` | `HANDLE` | `--json` | Lists the jobs of a session with their status, and escapes control characters in their commands. `--json` prints JSON |
| `logs` | `HANDLE JOB` | `-f`, `--follow`, [`--max-lines N`](#long-output) | Prints what a job wrote. `--follow` goes on until the job ends |
| `wait` | `HANDLE JOB` | `--timeout SECONDS`, [`--max-lines N`](#long-output) | Waits for a job, prints its output, and exits with its status. See [Time limits](#time-limits) for `--timeout` |
| `cancel` | `HANDLE JOB` | | Ends a job, or keeps it from starting |
| `remove-job` | `HANDLE JOB` | | Deletes the output of a job that has ended |
| `push` | `HANDLE LOCAL REMOTE` | | [Copies](#file-copies) a file or directory from this machine to a session |
| `push-manifest` | `HANDLE MANIFEST` | `--base-path DIR`, `--max-workers N` | [Copies](#copies-from-a-manifest) the files that a JSON manifest lists from this machine to a session |
| `pull` | `HANDLE REMOTE LOCAL` | | [Copies](#file-copies) a file or directory from a session to this machine |
| `forward` | `HANDLE REMOTE_PORT` | `--local-port PORT`, `--target-host ADDRESS` | Makes a port of a session reachable on this machine, and prints the local port. See [Port forwards](#port-forwards) |
| `reverse-forward` | `HANDLE LOCAL_PORT` | `--remote-port PORT`, `--local-host ADDRESS` | Makes a port of this machine reachable from a session, and prints the `ADDRESS:PORT` to use there |
| `forwards` | `HANDLE` | `--json` | Lists the forwards and reverse forwards of a session. `--json` prints JSON |
| `remove-forward` | `HANDLE LOCAL_PORT` | | Closes a forward |
| `remove-reverse-forward` | `HANDLE LOCAL_PORT` | | Closes a reverse forward |
| `mount` | `HANDLE SOURCE TARGET` | `--read-write`, [connection options](#mounts) | [Mounts](#mounts) a directory of this machine in a session |
| `mounts` | `HANDLE` | `--json` | Lists the mounts of a session. `--json` prints JSON |
| `remove-mount` | `HANDLE TARGET` | | Unmounts a directory |
| `terminate` | `HANDLE` | `--keep-children`, [`--unrecorded`](#sessions-without-a-record) | Ends a session in any state and releases everything that it owns. `--keep-children` leaves the processes that outlive the terminal running, also if Diavlos cannot kill them |
| `reconcile` | | `--dry-run`, `--incomplete` | Releases what is left of the sessions that no longer run |

### Hosts

`--host` names an SSH host, such as `user@address`. Without this option, the session host is the
local machine. On a remote host, `WORKSPACE` must be an absolute path. An empty path is refused, so
that an unset variable does not stand for the current directory.

To use only IPv4 or IPv6, see [Address family](transports.md#address-family).

SSH must authenticate without a prompt. `diavlos-cli` reaches each session through its own host. If
a host does not answer, `diavlos-cli` reports its sessions and keeps their records.

### Automatic sessions

`create auto` picks the type of the session: tmux, screen, or dtach, the first that works on the
host. It prints the handle on stdout, and `Picked TYPE` on stderr:

```shell
handle=$(diavlos-cli create auto /srv/project)
diavlos-cli exec "$handle" 'pwd'
```

The session starts in `WORKSPACE`, which must exist and must not be empty. The path follows the
[rules for hosts](#hosts). A tmux or screen session gets a random name that starts with `diavlos-`.

`--need FEATURE` picks only a type that has the feature, and can be repeated:

| Feature | The session can | Types |
|---|---|---|
| `attach` | Give the terminal to `attach` | All |
| `capture` | Show the terminal to `capture`. A dtach session then keeps a log | All |
| `jobs` | Run [jobs](#jobs) | All |
| `interrupt` | Stop a command with `interrupt` | tmux and dtach |
| `isolation` | Run apart from the host, in a container | Docker |

Docker takes part only with `--need isolation`, and needs `--image`. `WORKSPACE` is then an absolute
path in the container, also on this machine, and the container does not hold the files of the host:

```shell
diavlos-cli create auto /work --need isolation --image debian
```

For an image whose main process ends, use `create docker --command`. See
[Isolation](sessions.md#isolation).

If no type can start the session, the command exits with 1 and prints the reason for each type. See
[When the next type is tried](sessions.md#when-the-next-type-is-tried).

### Tools of a host

`tools` checks which types work on a host. It creates nothing, and does not read the registry file:

```shell
diavlos-cli tools --host user@host
```

The table has a row for each type, in the order that `create auto` prefers them, with the columns
`TYPE`, `USABLE`, `VERSION`, `FEATURES`, and `REASON`. `-` stands for a missing value. `--json`
prints a list of objects with the keys `type`, `usable`, `version`, `features`, and `reason`. The
command exits with 0 also if no type is usable. dtach lists `capture`, which needs the log that
`create auto --need capture` or `create dtach --keep-log` keeps.

### Names and short handles

Each command that takes a `HANDLE` also takes one of these:

- **The name of the session**: the name of a tmux or screen session, or of a container. A
  dtach session has no name.
- **The start of the handle**, with at least 4 characters.

```shell
diavlos-cli create tmux build /srv/project
diavlos-cli exec build 'make -j8 2>&1 | tail'
diavlos-cli terminate build
```

If several sessions match, the command does nothing, and prints their handles. This also applies to
`terminate`. Sessions on different hosts can have the same name, and a session that no longer runs
keeps its name until `reconcile` or `terminate` releases it. In a script, use the whole handle, which
always means the same session.

### Session status

`list`, and `status` without a handle, show one of these values for each session:

| Status | Meaning |
|---|---|
| `active` | The session runs |
| `vanished` | The runtime of the session is gone. `reconcile` or `terminate` releases what is left |
| `incomplete` | The session is being created, or its creation or release was interrupted |
| `unusable` | The [record cannot be read](#records-that-cannot-be-read) |
| `unreachable` | The session host did not answer, so the status is not known |

A command that names one session fails instead if its host does not answer or its record cannot be
read. [Session status](registry.md#session-status) describes the values in the library, which has no
`unreachable`.

### Exit status

| Status | Meaning |
|---|---|
| 0 | The command succeeded |
| 1 | `diavlos-cli` failed, or a timeout elapsed. The reason is on stderr |
| 2 | The command line has a syntax error, such as an unknown option. Nothing was done |
| 130 | An interrupt, such as Ctrl+C, ended `diavlos-cli` |
| 141 | The reader of the output closed it early, as `head` does |

`exec` and `wait` exit with the status of the command or job instead, which can be any of these values.
To tell the two apart, look at stderr: an error of `diavlos-cli` itself starts with `diavlos-cli:`, and
a warning with `diavlos-cli: warning:`.

### Labels

Several people or agents can share a registry file. To tell their sessions apart later, give each
session a label:

```shell
diavlos-cli create tmux build /srv/project --label "Ada: release build"
diavlos-cli list
```

`list` shows `-` for a session that another application created. `diavlos-cli` stores the label and
the time of creation as [`user_data`](registry.md) in the record. Sessions never expire, so end the
ones that you no longer need.

### Directory of the session files

A session keeps its files in `/tmp` on the session host, where the host can delete the files of a long
job. To keep them in another directory, create the directory and name it:

```shell
mkdir -m 700 ~/.diavlos
diavlos-cli create tmux build /srv/project --session-root-parent ~/.diavlos
```

With `--host`, create the directory on that host, and give its absolute path there. The later commands
do not need the option. For the rules, see [Directory of the session
root](sessions.md#directory-of-the-session-root).

### The command of exec and start

The command is one line of shell, or a program with its arguments:

```shell
diavlos-cli exec "$handle" 'make -j8 2>&1 | tail'
diavlos-cli exec --timeout 60 "$handle" ls -l
```

Put the options before the handle. Everything after the handle belongs to the command.

`--cwd` and `--env` apply to this command only. `--env` can be repeated:

```shell
diavlos-cli exec --cwd /srv/project --env CI=1 --env "NAME=two words" "$handle" ./test.sh
```

**Caution:** Other users can see the values of `--env` in the list of processes. See [Secrets in
commands](sessions.md#secrets-in-commands).

The input of the command is empty. `exec` does not send the caller's standard input to the
session. If redirected input already has bytes, `exec` refuses to run; if a pipe is still open
with no bytes available, it warns and runs without waiting for input. Use [`push`](#file-copies)
to send a file or pipe answers inside the command. See [Commands that read
input](sessions.md#commands-that-read-input).

### Time limits

`--timeout` of `exec`, `wait`, and `interrupt` limits the whole call, from its start. It includes the
time to reach the session host, so set it higher for a host with a slow connection. If the host does
not answer in time, the call fails with `The session did not answer within ...`. For `exec`, the
message adds that the command was not started.

Three things can take longer:

- A call that restores a mount or forward gets up to 10 seconds to end that step.
- A host that stops answering later gets up to 5 seconds more for the last answer.
- `wait` prints all of the output of a job that ended in time, however long that takes.

### Long output

`exec`, `wait`, and `logs` print everything. To keep a long output out of the context of an agent, set
the most lines that they print of stdout, and of stderr:

```shell
diavlos-cli exec --max-lines 20 "$handle" 'make -j8'
```

If a stream has more lines, the command prints the first quarter of the limit from its start, and the
rest from its end. A line between them says how many are left out:

```text
[diavlos-cli: 1200 lines left out; all are in /home/ada/.local/state/diavlos/sessions.json.output/HANDLE.stdout]
```

- **exec** saves the whole stream in the named file, on the machine that runs `diavlos-cli`. Only you
  can read the file. The next output of the session that is cut replaces it, and `terminate` and
  `reconcile` delete it. If the file cannot be written, `exec` prints everything. After a timeout, the
  file holds only the [end of the output](sessions.md#running-commands) that Diavlos could read.
- **wait** and **logs** save no file, because the job keeps its output. To see all of it, run `logs`
  without a limit.
- **logs --follow** does not take a limit.
- The limit counts lines. It does not shorten a long line.

### Stop a command

If the timeout of `exec` elapses while the command runs, `diavlos-cli` prints the end of the output
so far, and exits with 1. The command still runs. To stop it in a tmux or dtach session, interrupt it:

```shell
diavlos-cli interrupt "$handle"
```

See [Interrupting a command](sessions.md#interrupting-a-command).

### Jobs

A job outlives the call that starts it:

```shell
job=$(diavlos-cli start "$handle" 'make -j8')
diavlos-cli logs --follow "$handle" "$job"
diavlos-cli wait "$handle" "$job"
diavlos-cli remove-job "$handle" "$job"
```

In place of the ID of a job, you can give its first 4 or more characters. If several jobs match, the
command does nothing.

`wait` and `logs` do not change the job, so you can run them again. For a cancelled or lost job,
`wait` fails, and `logs` still prints the output. See [Durable jobs](sessions.md#durable-jobs).

If a tmux, screen, or dtach session has ended by itself, `status`, `jobs`, `logs`, `wait`, `cancel`,
and `remove-job` still work until you release the session with `terminate` or `reconcile`. Before
you do, see [Jobs of a session that ended](sessions.md#jobs-of-a-session-that-ended).

### File copies

`push` and `pull` take the source first:

```shell
diavlos-cli push "$handle" data/input.csv /tmp/input.csv
diavlos-cli pull "$handle" /tmp/report.txt report.txt
```

`push` fails if a symlink in the directory leads out of it. See [Symlinks in a copy to a
session](sessions.md#symlinks-in-a-copy-to-a-session).

**Caution:** `pull` from a tmux, screen, or dtach session follows symlinks. If the session runs
untrusted code, it can put a link where you expect a file, and give you any file of the session host
that you can read there. See [Symlinks in a copy from a
session](sessions.md#symlinks-in-a-copy-from-a-session).

Use an absolute path in the session. A copy has no time limit. See [Copying
files](sessions.md#copying-files) for the choice of the destination.

### Copies from a manifest

`push-manifest` copies every file that a JSON manifest lists:

```shell
diavlos-cli push-manifest "$handle" manifest.json
```

[Copy the files of a manifest](sessions.md#copy-the-files-of-a-manifest) describes the format, the
placeholders, and the environment variables. `--base-path` names the directory of each relative
`src`, instead of that of the manifest. The copies run concurrently. To run them in the order of the
manifest, set `--max-workers 1`.

If a copy fails, the others still run. The command then exits with 1, and prints a `not copied` line
for each failure.

### Port forwards

**Caution:** Diavlos adds no authentication to a forward. Every local user of this machine can
connect to a forward, and every local user of the session host to a reverse forward. For a Docker
session, every container on the Docker host can also connect to a reverse forward, and every local
user of the Docker host to a forward that you declare at creation. Read the [known
limits](../SECURITY.md#known-limits) first.

```shell
port=$(diavlos-cli forward "$handle" 8000)
curl "http://127.0.0.1:$port/"
diavlos-cli forwards "$handle"
diavlos-cli remove-forward "$handle" "$port"
```

A forward stays open after the command exits, until you remove it or end the session. It needs no
daemon, because each tunnel is an SSH process of its own. If a tunnel is gone, for example after a
restart of this machine, the next command that uses the session opens it again on the same port.

If the tunnel cannot open, for example because another program has taken that local port, the
session still works. Each command then prints the warning `Could not restore the forward of local
port ...`, and tries again. `forwards` shows `no` for it under `OPEN`. Stop the other program, or
remove the forward.

Not every session can take a forward:

- A tmux, screen, or dtach session on this machine already shares its ports. `forward` and
  `reverse-forward` then open nothing, and print the port or address itself.
- A Docker session on this machine cannot open or close a forward while it runs, and takes no
  reverse forwards. Declare its forwards at creation. See [Docker
  sessions](forwards.md#docker-sessions).

`create docker --forward` declares a forward. `create` still prints only the handle, so name the
local port yourself, or read it from `forwards`:

```shell
handle=$(diavlos-cli create docker nginx --forward 8080:80 --forward 443)
diavlos-cli forwards "$handle"
```

### Container options

These options of `create docker` configure the container. Without them, the image decides:

| Option | Effect |
|---|---|
| `--env NAME=VALUE` | Sets an environment variable. It can be repeated |
| `--workdir DIR` | Sets the directory that commands start in |
| `--user USER` | Sets the user, or `UID:GID`, that runs the commands |
| `--command LINE` | Replaces the main process of the image. The session needs a process that keeps running, such as `sleep infinity` |
| `--network NETWORK` | Joins an existing network, or `none` |
| `--memory SIZE`, `--cpus N` | Limits the memory, such as `2g`, and the CPUs, such as `1.5` |
| `--gpus N` | Attaches a number of GPUs, or `all` |
| `--device DEVICE` | Adds a device of the host. It can be repeated |
| `--mount-root DIR` | Lets [`mount`](#mounts) mount directories under `DIR` while the container runs. It needs `--source-host` |

For any other option of Docker, use the library. See [Container
options](sessions.md#container-options).

### Mounts

`mount` makes a directory of this machine available in a session, over reverse SSHFS:

```shell
diavlos-cli mount --source-host me@my-machine "$handle" ./project /tmp/project
diavlos-cli mounts "$handle"
diavlos-cli remove-mount "$handle" /tmp/project
```

**Caution:** The session host logs in to this machine over SSH. A mount is read-only by default, but
code in the session can use the key too, also to write. Restrict the key first. See [Restricting the
mount key](sshfs-mounts.md#restricting-the-mount-key).

These options tell the session host how to reach this machine. `mount` and `create docker` take
them:

| Option | Effect |
|---|---|
| `--source-host HOST` | Names this machine as the session host reaches it, such as `user@address` |
| `--source-port PORT` | Sets the SSH port, from 1 to 65535. The default is 22 |
| `--identity-file PATH`, `--known-hosts-file PATH` | Name files on the session host, not on this machine |
| `--sshfs-option NAME[=VALUE]` | Passes an option to SSHFS. It can be repeated |

The first mount of a session needs `--source-host`. All mounts of a session use the same options, so
you can leave them out later. A container takes mounts only if you created it with `--mount-root`,
and each target must be directly under that directory. See [Docker
sessions](sshfs-mounts.md#docker-sessions) for what the Docker host needs.

### Options of reconcile

- `--dry-run` only prints the sessions that `reconcile` would release.
- `--incomplete` also releases the sessions whose creation or release was interrupted.

[Reconciliation](registry.md#reconciliation) describes `reconcile()` in the library. That method
also releases a session whose data cannot be used, but `diavlos-cli reconcile` keeps it.

### Sessions without a record

If the registry file is lost, its sessions go on, but no command finds them by their handle. To find
them on their host and end them, use `--unrecorded`:

```shell
diavlos-cli list --unrecorded --host user@host
diavlos-cli terminate --unrecorded --host user@host HANDLE
```

**Caution:** The list shows every session of your user on the host that the registry file does not
name. Another registry file can name it, for example that of another agent. End only a session that
you know is yours.

- `--host HOST` names the host. Without it, the commands look on this machine.
- `--session-root-parent DIR` also searches `DIR` for the files of the sessions. Give it if you
  [created them with it](#directory-of-the-session-files).
- `terminate --unrecorded` takes only the whole handle, not a name or a short handle.
- The status `unknown` means that only a directory is left, which does not tell what ran there.
- With `--json`, `list --unrecorded` prints objects with the keys `handle_id`, `name`, `type`, `host`,
  `status`, `error`, and `session_root`.
- If a type could not be searched, `list` says so on stderr, and still exits with 0.

Mounts and forwards of the session are not released. If anything is mounted in the directory of the
session, `terminate` ends the session, keeps the directory, prints its path, and exits with 1. See
[Lost registry](registry.md#lost-registry).

### What the command line does not do

`diavlos-cli` does not declare mounts at creation, set every option of Docker, or use a custom
backend. Use the library for these tasks. See [SSHFS mounts](sshfs-mounts.md), [Container
options](sessions.md#container-options), and [Custom backends](custom-backends.md).

## Registry file

**Caution:** Use a registry file from one machine only, and always with the same `DOCKER_HOST` and
`TMUX_TMPDIR`. A session without `--host` is recorded as local, and its record does not name the
machine. From another machine, the session looks vanished, and `reconcile` deletes its record while
the session still runs. If machines share your home directory, give each
machine its own `DIAVLOS_REGISTRY`.

`diavlos-cli` uses the first of these files that is set:

1. The file that `--registry FILE` names.
2. The file that `$DIAVLOS_REGISTRY` names.
3. `diavlos/sessions.json` in `$XDG_STATE_HOME`, or in `~/.local/state` if that variable is not set.

### Records that cannot be read

The file can hold a record that this version of Diavlos cannot read, for example from another version.
[Save to a file](registry.md#save-to-a-file) describes what happens to it. In `diavlos-cli`:

- `list` and `status` show the session as `unusable`, with the reason. With `--json`, its `name`, `type`,
  and `host` are `null`.
- Commands that name the session fail, and `reconcile` keeps it.
- If you give a name that the record holds, the command does nothing, because the name can belong to
  that session. Use a handle instead.

Before you upgrade to a version whose [changelog](../CHANGELOG.md) says that the records changed, end
all sessions, because Diavlos does not convert records.

### Commands at the same time

Commands on different sessions do not wait for each other. A host that does not answer, or a slow
image pull, delays only the commands on its own session.

If a command needs a session that another command uses, it fails at once with `Session ... is in use
by another process or task`, and changes nothing. Try it again. A command uses its session for this long:

- `create`, `terminate`, and the commands that add or remove a mount or forward: until they end.
- `reconcile`: while it releases that session. It keeps a session that another command uses.
- The other commands that name a session, except `inspect`: only while they connect to it. `exec` or
  `attach` can then run for hours without keeping other commands out.

If a session has no mounts and no forwards, there is nothing to restore, and several commands can
connect to it at the same time. If it has some, only one command can connect at a time.

### Applications that use the same file

`diavlos-cli` locks its session in `FILE.sessions.lock`, and shares a lock on `FILE.lock` with its other
commands. An application that uses the same file must do one of these:

- [Hold](registry.md#hold-a-session) each session that it creates or changes. The application and a
  command on the same session then keep each other out.
- Open it with [`FileSessionRegistry`](registry.md#save-to-a-file). The application and a command do
  not wait for each other, but neither overwrites the changes of the other: a change to a session that
  the other one changed fails. Do not use this together with `diavlos-cli` 0.1.0, which writes the
  whole file.
- Hold an exclusive lock on `FILE.lock` with `flock` from the load to its last save, as `diavlos-cli`
  0.1.0 does. Commands then wait for the application, and the application waits for them.

## Example application

[`src/diavlos/cli.py`](../src/diavlos/cli.py) is also an example of an application that is built on
Diavlos. It imports only the public package. It shows how to persist the registry, use several
hosts, and configure logging.

## Related pages

- [Registry](registry.md): persistence, session status, and reconciliation in the library.
- [Sessions](sessions.md): session types and their options.
- [Forwards](forwards.md): how forwards work, and who can connect to them.
- [Transports](transports.md): SSH authentication and connections.
- [Configuration](configuration.md): executables and logging.
