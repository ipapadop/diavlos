<!-- SPDX-License-Identifier: Apache-2.0 -->

# Sessions

A session is a runtime on the session host, such as a container or a tmux session, together with the
resources that it owns. This page covers the session types, how to run commands and read their
output, how to copy files, and how to end a session.

The snippets on this page run in a coroutine, and use these objects:

```python
from diavlos import Diavlos, LocalTransport, SessionFactory, SessionType

diavlos = Diavlos(LocalTransport(), SessionFactory())
session = await diavlos.create_session(SessionType.TMUX, session_name="work", workspace="/tmp")
```

To reach another host, see [Transports](transports.md#ssh-usage). The programs that each session
type needs are in [Requirements](requirements.md#required-programs).

## Session types

Every session supports command execution, interactive attachment, file synchronization, rebuild from
the registry, and termination. The [arguments of `create_session()`](#arguments-of-create_session)
depend on the type.

| Type | Runtime | Reached through |
|---|---|---|
| `SessionType.DOCKER` | A container | The Docker SDK and a reachable Docker daemon |
| `SessionType.TMUX` | A tmux session | The selected transport |
| `SessionType.SCREEN` | A GNU Screen session | The selected transport |
| `SessionType.DTACH` | A dtach process and a FIFO | The selected transport |

Every session keeps its working files on the session host in one private directory, the session
root: `/tmp/diavlos-session-<handle>`. Only the session user can access it. Termination removes it.
See [Session root](architecture.md#session-root). To keep it outside `/tmp`, see [Directory of the
session root](#directory-of-the-session-root).

A session can also own [forwards](forwards.md) and SSHFS mounts of caller directories. See
[SSHFS mounts](sshfs-mounts.md).

### Arguments of create_session()

The first argument is the session type. All other arguments are keyword-only. Every built-in type takes
these:

| Argument | Default | Meaning |
|---|---|---|
| `host` | The host of the `Diavlos` object | The session host. Another host raises `SessionHostError` |
| `user_data` | `None` | A value to store in the record. See [User data](registry.md#user-data) |
| `mounts`, `mount_config` | None | The [SSHFS mounts](sshfs-mounts.md) and their configuration |
| `forwards`, `reverse_forwards` | None | The [forwards](forwards.md) of the session |

Each type also takes arguments of its own. An argument without a default is required:

| Type | Argument | Default | Meaning |
|---|---|---|---|
| tmux, screen | `session_name` | | The name of the tmux or screen session |
| tmux, screen, dtach | `workspace` | | The directory of the session. A dtach session [only records it](#dtach) by default |
| tmux, dtach, Docker | `session_root_parent` | `/tmp` | The [directory of the session root](#directory-of-the-session-root) |
| dtach | `shell` | `/bin/bash` | The shell that the session runs |
| dtach | `enter_workspace` | `False` | If `True`, the shell starts in `workspace` |
| dtach | `keep_log` | `False` | If `True`, the session [keeps a log](#keep-a-log-of-a-dtach-session) of its output |
| dtach, Docker | `stop_timeout` | 2 for dtach, 1 for Docker | The [stop timeout](#stop-timeout) in seconds |
| Docker | `image` | | The image of the container |
| Docker | `name` | A name with the handle | The name of the container |
| Docker | `options` | `None` | The [container options](#container-options) |
| Docker | `late_mount_root` | `None` | The directory for [mounts that are added later](sshfs-mounts.md#mounting-into-a-running-container) |

### Docker

A Docker session runs a container from the `image` that you give. To configure the container, use
[container options](#container-options).

### tmux

A tmux session needs tmux 2.1 or later on the session host. On an older version, creation raises
`SessionSetupError`.

The session starts in the `workspace`. It must be a directory that the shell can enter, or creation
fails.

The session name must not be taken. It must also meet these rules, or creation raises
`SessionNameError`:

- It is not empty.
- It contains no whitespace, control character, `:`, `.`, `/`, `#`, or backslash.
- It is valid UTF-8.
- It does not start with `$`, `@`, `%`, `=`, or `-`.
- It does not end with `;`.

The command that creates the tmux session also tags it: it sets the tmux user option
`@diavlos-handle` to the session handle. Every later tmux command acts only on the tmux session that
has that tag. You can therefore rename the tmux session, and Diavlos still reaches it. Diavlos keeps
the name from the creation in the registry, and `diavlos-cli` still uses that name.

If several tmux sessions have the same tag, for example because someone copied it, every command
fails and nothing is ended. Remove the tag from the other sessions with
`tmux set-option -u -t NAME @diavlos-handle`.

A tmux session with the recorded name but without that tag counts as absent. An example is one that the
user started after the Diavlos session ended. Diavlos never types into it, captures it, or kills it.

### screen

A screen session needs GNU Screen 4.0 or later on the session host. On an older version, creation
raises `SessionSetupError`. Screen 5.x uses the same commands. screen sessions are [not supported on a
macOS session host](requirements.md#supported-platforms).

The `workspace` must be a directory that the shell can enter, or creation fails.

`screen` reports success before the session runs. Creation therefore waits until the session answers,
and raises `SessionSetupError` if it does not within about 5 seconds.

The session name must meet these rules, or creation raises `SessionNameError`:

- It is not empty.
- It contains no whitespace, control character, `/`, or backslash.
- It is at most 34 bytes long, so that the path of the screen socket fits in a socket address.

Screen matches `-S` names by prefix. To ensure commands act only on the session that the record
owns, Diavlos runs each screen session in its own private `SCREENDIR` under
`<session root>/screen`. The directory is created with mode 0700 and removed on termination.

You can rename the screen session, for example with `screen -X sessionname NAME`, and Diavlos still
reaches it. Diavlos keeps the name from the creation in the registry, and `diavlos-cli` still uses that
name. Keep the new name at 34 bytes or fewer. With a longer one, screen can no longer find the
session. It stays active and you can terminate it, but commands fail until you give it a short name
from a terminal that is attached to it.

The session does not inherit `COLORTERM`. GNU Screen 4 does not support 24-bit colors and shows them as
other attributes, such as bold or a gray background, and programs send them if `COLORTERM` tells them
to. If your version of screen supports them, set the variable with `setenv` in your `.screenrc`.

Your `.screenrc` can open more windows. Diavlos uses only the window that it opened itself, and the
session has ended when the shell in that window has. `terminate()` and `reconcile()` then also end
your other windows.

`stuff` expands `$`, `^`, and `\`, so Diavlos escapes those characters before sending text. Long
lines are split into chunks because screen drops oversized `stuff` payloads silently. A line of up
to about 700 bytes needs one chunk, and so does every `exec_cmd()` command and job. Text that
`run_cmd()` sends can need more. If another process or another `Session` object sends a line at that
same moment, the two lines can mix.

### dtach

Diavlos derives every path of a dtach session from its session root. The socket, the FIFO, and any log are
in `<session root>/dtach`.

The session runs `/bin/bash`. If the session host does not have it, pass another shell to
`create_session()`, such as `shell="/bin/sh"`.

The record holds the `workspace`, but the shell does not start there. To start it in the
`workspace`, pass `enter_workspace=True`. Creation then fails if the shell cannot enter the
directory.

dtach keeps no screen. `interactive_shell()` therefore changes the height of the session's terminal by
one row before it attaches, so that the program in the session draws its screen again. A program that
does not react to a new size, such as a command that only prints lines, shows nothing until its next
output. If another terminal is attached at that time, the size changes there for a moment too.

To attach without Diavlos, run `dtach -a <session.socket_path>` on the session host. The screen can
then stay empty until the program writes something. To detach, press `Ctrl-\`.

### Stop timeout

Docker and dtach sessions take `stop_timeout`. This value is the number of whole seconds, zero or
more, that the runtime has to exit on `SIGTERM` when the session is released. After that time, the
runtime is killed.

| Type | Default | How it is applied |
|---|---|---|
| Docker | 1 | Diavlos passes it to the Docker daemon, which kills the container when the time has passed. |
| dtach | 2 | Diavlos sends `SIGKILL` when the time has passed. |

The record stores the value, so `cleanup_session()` and `reconcile()` in a later process use the
same one. The registry rejects negative and boolean values when it loads or stores a record.

The shell of a Docker container ignores `SIGTERM`, so the release of such a container always waits
for the full timeout. To avoid the wait, set the timeout to zero:

```python
session = await diavlos.create_session(SessionType.DOCKER, image="alpine:3.20", stop_timeout=0)
```

### Directory of the session root

By default, the session root is in `/tmp`. To put it in another directory of the session host, pass
`session_root_parent`:

```python
session = await diavlos.create_session(
    SessionType.TMUX,
    session_name="build",
    workspace="/srv/project",
    session_root_parent="/home/me/.diavlos",
)
```

Use it in these cases:

- **The session runs long jobs.** The host can delete old files from `/tmp`. See the [limits of
  jobs](#limits-of-jobs).
- **The host has no `/tmp` that you can write to.**

The directory must meet these rules, or creation raises `ValueError` or `SessionSetupError`:

- The path is absolute, and has no `..`, `:`, or control character. Diavlos does not expand `~`.
- The directory exists, and belongs to you or root. Diavlos does not create it.
- Other users and its group cannot write to it, unless it has the sticky bit, as `/tmp` has. To make
  such a directory, run `mkdir -m 700 ~/.diavlos` on the session host.
- For a dtach session, the path has at most 37 bytes, because the path of a Unix socket is limited.
- For a tmux session, the path has at most 64 bytes, because the terminal limits the length of a line.
  If the path has a character that a shell must quote, such as a space, the quotes count too.
- A screen session does not take the option.

The record stores the path, so later processes find the session without the option. Nothing removes
the session root after a restart of the host, as many hosts do in `/tmp`. To remove it, call
`reconcile()` or `cleanup_session()`.

If the directory does not exist at that time, for example because its file system is not mounted yet,
the cleanup fails and keeps the record. Try again when the directory is back. If it is gone for good,
make an empty one in its place first. Do not use a mount point itself as the directory, but a
directory below it. Diavlos cannot tell an unmounted mount point from an empty directory, and would
delete the record.

### Lost connection to Docker

If the connection to the Docker daemon is lost, or the daemon takes too long, while Diavlos creates a
container, the daemon can still finish that container. `create_session()` then raises
`SessionSetupError` with a `cleanup_error`, releases nothing, and keeps the record. When the daemon
answers again, pass the `handle_id` of the error to `cleanup_session()`. It removes the container and
deletes the record. `reconcile(cleanup_incomplete=True)` does the same for all such records.

### Custom types

To add a session type of your own, call `register_session("name")`. `create_session()` then takes
that name, and the registry stores the records of that type. See [Custom
backends](custom-backends.md) and
[examples/custom_backend.py](../examples/custom_backend.py).

## Automatic sessions

`create_auto_session()` creates a session without the name of a type. Diavlos picks the first type
that works on the session host:

```python
from diavlos import Feature

session = await diavlos.create_auto_session(workspace="/tmp", needs={Feature.INTERRUPT})
print(session.session_type)  # Such as tmux.
```

The order is tmux, screen, dtach, the [custom types that take
part](custom-backends.md#5-take-part-in-automatic-creation) in the order of their registration, and
then Docker. Diavlos checks the host again in each call and remembers no earlier result. The record
holds the picked type, so a later process uses the session like any other.

The session starts in `workspace`, which must be a directory that the shell can enter. `needs` names
the [features](cli.md#automatic-sessions) that the session must have, as `Feature` values or as
strings. Diavlos passes over a type that lacks one of them.

The mounts, the forwards, `session_root_parent`, `host`, and `user_data` mean the same as for
`create_session()`. Diavlos also passes over a type that cannot take one of these arguments. For
example, screen does not take a `session_root_parent`.

### Choose the name and the types

By default, a tmux or screen session gets the name `diavlos-` with random characters. `session_name`
sets a name that your users recognize, and `types` limits the types that Diavlos can pick:

```python
session = await diavlos.create_auto_session(
    workspace="/tmp", session_name="review-1a2b", types=("tmux", "screen")
)
```

- `session_name` names the tmux or screen session, or the container. A dtach session has no name, so
  dtach ignores it. The name must be valid for each type that Diavlos could pick, whichever tools the
  host has. If one of the types does not allow the name, the call raises `SessionNameError` before
  it reaches the host. See the rules for [tmux](#tmux) and [screen](#screen). A container name has at
  least two characters: letters, digits, `_`, `.`, and `-`, with a letter or digit first.
- `types` takes `SessionType` values or strings, also those of custom types that take part. It does
  not change the order, so `("screen", "tmux")` still prefers tmux. Docker also needs
  `Feature.ISOLATION`. An empty collection, or a type that takes no part, raises `ValueError`.

### Isolation

Docker takes part only if `needs` has `Feature.ISOLATION`, because the files of the host are not in
the container. Docker is then the only built-in type that fits, and it needs an `image`:

```python
session = await diavlos.create_auto_session(
    workspace="/work", needs={Feature.ISOLATION}, image="alpine:3.20"
)
```

`workspace` is then an absolute path in the container. Docker creates the directory if the image
does not have it. An `image` without `Feature.ISOLATION` raises `ValueError`.

The container runs the main process of the image, in a terminal. An interactive shell, as in
`alpine`, therefore keeps running. If the main process of an image ends, the session can run no
commands. For such an image, use `create_session()` with a `command` in the [container
options](#container-options).

### When the next type is tried

Diavlos tries the next type only if the tool is the problem and nothing is left of the attempt:

| Case | Result |
|---|---|
| The tool is not usable, or fails to start the session | The next type is tried |
| No type is left | `NoUsableToolError`. Its `tools` attribute holds the reason for each type |
| The `session_name` is taken | `SessionNameError`, because another type would hide the conflict. A screen session has a directory of its own, so its name is never taken |
| The `workspace` cannot be entered | `SessionSetupError`, before any type is tried |
| A forward finds no free local port, or no private directory for its control socket | `ForwardSetupError`, before the session is recorded |
| The session root, a mount, or the start of a forward fails | `SessionSetupError`, because another tool would fail too. Its `failed_step` names the step |
| Something is left of the attempt | `SessionSetupError` with a `cleanup_error`. Pass its `handle_id` to `cleanup_session()` |
| The host does not answer | `TransportError`, or `SessionSetupError` if the creation had begun |
| The connection to the Docker daemon is lost during the creation | `SessionSetupError` with a `cleanup_error`. See [Lost connection to Docker](#lost-connection-to-docker) |
| The tmux server does not answer the check of the session name within 5 seconds, or within about half of the `timeout` of the transport if that is less | The next type is tried |
| tmux hangs for 30 seconds while it starts the session, or until 2 seconds before the `timeout` of the transport if that is less | The next type is tried if nothing is left of the attempt |
| With isolation, the Docker daemon does not answer its check | Docker is not usable, so `NoUsableToolError` if no other type is left |

If `workspace` is in one of the `mounts`, it can be absent until the mount is made. Diavlos then
does not check it first. If the tool cannot start the session, the call stops, because the
`workspace` can be the cause.

### Check the tools of a host

`check_tools()` reports which types work on the host of the `Diavlos` object. It creates and records
nothing:

```python
for status in await diavlos.check_tools():
    print(status.session_type, status.usable, status.version, status.reason)
```

It returns a `ToolStatus` for each type, in the order above. `features` holds what the type can do,
and `reason` says why a type is not usable. One command on the host checks tmux, screen, and dtach,
with a limit of 5 seconds for each, so a tool that hangs does not hide the others. The Docker daemon
gets 10 seconds. If the command on the host fails, for example because the host does not answer,
`check_tools()` raises `TransportError`.

## Container options

`ContainerOptions` configures the container of a Docker session:

```python
from diavlos import ContainerOptions

session = await diavlos.create_session(
    SessionType.DOCKER,
    image="python:3.13",
    options=ContainerOptions(
        environment={"PYTHONUNBUFFERED": "1"},
        working_dir="/work",
        user="1000:1000",
        mem_limit="8g",
        cpus=2,
        gpus="all",
        extra={"shm_size": "1g"},
    ),
)
```

If you do not give a field, the image or the Docker daemon decides its value. `exec_cmd()`,
`run_cmd()`, and `interactive_shell()` use the environment, directory, and user of the container.

| Field | Meaning |
|---|---|
| `environment` | The environment variables of the container. |
| `working_dir` | The directory in the container that commands start in. |
| `user` | The user that commands run as: a name or UID, optionally followed by `:` and a group. |
| `command` | The command of the main process. |
| `entrypoint` | The program of the main process. It receives `command` as arguments. |
| `mem_limit` | The memory limit in bytes, or with a unit, such as `8g`. |
| `cpus` | The number of CPUs that the container can use, such as `1.5`. |
| `gpus` | The number of GPUs to attach, or `all`. |
| `devices` | The host devices to add, each as `host path:container path:permissions`. |
| `network` | The name of an existing network to join. |
| `extra` | Other arguments of the Docker SDK. |

**Main process.** The session runs commands only while the main process of the container runs. If
you give a `command` that ends, the session can run no commands after it ends.

**Network.** Diavlos neither creates nor removes the network. A container on `host`, on `none`, or
on the network of another container has no address of its own. Creation therefore refuses
[forwards](forwards.md) with such a network.

**Visibility.** Diavlos does not record or log the options. But `docker inspect` shows them,
including the values of `environment`, to anyone who can reach the Docker daemon.

### Extra Docker SDK arguments

`extra` takes any other argument of the
[`containers.run()`](https://docker-py.readthedocs.io/en/stable/containers.html) function of the
Docker SDK. Diavlos does not check the values of these arguments.

An argument in `extra` overrides the field that sets the same argument. It replaces the whole value:
`environment` in `extra` is not merged with the `environment` field. The fields have the names of
the SDK arguments, with two exceptions:

| Field | Name in `extra` |
|---|---|
| `cpus` | `nano_cpus` |
| `gpus` | `device_requests` |

Diavlos sets some arguments itself, to own and release the container. It refuses these arguments in
`extra`: `auto_remove`, `detach`, `image`, `labels`, `name`, `ports`, `remove`, and `volumes`.

An argument that Diavlos refuses, or a field with an invalid value, raises
`ContainerConfigurationError` when you build the `ContainerOptions`.

## Running commands

A session has two methods that run a command. To get the exit code and output of a command, use
`exec_cmd()`. To give a command to the session without waiting for a tmux, screen, or dtach shell to
finish it, use `run_cmd()`.

| Behavior | `exec_cmd()` | `run_cmd()` on Docker | `run_cmd()` on tmux, screen, and dtach |
|---|---|---|---|
| Returns when | The command ends | The command ends | The detached shell has been sent the command |
| Returns | A `CommandResult` | The output of the command | A confirmation |
| Non-zero exit code | In the result | Raises `SessionExecutionError` | Not reported |

### Run a command to completion

`exec_cmd()` reports how the command ended in the same way on every backend:

```python
result = await session.exec_cmd("pytest -q", timeout=600)
if not result.ok:
    print(result.exit_code, result.stderr)

# Or let a failure raise:
(await session.exec_cmd("make build")).check()

# In a directory and with variables of its own:
await session.exec_cmd("pytest -q", cwd="/work/app", env={"CI": "1"})
```

A non-zero exit code is a result, not an error. To raise `SessionExecutionError` for it, call
`CommandResult.check()`. The `exit_code` of the exception then holds the code.

| Argument | Effect |
|---|---|
| `cwd` | Runs this command in the given directory, which must be an absolute path. If the session cannot enter it, the command does not run and the exit code is not zero. |
| `env` | Adds variables to the environment of the session for this command. They override variables of the same name. |
| `timeout` | Limits the wait, in seconds. If the command has not finished in that time, `exec_cmd()` raises `SessionTimeoutError`. |
| `max_output_bytes` | Returns only the end of a longer output. See [Limit the output](#limit-the-output). |

A timeout leaves the command running, because sessions outlive the caller by design. Its result is
then lost to the caller. The `stdout` and `stderr` of the exception hold the end of what the command
had written, up to 64 KiB of each. They are empty if the output cannot be read. If you need the
result later, start a [durable job](#durable-jobs).

In a tmux session, Diavlos types its line into the first pane of the session:

- **Another pane or window does not matter.** Diavlos keeps to the first pane, also if another one is
  active. When the shell in the first pane has ended, the session has ended, and commands fail.
  `terminate()` and `reconcile()` then also end the other panes and windows.
- **Text that a user typed without Enter is deleted**, so that it does not run. This also applies to
  `run_cmd()` and `start_job()`.
- **A command ends the copy mode**, in which an attached user scrolls back, because tmux would take
  the line as keys of that mode. The view of the user then jumps to the end.
- **A result always belongs to your command.** If the shell ran something else in its place,
  `exec_cmd()` raises `SessionExecutionError`.

If the session did not take the command in that time, the message of the exception says so. The
command may then never run. If the session has ended, `exec_cmd()`, `run_cmd()`, `start_job()`,
and `interrupt()` raise `SessionExecutionError`. If a command of `exec_cmd()` ended it, `stdout` and
`stderr` of the exception hold the end of what that command had written.

The timeout also covers a host that stops answering. Diavlos gives each call to the host at least
five seconds, so that a slow connection is not mistaken for a silent one. On a silent host, the
exception can therefore come up to five seconds after the timeout.

### Limit the output

By default, a result holds all of the output in memory. To get only the end of a long one, where most
programs report their errors, set `max_output_bytes`. It applies to stdout and to stderr each:

```python
result = await session.exec_cmd("make -j8", timeout=600, max_output_bytes=4000)
if result.truncated:
    print(f"The last part of {result.stdout_size} bytes:")
print(result.stdout)
```

- `stdout_size` and `stderr_size` are the numbers of bytes that the command wrote. Without a limit, they
  are `None`.
- `truncated` tells whether a stream was cut. The exit code is that of the command in any case.
- A cut never splits a UTF-8 character, so the text can be up to three bytes shorter than the limit.
- After a timeout, the exception holds at most this much of each stream, and never more than 64 KiB.
- `exec_cmd()` does not keep the rest. If you could need it, start a [durable job](#durable-jobs), which
  keeps all of its output, and pass `max_output_bytes` to `wait()`.
- In tmux, screen, and dtach sessions, and for jobs of every type, only the end is sent to your
  program. For `exec_cmd()` in Docker, the daemon sends all of the output, but your program keeps only
  the end.

### Backend differences

| Aspect | tmux, screen, and dtach | Docker |
|---|---|---|
| Where `exec_cmd()` runs the command | In the shell of the session, or in a subshell of it if you give `cwd` or `env` | In an independent `/bin/sh -c` in the container |
| A `cd` or an export in the command | Stays in effect for the next command, unless the command ran in a subshell | Does not carry over |
| A command that runs `exit`, or fails after `set -e` | Ends the session, as if you typed it, unless the command ran in a subshell | Does not end the session |
| A command that starts while another one runs | Waits until the current foreground command of the shell ends | Does not wait |

tmux, screen, and dtach have no channel that returns the result of a command. `exec_cmd()` therefore
writes the output and exit code to files, the spool, in the session root, and waits for the result.
This method has these effects:

- The host does most of the waiting, for up to 5 seconds in each call, so a long command costs few
  round trips of the transport. If more than four commands wait through one transport, the others
  poll up to once a second, because sshd limits the sessions of a shared connection.
- Over SSH without `batch_mode=True`, `ssh` reads the standard input of your program during the wait.
  If your program reads input of its own, use `batch_mode=True`.
- A command can wait for an earlier one, because the session has one shell. To limit the wait, pass
  a `timeout`.
- The output stays on the host for at least 10 minutes after `exec_cmd()` has returned it, unless it
  is larger than 64 KiB. A later `exec_cmd()` in the session removes it after that time, and
  `terminate()` removes the whole spool.

### Lost connection during a command

If the connection to the session host fails while `exec_cmd()` waits, it tries again. The command goes
on in the meantime, and `exec_cmd()` returns its result once the host is back. It gives up when the
host has been unreachable for a minute, when `timeout` elapses, or when `ssh` reports that the login
or the host key was rejected.

If `exec_cmd()` gives up, or loses the connection while it starts the command, it raises a
`TransportError` which says that the command may still run. **Do not run the command again before you
know what it did.** The error names a directory on the session host with these files:

| File | Content |
|---|---|
| `started` | Is empty until the command starts, and then holds `1` |
| `out`, `err` | The output so far |
| `rc` | The exit code. It is absent until the command ends. `interrupted` means that `interrupt()` dropped the command, which may have run in part |

To read them, run a command in the same session. The shell runs one command at a time, so the first
one has then ended:

```python
await session.exec_cmd(f"cat {directory}/rc; echo; cat {directory}/out")
```

The files stay for at least 10 minutes after the command has ended. Within that time:

- If the directory is absent, or `started` is empty, the command did not run.
- If `started` holds `1` and `rc` is absent, the command started and did not finish, for example because
  someone pressed Ctrl+C in the terminal. It may have done a part of its work.

Later, an absent directory proves nothing. This section does not apply to Docker sessions.

### Interrupting a command

In a tmux or dtach session, a command that does not end keeps the shell busy, and every later
command waits. `interrupt()` stops it, as Ctrl+C does:

```python
try:
    await session.exec_cmd("make", timeout=60)
except SessionTimeoutError as error:
    print(error.stdout)
    await session.interrupt()
```

It returns when the shell is free. The shell keeps its directory and variables, and running jobs go
on. The rest of an interrupted `exec_cmd()` command does not run. If the shell is still busy after
`timeout` seconds, 10 by default, `interrupt()` raises `SessionTimeoutError`. This happens if the
command ignores `SIGINT`. If it raises `TransportError`, the connection failed, so call it again. A
command that it dropped can otherwise wait without end.

What happens to the commands depends on the session:

| Command | tmux | dtach |
|---|---|---|
| The running `exec_cmd()` | Raises `SessionExecutionError` | Returns a non-zero exit code |
| A later `exec_cmd()` that waits for the shell | Is dropped, and raises `SessionExecutionError` | Runs |
| A job that has not started | Is cancelled | Starts |
| The rest of a `run_cmd()` line | Is dropped | Can run |

In tmux, the terminal drops everything that waits for the shell. If another task or process sends a
command at that same moment, the terminal can drop it too. Give such a command a `timeout`.

If the shell of a tmux session is a bash older than 4.0, such as `/bin/bash` on macOS, an interrupt
stops only the program that is running. The shell then goes on with the rest of the command, unless
the program ran in a loop. To avoid this, give the command a `cwd` or `env`, so that it runs in a
subshell, which ends as a whole.

If you create a dtach session with a `shell` other than bash, an interrupt leaves only the function
or sourced script that is running. The caller of that function in your command then goes on. To
avoid this, give the command a `cwd` or `env`, so that it runs in a subshell, which ends as a whole.

A local dtach session cannot be interrupted if the program that created it ignored `SIGINT`, as a
program that a script starts with `&` does. The shell inherits that, and cannot change it.

A dtach session that an earlier version of Diavlos created cannot be interrupted.

A screen session has no way to interrupt its shell, so `interrupt()` raises `SessionExecutionError`.
If a command hangs there, end the session. In a Docker session, commands do not wait for each other,
so `interrupt()` raises the same error. A [custom backend](custom-backends.md) can override it.

### Commands that read input

The standard input of an `exec_cmd()` command is empty on every backend. A program that asks for
input fails, or continues with an empty answer. To answer it, pipe the answers into it, for example
`echo yes | ./configure`. To answer it from an attached terminal, use `run_cmd()` instead.

**Caution:** In a tmux, screen, or dtach session, do not run a program that opens the terminal
itself, as `sudo` and `ssh` do for a password. It takes the next line that Diavlos sends as its
input, so the next command does not run. Use `sudo -n` or `ssh -o BatchMode=yes`, which fail
instead.

### Shell syntax on Docker

On Docker, `run_cmd()` does not run a command string through a shell, but `exec_cmd()` does. For a
pipeline or a redirection, use `exec_cmd()`.

## Durable jobs

A job is a command that runs in the background of a session. It keeps running after your program
exits, and a later process can get its output and exit code:

```python
job = await session.start_job("make -j8", cwd="/work/app", env={"CI": "1"})
print(job.id)  # Save it, with the handle of the session.

# In a later process, after get_session():
job = await session.get_job(job_id)
result = await job.wait(timeout=600)
print(result.exit_code, result.stdout)
```

| Method | Effect |
|---|---|
| `session.start_job(command, cwd=, env=)` | Starts a job and returns it. The arguments mean the same as for `exec_cmd()`. |
| `session.get_job(job_id)` | Returns the job, or `None` if the session has no such job. |
| `session.list_jobs()` | Returns the jobs, oldest first. Use it if your program ended before it saved an ID. |
| `job.status()` | Returns the [status](#job-status). |
| `job.stream(follow=True, tail_bytes=)` | Yields the output from the start, as `JobOutput` objects with a `stream` and a `text`. It ends with the job, or with `follow=False` after the present output. With `tail_bytes`, it starts that many bytes before the end of each stream, and still yields all that the job writes later. |
| `job.wait(timeout=, max_output_bytes=)` | Waits for the end and returns a `CommandResult`. With `max_output_bytes`, the result has only the [end of a longer output](#limit-the-output). On a timeout, it raises `SessionTimeoutError`, and the job keeps running. |
| `job.cancel()` | Ends the processes of the job: `SIGTERM`, then `SIGKILL` after at least two seconds. |
| `job.remove()` | Deletes the output and the exit code of a job that has ended. |

Reading a job does not change it, so you can call `stream()` and `wait()` again. The output stays in
the session until you call `remove()` or end the session. It has no size limit, and `wait()` holds
all of it in memory. For a large output, use `stream()`, or `wait()` with `max_output_bytes`.

### Job status

| `JobStatus` | Meaning |
|---|---|
| `PENDING` | The shell of the session did not start the job yet, because it runs a foreground command |
| `RUNNING` | The process of the job exists |
| `FINISHED` | The job recorded an exit code |
| `CANCELLED` | The job was cancelled, and recorded no exit code |
| `LOST` | The job ended and recorded no exit code, for example because something killed it, or it can no longer start |

For a cancelled or lost job, `wait()` raises `SessionExecutionError`, but `stream()` still yields
its output.

### Where a job runs

| Aspect | tmux, screen, and dtach | Docker |
|---|---|---|
| Started by | The shell of the session, in a subshell | `/bin/sh` in the container |
| Directory and variables at the start | Those of the shell | Those of the container |
| Files of the job | `jobs` in the session root | `/tmp/diavlos-jobs-<handle>` in the container |

A job cannot change the directory or the variables of the session, and an `exit` in it ends only the
job. Its input is empty.

### Limits of jobs

- `terminate()` kills the jobs of the session. It cannot find a process that started a session of
  its own, for example with `setsid`.
- A job in tmux, screen, or dtach is `PENDING` until its line reaches the shell. If your program
  ended before it sent the line, or a foreground program read the line as input, the job stays
  `PENDING`. Use a timeout with `wait()`, and call `cancel()` if you do not need the job any more.
  In Docker, nothing delays a job, so one that did not start within two minutes is `LOST`.
- A job ends when its command ends. A process that the command left in the background keeps running,
  and `cancel()` does not end it. In the command, use `wait` to include it in the job.
- `cancel()` marks a job that is already `LOST` as `CANCELLED`.
- `list_jobs()` orders jobs by the time of a file. If `ls` compares only whole seconds, as in
  Alpine, jobs that started in the same second can be in any order.
- zsh starts background work at a lower priority, unless its option `BG_NICE` is off. This applies
  to jobs too.
- `cancel()` ends the process group of the job and all descendants of the job, such as the command
  that `timeout` runs. It cannot find a process that left the group and whose parent has exited, as
  a daemon does.
- If the disk of the session is full when a job ends, the exit code is lost, and the job is `LOST`.
  You can still read its output and remove it. A job that starts on a full disk does not run, and is
  `LOST` too.
- By default, the files of a tmux, screen, or dtach job are in `/tmp`, where the host can delete
  files that nobody used for some days: macOS after three, and systemd after ten by default. Each
  call of `status()`, `wait()`, `stream()`, `get_job()`, or `list_jobs()` counts as use, so look at
  a long job at least every two days. If the files are gone, the job keeps running, but its methods
  raise `SessionExecutionError`, and `get_job()` and `list_jobs()` do not find it. The same applies
  if a program in the session replaced a file of the job, for example with a FIFO.
- If a tmux, screen, or dtach session ends without `terminate()`, a job can keep running. See [Jobs
  of a session that ended](#jobs-of-a-session-that-ended).
- If the shell of the session cannot give a job a process group of its own, `cancel()` raises
  `SessionExecutionError`. It signals nothing, because the signal would end the session. This
  applies to a dtach session with dash as its shell.
- The command is in a file and, on tmux, screen, and dtach, in process arguments. See
  [Secrets in commands](#secrets-in-commands).

### Jobs of a session that ended

The shell of a tmux, screen, or dtach session can end before you call `terminate()`, for example
because of `exit` in a command or a crash of tmux. The files of its jobs stay on the host, and a job
can still run. `get_ended_session()` finds them:

```python
ended = await diavlos.get_ended_session(handle_id)
if ended is not None:
    for job in await ended.list_jobs():
        if await job.status() is JobStatus.RUNNING:
            await job.cancel()
        async for part in job.stream():
            print(part.text, end="")
    await diavlos.terminate_session(handle_id)  # Deletes the files of the jobs.
```

It returns an `EndedSession`, which has only `get_job()` and `list_jobs()`. It returns `None` if the
session still runs, and for a Docker session, whose jobs end with the container.

**Caution:** `terminate_session()` and `reconcile()` end a job that still runs, and delete its files.
To keep it running, use `terminate_session(kill_children=False)`. After that, Diavlos cannot find the
job any more.

## Finding a session again

`get_session()` rebuilds a session from its record. If the session no longer runs, it returns `None`
and releases nothing:

```python
found = await diavlos.get_session(session.handle_id)
if found is not None:
    with found:
        print((await found.exec_cmd("pwd")).stdout)
```

`with` closes the connections of the object, such as its Docker client. It does not end the session.
A later process must first load the saved registry. See [Persistence](registry.md#persistence).

## Opening an interactive shell

`interactive_shell()` attaches your terminal to a tmux, screen, or dtach session. In a Docker
session, it starts a new shell in the container: `bash` if the image has it, or else `sh`.

```python
await session.interactive_shell()
```

Several terminals can be attached to one session at the same time.

## Secrets in commands

**Caution:** Do not put secrets in command text or in `env`. Other users of a host can see them, and
an application can log them. Give a command its secret in a file that only the session user can
read.

Diavlos never logs command text, but the text can appear in these places:

- **Exceptions.** `SessionTimeoutError` and other exceptions that report a command include its text.
  The traceback of an exception from a failed command includes it too. An application that logs
  either one logs the command.
- **Process arguments on tmux, screen, and dtach.** Other users can list the `ssh` command line on
  the caller. They can also list the shell that runs the command on the session host.
- **Process arguments in Docker.** Other users can list the process of the command itself. The
  Docker host lists it too.
- **The spool.** On tmux, screen, and dtach, `exec_cmd()` writes the command to a script in the
  private spool of the session. The script is removed when the result is read, but the [output
  stays](#running-commands) for a while.
- **The files of a job.** `start_job()` writes the command and `env` to private files, which stay
  until you remove the job or end the session.
- **Scrollback and shell history in tmux and screen.** Both show a `run_cmd()` line in the scrollback
  that `capture_output()` returns. The shell can also save that line to its history. For
  `exec_cmd()`, the scrollback holds only the line that runs the spooled script, not the command.
  That line starts with a space, so a shell that ignores such lines does not save it to its history.
  Set `HISTCONTROL=ignorespace` in bash, or `setopt HIST_IGNORE_SPACE` in zsh.

The values of `env` have the same risk. On tmux, screen, and dtach, Diavlos sends them to the
session host as command text. They are therefore visible in the same places, including the traceback
of an exception.

## Reading session output

`capture_output()` returns the scrollback of the session, with the most recent output last. The
scrollback is what an attached terminal shows:

```python
print(await session.capture_output(lines=50))
```

Without `lines`, it returns the last 200 lines.

It does not report the output of one command. For that, use `exec_cmd()`. On tmux, screen, and
dtach, the two do not overlap: `exec_cmd()` redirects the output of the command to the spool, so
only the commands that `run_cmd()` sends reach the scrollback.

| Type | Source of the output | Setup |
|---|---|---|
| tmux | The scrollback of the first pane. The visible lines of the pane are returned in addition to `lines`. | None |
| screen | The scrollback and the visible lines of the window, without the empty ones at the end | None |
| Docker | The logs of the container | None |
| dtach | A log file, because dtach keeps no scrollback | Create the session with `keep_log=True` |

### Keep a log of a dtach session

To capture the output of a dtach session, create it with a log:

```python
session = await diavlos.create_session(SessionType.DTACH, workspace="/tmp/work", keep_log=True)
```

Without `keep_log=True`, `capture_output()` raises `SessionExecutionError`.

The path of the log is `session.log_path`, in the private directory of the session. Diavlos removes
the log together with that directory. A log has two costs:

- It grows without bound.
- The output reaches the log through `tee`, so the standard output of the shell is a pipe and not a
  tty. Programs that check for a terminal can behave differently.

## Copying files

`sync_local_to_remote()` copies a file or directory from the caller into a session.
`sync_remote_to_local()` copies one back:

```python
await session.sync_local_to_remote("data/input.csv", "/tmp/input.csv")
await session.sync_remote_to_local("/tmp/report.txt", "report.txt")
```

A Docker session stages each copy in its session root on the Docker host. `docker cp` moves the copy
between the container and the staging directory. The transport moves it between the staging
directory and the caller.

Name the whole destination path, and choose one that does not exist yet. If you copy a directory
onto a directory that exists, the result depends on the session. A local tmux, screen, or dtach
session merges the contents of the two. Otherwise, the source usually becomes a subdirectory of the
destination.

### Symlinks in a copy to a session

`sync_local_to_remote()` follows symlinks: the session gets a copy of what a link points to, not the
link. If you copy a directory and a link in it leads out of that directory, the call raises
`TransportError` and copies nothing. The author of the directory, such as a cloned repository, can
otherwise choose any file that you can read.

Diavlos does not check a path that is itself a link, because you named it. To include what the links
of a directory you trust lead to, copy it with `cp -RL` first, and send that copy.

### Symlinks in a copy from a session

**Caution:** If a tmux, screen, or dtach session runs untrusted code, copy only paths that the
session cannot write, or treat the copied files as data from the session host. The session can put a
link where you expect a file. It can then give you any file of the session host that the transport
user can read.

`sync_remote_to_local()` follows symlinks: it copies the file or directory that a link points to,
not the link.

A Docker session raises `TransportError` instead if a link leads out of what you copy, or is itself
the path that you copy. Such a link would resolve on the Docker host, outside the container. To copy
the target of a link, name the target. The Docker host needs `readlink -f` for this check. Without
it, Diavlos refuses every link.

### Copy the files of a manifest

`sync_from_manifest()` copies the files that a JSON manifest lists from the caller to the session.
The manifest is a list of objects, each with a `src` and a `dest` string:

```json
[
  {"src": "config/app.toml", "dest": "{home}/app.toml"},
  {"src": "$DATA_DIR/input.csv", "dest": "/tmp/input.csv"}
]
```

```python
await session.sync_from_manifest("manifest.json")
```

Diavlos resolves `src` and `dest` in this order:

1. It expands environment variables, such as `$NAME`, from the environment of the caller. An unset
   variable stays as it is.
2. It fills the `{name}` placeholders in the table below. An unknown placeholder stays as it is. For
   a literal brace, write `{{` or `}}`.
3. It resolves a relative `src` against `base_path`, which defaults to the directory of the
   manifest.

| Placeholder | Value |
|---|---|
| `{handle_id}` | The handle of the session. |
| `{home}` | The home directory in the session. If there is none, Diavlos logs a warning and uses `/root`. |
| `{container_id}` | The ID of the container. Docker sessions only. |

The transfers run concurrently, so they can finish in any order. To run them in manifest order, pass
`max_workers=1`. See [Concurrency](concurrency.md#concurrency).

| Exception | Cause |
|---|---|
| `ValueError` | The manifest cannot be read or is malformed, or `max_workers` is not positive. |
| `BatchSyncError` | One or more transfers failed. Its `errors` list holds a `SyncFailure` for each one, with a `mapping` and an `error`, in manifest order. |

## Ending a session

`terminate()` ends the runtime and every process that it can find in it, and releases the mounts and
forwards of the session. It removes the session root last. The anonymous volumes of a container, such
as those that a `VOLUME` of the image makes, are deleted with it. To keep data, use a named volume or a
mount:

```python
await session.terminate()
```

If one of these resources cannot be released, `terminate()` raises `SessionCleanupError` and leaves
the session root in place. To release a session that you know only by its handle, use
`Diavlos.terminate_session()`. See [Interrupted sessions](registry.md#interrupted-sessions).

### End a session with a block

A session does not end with your program. To end it also after an error or a cancellation, use
`terminating()`:

```python
from diavlos import terminating

session = await diavlos.create_auto_session(workspace="/tmp")
async with terminating(session):
    print((await session.exec_cmd("pwd")).stdout)
```

It calls `terminate()` at the end of the block, and raises what that raises. `with session:` is
different: it closes only the connections of the object, and the session keeps running.

### Processes that outlive the terminal

When a tmux, screen, or dtach session closes its terminal, a process can ignore the hangup. An
example is a process that was started with `nohup`. `terminate()` kills these processes too:

1. It sends `SIGTERM` to the process.
2. If the process does not exit in time, it sends `SIGKILL`. The limit is two seconds for a tmux
   or screen session, and the `stop_timeout` for a dtach session.

`terminate()` cannot find a process that started a session of its own, for example with `setsid`.
That process keeps running.

If the shell of the session has already ended, a release must first prove that the processes left in
its terminal belong to the session. One of these is sufficient for all of them:

- A job of the session still runs in the terminal.
- A process in the terminal has the environment of the session. In a dtach or screen session, the
  variable `DIAVLOS_SESSION` holds the handle. In a tmux session, tmux sets `TMUX`.

Without proof, Diavlos leaves the processes running and logs a warning. This occurs in these cases:

- On macOS, the system hides the environment of the programs that it includes, such as `/bin/bash`.
- A program was started with an empty environment, for example with `env -i`.

If the session is from an earlier version, or its host had no `pgrep` when it was created, only a job
that runs leads to the processes. Diavlos then gives no warning about other processes. The same
applies to the processes in a tmux pane other than the first, and in a screen window that was opened
later.

### Leave the processes running

To leave these processes running, pass `kill_children=False`:

```python
await session.terminate(kill_children=False)
```

If one of the processes still uses a mount of the session, `terminate()` then raises
`SessionCleanupError`.

A Docker session raises `ValueError` for `kill_children=False`, because the removal of a container
stops every process in it.

### Retries

`Diavlos.terminate_session()` also kills these processes when it ends an active session. If a
release fails or is cancelled, the record keeps the IDs of the processes. A later call to
`terminate()`, `terminate_session()`, or `cleanup_session()` then kills those that are left.

There are two exceptions:

- The host may have given the ID of a process to another process since. Diavlos then leaves the
  process running and logs a warning.
- After `kill_children=False`, a retry by handle leaves the processes running too.

If the processes cannot be killed, every retry fails. This occurs, for example, if the host has no
`pkill` or no [process information](requirements.md#process-information). To give up the processes,
do one of these:

- Pass `kill_children=False` to `terminate_session()` or `cleanup_session()`.
- Pass `--keep-children` to [`diavlos-cli terminate`](cli.md#commands).

## Errors

Every exception of Diavlos derives from `DiavlosError`. An invalid argument can also raise
`ValueError`.

| Exception | Raised when |
|---|---|
| `SessionSetupError` | A creation fails. `failed_step` names the step: `preflight`, `session_root`, `mounts`, `runtime`, or `forwards`. It is `None` for any other failure. `handle_id` names the session, and `cleanup_error` holds a failure of the rollback. |
| `SessionNameError` | The name of a new session is taken, or not valid for its type. It is a `SessionSetupError`. |
| `NoUsableToolError` | No type can start an [automatic session](#automatic-sessions). It is a `SessionSetupError`. |
| `SessionStateError` | The state of the session does not allow the call, for example after `terminate()`. |
| `SessionHostError` | The session is on a host that the `Diavlos` object does not serve. |
| `SessionExecutionError` | The session cannot run a command or a job to its end, or cannot read its result or output. A nonzero exit code raises it from [`CommandResult.check()`](#running-commands), and from `run_cmd()` in a Docker session, but not from `exec_cmd()`. |
| `SessionTimeoutError` | A command or job does not end before its `timeout`. |
| `SessionCleanupError` | A release leaves something behind. `failures` names each resource. See [Interrupted sessions](registry.md#interrupted-sessions). |
| `BatchSyncError` | A transfer of a [manifest](#copy-the-files-of-a-manifest) fails. |
| `ContainerConfigurationError` | The [container options](#container-options) are invalid. |
| `TransportError` | A command or a copy of the transport fails. See [Failed commands](transports.md#failed-commands). |
| `RegistryDataError` | A record is invalid. See [Record contents](registry.md#record-contents). |
| `RegistryConflictError`, `RegistryLockError` | Another process changed the record, or holds the lock of the file. See [Save to a file](registry.md#save-to-a-file). |

Forwards and mounts have exceptions of their own. See [Errors of forwards](forwards.md#errors) and
[Errors of mounts](sshfs-mounts.md#errors).

## Related pages

- [Registry](registry.md): persistence, session status, and the cleanup of interrupted sessions.
- [Concurrency](concurrency.md): the event loop, overlapping work, and cancellation.
- [Forwards](forwards.md): ports between the caller and a session.
- [SSHFS mounts](sshfs-mounts.md): caller directories in a session.
- [Architecture](architecture.md): the components and the session root.
