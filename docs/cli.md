<!-- SPDX-License-Identifier: Apache-2.0 -->

# Command line

`diavlos-cli` manages sessions from a shell. It records them in a JSON file, so that a later command
can find them again.

```shell
handle=$(diavlos-cli create tmux build /srv/project --host user@host)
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
| `create tmux` | `NAME WORKSPACE` | `--host HOST` | Creates a tmux session that starts in `WORKSPACE`, and prints its handle |
| `create dtach` | `WORKSPACE` | `--host HOST`, `--keep-log` | Creates a dtach session and prints its handle. The session records `WORKSPACE` but does not enter it. `--keep-log` keeps a log of the output |
| `create docker` | `IMAGE` | `--host HOST`, `--name NAME`, `--forward [LOCAL_PORT:]PORT` | Creates a container from `IMAGE` and prints the handle of its session. `--name` names the container. `--forward` declares a [port forward](#port-forwards), and can be repeated |
| `list` | | `--json` | Lists the sessions with their status. `--json` prints JSON |
| `inspect` | `HANDLE` | | Prints the status and the record of a session as JSON |
| `attach` | `HANDLE` | | Attaches the terminal to a session |
| `exec` | `HANDLE COMMAND...` | `--timeout SECONDS` | Runs a command, prints its output when it ends, and exits with its status. `--timeout` is the longest time to wait |
| `start` | `HANDLE COMMAND...` | | Starts a command in the background, and prints the ID of its [job](#jobs) |
| `jobs` | `HANDLE` | `--json` | Lists the jobs of a session with their status, and escapes control characters in their commands. `--json` prints JSON |
| `logs` | `HANDLE JOB` | `-f`, `--follow` | Prints what a job wrote. `--follow` goes on until the job ends |
| `wait` | `HANDLE JOB` | `--timeout SECONDS` | Waits for a job, prints its output, and exits with its status. `--timeout` is the longest time to wait |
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
| `terminate` | `HANDLE` | `--keep-children` | Ends a session in any state and releases everything that it owns. `--keep-children` leaves the processes that outlive the terminal running, also if Diavlos cannot kill them |
| `reconcile` | | `--dry-run`, `--incomplete` | Releases what is left of the sessions that no longer run |

### Hosts

`--host` names an SSH host, such as `user@address`. Without this option, the session host is the
local machine. On a remote host, `WORKSPACE` must be an absolute path.

To use only IPv4 or IPv6, see [Address family](transports.md#address-family).

SSH must authenticate without a prompt. `diavlos-cli` reaches each session through its own host. If
a host does not answer, `diavlos-cli` reports its sessions and keeps their records.

### The command of exec and start

The command is one line of shell, or a program with its arguments:

```shell
diavlos-cli exec "$handle" 'make -j8 2>&1 | tail'
diavlos-cli exec --timeout 60 "$handle" ls -l
```

Put `--timeout` before the handle. Everything after the handle belongs to the command.

The input of the command is empty. See [Commands that read
input](sessions.md#commands-that-read-input).

### Jobs

A job outlives the call that starts it:

```shell
job=$(diavlos-cli start "$handle" 'make -j8')
diavlos-cli logs --follow "$handle" "$job"
diavlos-cli wait "$handle" "$job"
diavlos-cli remove-job "$handle" "$job"
```

`wait` and `logs` do not change the job, so you can run them again. For a cancelled or lost job,
`wait` fails, and `logs` still prints the output. See [Durable jobs](sessions.md#durable-jobs).

### File copies

`push` and `pull` take the source first:

```shell
diavlos-cli push "$handle" data/input.csv /tmp/input.csv
diavlos-cli pull "$handle" /tmp/report.txt report.txt
```

**Caution:** `pull` follows symlinks. If a session runs untrusted code, it can put a link where you
expect a file, and give you any file of the session host that you can read there. See [Symlinks in a
copy from a session](sessions.md#symlinks-in-a-copy-from-a-session).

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

If another program has taken that local port, the tunnel cannot open. Every command that uses the
session then fails with `Could not restore the forward of local port ...`, and `remove-forward`
fails too. Stop the other program, or end the session.

Not every session can take a forward:

- A tmux or dtach session on this machine already shares its ports. `forward` and `reverse-forward`
  then open nothing, and print the port or address itself.
- A Docker session on this machine cannot open or close a forward while it runs, and takes no
  reverse forwards. Declare its forwards at creation. See [Docker
  sessions](forwards.md#docker-sessions).

`create docker --forward` declares a forward. `create` still prints only the handle, so name the
local port yourself, or read it from `forwards`:

```shell
handle=$(diavlos-cli create docker nginx --forward 8080:80 --forward 443)
diavlos-cli forwards "$handle"
```

### Options of reconcile

- `--dry-run` only prints the sessions that `reconcile` would release.
- `--incomplete` also releases the sessions whose creation or release was interrupted.

[Reconciliation](registry.md#reconciliation) describes `reconcile()` in the library. That method
also releases a session whose record cannot be read, but `diavlos-cli reconcile` keeps it.

### What the command line does not do

`diavlos-cli` does not mount directories or set container options. Use the library for these tasks.
See [SSHFS mounts](sshfs-mounts.md) and [Container options](sessions.md#container-options).

## Registry file

**Caution:** Use a registry file from one machine only, and always with the same `DOCKER_HOST` and
`TMUX_TMPDIR`. A session without `--host` is recorded as local, and its record does not name the
machine. From another machine, the session looks vanished, and `reconcile`, `exec`, or `attach`
deletes its record while the session still runs. If machines share your home directory, give each
machine its own `DIAVLOS_REGISTRY`.

`diavlos-cli` uses the first of these files that is set:

1. The file that `--registry FILE` names.
2. The file that `$DIAVLOS_REGISTRY` names.
3. `diavlos/sessions.json` in `$XDG_STATE_HOME`, or in `~/.local/state` if that variable is not set.

A command that changes the file takes a lock, so several commands can run at once. If an application
uses the same file, it must take the same lock with `flock`, on `FILE.lock`.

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
