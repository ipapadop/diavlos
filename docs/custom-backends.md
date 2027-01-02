<!-- SPDX-License-Identifier: Apache-2.0 -->

# Custom backends

This page explains how to write a backend and register it with `register_session_type`. A backend is a
session type, such as tmux or Docker. After registration, Diavlos creates, rebuilds, probes, and
releases the sessions of your backend in the same way as the built-in types. The registry stores
their records.

This page uses [`examples/custom_backend.py`](../examples/custom_backend.py) as the
example. It is a complete backend: a shell that reads its commands from a FIFO. Run it with this
command:

```bash
uv run python examples/custom_backend.py
```

## The parts of a backend

A backend has three parts:

| Part | Base | Purpose |
|---|---|---|
| Record schema | `diavlos.registry.SessionResourceData` | The fields that a session stores in the registry. |
| Runtime | `diavlos.runtime.Runtime` | Starts, inspects, and stops the thing that the session runs on. It works from a registry record alone. |
| Session | `diavlos.Session` or `diavlos.session.SpooledSession` | The object that the caller uses: commands, output, and the interactive shell. |

The runtime is separate from the session because a crash leaves only a record, and no session
object. Cleanup must be able to release everything from that record.

## 1. Define the record schema

The schema is a `TypedDict` that extends `SessionResourceData`. The base supplies the fields that
the shared code writes: the session root, the runtime state, the mounts, and the forwards.

```python
from diavlos.registry import SessionResourceData


class FifoShellData(SessionResourceData, total=True):
    handle_id: str
    host: str | None
```

Obey these rules:

- Declare `handle_id: str` and `host: str | None`. Both are required. `plan()` must record the host
  of the session, because a `Diavlos` refuses a record of a host that it does not reach.
- Make each field a class, a generic such as `list[str]`, or a union of these, such as `str | None`.
  `Literal` and `Any` are refused.
- Do not store secrets. The caller serializes the registry. Command text and environment values do
  not belong in it.

The registry refuses a record that has an unknown field, lacks a required field, or has a value of
the wrong type.

## 2. Write the runtime

### Class variables

Set these class variables:

| Variable | Meaning |
|---|---|
| `session_type` | The name of the session type. It must be the name that you register. |
| `locator_key` | The field that names the runtime in its ownership record, such as `fifo`. |
| `label` | The noun that error messages use, such as `FIFO shell runtime`. |
| `executable` | The program that drives the backend. Quote it in each command that you build. |
| `stages_mounts` | Leave it `False`, unless the backend has a mount namespace of its own. |
| `publishes_ports` | Leave it `False`, unless the backend has a network of its own. |
| `acquire_grace` | The number of seconds that a cancelled creation still waits for `acquire()` to end. Set it to `None` only if nothing can stop the start. A start that then fails is rolled back at once. |

If a backend sets `stages_mounts` or `publishes_ports`, it must handle mounts and forwards that are
added while the session runs, as the Docker backend does. It must override these methods:

- In the runtime: `takes_late_mounts`, `bind_late_mounts()`, and `bind_forwards()`.
- In the session: `_resolve_late_mounts()`, `_require_removable_mount()`, and
  `_bind_late_forwards()`.

The Docker backend also overrides these methods:

- In the runtime: `check_staged_mounts()`, `connect_forwards()`, `connect_reverse_forwards()`, and
  `check_reverse_forward()`.
- In the session: `_bind_late_reverse_forwards()` and `_require_removable_forward()`.

This page does not cover these methods. Before you set either variable, read `DockerRuntime` and
`DockerSession`.

### Coroutines and blocking calls

`acquire()`, `probe()`, and `kill()` are coroutines. So is every method of a runtime or a session
that reaches the host. Define each one with `async def`, and `await` the transport in it.

Put a call that blocks, such as a call into an SDK, in `asyncio.to_thread()`. When `asyncio.run()`
ends, it waits for such a call, even for one that a timeout or a cancellation stopped waiting for.
If a call can block for a long time, give it a daemon thread of its own.

### Required methods

Implement these methods:

| Method | Contract |
|---|---|
| `locator` | The name of the runtime that this creation will own, such as a path. It is a property, and it must be known after `plan()`. |
| `plan(handle_id)` | Return the complete session data, with the runtime in the state `PLANNED`. It must not change anything outside the process. Also store the locator in a top-level field named by `locator_key`, unless you override `recorded_locator()`. |
| `acquire(handle_id, mounts)` | Start the runtime and return its locator. Return only when `probe()` finds the runtime. If the tool refuses, raise `SessionSetupError`. |
| `probe(connection, locator)` | Return `PRESENT` or `ABSENT`. If you cannot tell, raise an exception. The session then stays in the registry. |
| `kill(connection, locator, stop_timeout=...)` | Stop the runtime. Return only when `needs_kill()` no longer finds it. If it does not stop, raise an exception. |

`probe()` and `kill()` are class methods, because they run without a runtime object. Their
`connection` is the transport by default. To supply another connection, override `connect()` and
`close()`, as the Docker backend does for its SDK client.

### Optional methods

Override these methods only if the backend needs them. `preflight()`, `release()`, `needs_kill()`,
and `_find_process_sessions()` are coroutines, and so are `connect()` and `close()`.

| Method | When to override |
|---|---|
| `preflight()` | To refuse a creation that cannot succeed, before anything is recorded. |
| `recorded_locator(data)` | To derive the locator from the handle. The default reads the top-level field named by `locator_key`. `probe()` gets this locator when a session is inspected. |
| `release(...)` | To refuse a record that names a runtime of another session, and to remove the files that the runtime made. The base method stops the runtime that the `runtime` field of the record names. |
| `activation_data()` | To record data that the backend learns while it starts. |
| `needs_kill(connection, locator)` | If something of the runtime can still run when `probe()` returns `ABSENT`. A release calls `kill()` only if this returns `True`. The default asks `probe()`. |
| `_find_process_sessions(data, transport)` | To let `terminate()` kill the processes that outlive the runtime. |

## 3. Write the session

Set `registry_schema` and `runtime_class`, then implement these methods. All of them except
`runtime_data()` are coroutines.

| Method | Contract |
|---|---|
| `create(transport, registry, *, host=None, ...)` | Build the runtime, call `diavlos.session.create_session(runtime)`, and return the session for the handle that it returns. `Diavlos.create_session()` always passes `host`. |
| `from_registry_data(data, transport, registry)` | Build the session from its record, then call `session._restore_resources()`, which restores the mounts and forwards. |
| `runtime_data()` | Return the fields that locate the runtime when the record is gone. |
| `send_command(command)` | Optional. Type a command into the shared shell of the session and do not wait for it. The default raises `SessionExecutionError`. `SpooledSession` supplies it. |
| `run(command, ...)` | Run a command and return its exit code and output. If you take `max_output_bytes`, return the end of a longer output, and set the sizes and `truncated` of the `CommandResult`. Diavlos itself never passes it. |
| `capture_output(lines=...)` | Return the recent output of the session. |
| `attach()` | Attach the terminal of the caller to the session. |

If the backend can only send a line of text to a shell, extend `SpooledSession`. You then implement
the coroutine `_send_line(line)`, and `SpooledSession` supplies `run()` and `send_command()`. This
`run()` collects the exit code and the output through files in the session root. The command runs in the
shell of the session, so a command such as `exit 3` ends the session. `SpooledSession` also supplies
[durable jobs](sessions.md#durable-jobs).

**Caution:** Start the shell of a `SpooledSession` in a POSIX session of its own, for example with
`setsid`. If a job runs when `terminate()` is called, Diavlos kills every process in the POSIX session
of that job.

If you write a transport that limits the time of each command, return that limit from
`call_time_limit()`. `run()` then waits on the host for less than that time.

If a call fails with a `TransportError` without an `exit_code`, `run()` reads the result again for up
to a minute. If the transport can tell that another attempt would fail too, override `may_recover()`.

A backend that extends `Session` directly has no jobs, and `start_job()` raises
`SessionExecutionError`. To support them, override `_job_host()` and return a
`diavlos.session.JobHost`. It names the directory of the jobs and runs commands where that directory
is. It also starts a job from its files, and tells whether a pending job can still start. If the
files outlive the runtime, also override `record_job_host()`, so that `get_ended_session()` finds
them. `SpooledSession` does both.

If the backend cannot support a method, raise `SessionExecutionError` with a message that says so.
The example does this for `capture_output()` and `attach()`.

`interrupt()` raises `SessionExecutionError` by default. If a `SpooledSession` can interrupt the
foreground command of its shell, override the coroutine `_send_interrupt()`. The shell must survive
the interrupt, and must not run the rest of the command.

To let callers declare mounts and forwards at creation, accept `mounts`, `mount_config`, `forwards`,
and `reverse_forwards` in `create()`. Pass them to `create_session()`, as `TmuxSession.create()`
does.

## 4. Register the backend

This excerpt uses `FifoShellData` from step 1 and the `FifoShellRuntime` class of the example. The
example contains the methods that the excerpt omits.

```python
from diavlos import register_session_type
from diavlos.session import SpooledSession


@register_session_type("fifo-shell")
class FifoShellSession(SpooledSession):
    registry_schema = FifoShellData
    runtime_class = FifoShellRuntime
```

These rules apply to the registration:

- The name has 1 to 32 characters: lowercase letters, digits, `_`, or `-`. It starts with a letter
  or a digit. Other names raise `ValueError`.
- `runtime_class.session_type` must be the same name. If it is not, registration raises `TypeError`.
- Registration applies to the whole process. A second class registered under a name replaces the
  first one. This is also true for the names of the built-in types.
- Import the module of the backend before you load a registry that holds its records. The registry
  refuses a record of a type that is not registered.

Callers then use the name. Run this snippet in a coroutine:

```python
from diavlos import Diavlos, LocalTransport, SessionFactory

diavlos = Diavlos(LocalTransport(), SessionFactory())
session = await diavlos.create_session("fifo-shell")
```

[`diavlos-cli`](cli.md) creates only the built-in types by name. An application that registers a
backend can let Diavlos pick it, as the next step describes.

## 5. Take part in automatic creation

This step is optional. It lets `create_auto_session()` pick your type, and `check_tools()` report
it. See [Automatic sessions](sessions.md#automatic-sessions) for the order of the types.

In the session class, define these members:

| Member | Contract |
|---|---|
| `automatic` | Set it to `True`. A class takes part only if it sets the variable itself. A registered subclass of `TmuxSession`, for example, does not inherit it. |
| `automatic_options(request)` | Return the arguments of `create()` for an `AutomaticRequest`, without `host`. The session must start in `request.workspace`. If the type cannot take something that the request holds, such as a mount, raise `ValueError` with the reason. Diavlos then passes over the type. `request.name` is the name that the caller chose, or `None`. Ignore it if your sessions have no name, and raise `SessionNameError` if it is not valid. This class method must not reach the host. |

In the runtime class, define what the type can do and how to check its tool:

| Member | Contract |
|---|---|
| `features` | The set of `Feature` values that your sessions support. It is empty by default. A type with `Feature.ISOLATION` takes part only if the caller asks for isolation. |
| `check_command()` | Return a snippet for `sh -c` that tests for the tool, or `None` (the default) for no shell check. Diavlos runs it with the snippets of the other types in one command, with a time limit for each. It must not change anything on the host. |
| `read_check(output)` | Return the `ToolStatus` for the output of the snippet. It is called only if the snippet exits with 0. Any other status makes the tool not usable. Diavlos logs the `reason`, so do not put command output in it. |
| `check_service(host)` | For a tool that a shell cannot check, such as a daemon behind an SDK: return its `ToolStatus`. The default returns `None`. This coroutine must limit its own time, and return a status that is not usable instead of raising an exception. |

Use `check_command()` or `check_service()`, not both. The status that `check_service()` returns
replaces the one of the shell check.

All of them are class members, because the check runs before a runtime object exists. If a type has
no check, automatic creation tries it when its turn comes, and `check_tools()` leaves it out.

If the tool is not usable after all, raise `SessionSetupError` in `preflight()`. Diavlos then tries
the next type. If the name of the session is taken, raise `SessionNameError`, there or in
`acquire()`, which stops the call. Any other exception in `preflight()` stops it too.

If the tool refuses to start the session, raise `SessionSetupError` in `acquire()`, or let the
`TransportError` of a command that exits with an error pass. Diavlos then tries the next type if the
rollback is complete. Any other exception stops the call, because the tool may still start the session
later. Do not turn a lost connection or a timeout into a `SessionSetupError`, unless you raise it
`from` a `TransportError` without an exit code.

The FIFO shell of the example does not take part. This module, in the directory of
`custom_backend.py`, adds a type that does. The inherited `create()` starts the shell in the
`workspace`:

```python
import shlex
from typing import Any

from custom_backend import FifoShellRuntime, FifoShellSession

from diavlos import AutomaticRequest, Feature, ToolStatus, register_session_type


class WorkspaceShellRuntime(FifoShellRuntime):
    session_type = "workspace-shell"
    features = frozenset({Feature.JOBS})

    @classmethod
    def check_command(cls) -> str:
        return f"command -v {shlex.quote(cls.tail_executable)} >/dev/null || echo missing"

    @classmethod
    def read_check(cls, output: str) -> ToolStatus:
        reason = f"needs {cls.tail_executable}" if "missing" in output else None
        return ToolStatus(cls.session_type, None, cls.features, reason)


@register_session_type("workspace-shell")
class WorkspaceShellSession(FifoShellSession):
    runtime_class = WorkspaceShellRuntime
    automatic = True

    @classmethod
    def automatic_options(cls, request: AutomaticRequest) -> dict[str, Any]:
        if request.mounts or request.forwards or request.reverse_forwards:
            raise ValueError("takes no mounts or forwards")
        if request.session_root_parent is not None:
            raise ValueError("does not support session_root_parent")
        return {"workspace": request.workspace}
```

## What the shared code does

### Creation

`create_session(runtime)` does these steps in order. It records each step before it does the
step.

1. It checks the declared mounts and forwards, then calls `runtime.preflight()`.
2. It chooses the handle and stores the record from `runtime.plan()` in the state `creating`.
3. It creates the session root, `runtime.session_root(handle_id)`, with mode 0700.
4. It makes the declared mounts.
5. It records the runtime as `ACQUIRING`, then calls `runtime.acquire()`.
6. It starts the declared forwards and reverse forwards.
7. It records the runtime as `OWNED` and the session as `active`.

If one of the steps 3 to 7 fails, the shared code releases what this attempt acquired and raises
`SessionSetupError`. Its `failed_step` names the step, or is `None` for step 7. An error in step 1
or 2 is raised unchanged, except that a `SessionSetupError` of `preflight()` gets the `failed_step`
`preflight`. A cancelled creation is rolled back in the same way as a failed one, and then raises the
cancellation. If a step may still take effect after the cancellation, nothing is released and the
record is kept. See [Cancellation](concurrency.md#cancellation).

If `acquire()` fails although the runtime can still start later, for example because the connection to
a daemon was lost, set `self.may_still_start = True` before you raise the error. Nothing is then
released, the record is kept, and the error has a `cleanup_error`.

If the process stops between two steps, the record shows how far the creation went.
`Diavlos.release_incomplete_session()` then releases the remainder. See [Interrupted
sessions](registry.md#interrupted-sessions).

### Session operations

The session base class supplies the rest:

- `terminate()`, `Diavlos.terminate_session()`, and `Diavlos.release_incomplete_session()` release
  the runtime, the forwards, the mounts, and then the session root.
- `Diavlos.session_status()` and `Diavlos.reconcile()` call `probe()` through the record.
- Callers can add and remove mounts, forwards, and reverse forwards while the session runs.
- File copies go through the transport. If the backend has a file system of its own, as Docker does,
  override `push()` and `pull()`.

### The session lock

A lock for each session keeps its release, and the addition, removal, and restoration of its
mounts and forwards, from running at the same time. The task that holds the lock can take it again,
and so can the methods of your runtime that it calls. A task that you start cannot take it. Do not
start tasks that add, remove, or restore the resources of the same session. See [Locking and
concurrency](architecture.md#locking-and-concurrency).

## Rules for a crash-safe backend

1. **Record before you act.** `plan()` must name everything that a later cleanup needs to find. Do
   not create a resource that the record does not name.
2. **Derive locators from the handle.** The example keeps its FIFO at
   `<session root>/fifo-shell/fifo`. Its `release()` refuses a record that names a different path. A
   stale or changed record then cannot make release act on something that another session owns.
3. **Act only on what the session owns.** The example matches its process by the FIFO path, which
   holds the handle. A name that the caller chooses is not sufficient, because another process can
   use the same name later. Every local user can also start a process with the same command line, so
   find and signal processes with `own_processes_command()` and `signal_command()` of `Runtime`.
   They ignore the processes of other users.
4. **Report only what you observed.** `probe()` returns `ABSENT` only when the runtime is known to
   be gone. If the check itself fails, raise an exception. `reconcile()` releases the resources of a
   session that is reported absent.
5. **Make release repeatable.** Release can run again after a failure. Removing a file that is gone
   must succeed.
6. **Keep working files in the session root.** No other user can create anything in it.
   - To let callers choose [its directory](sessions.md#directory-of-the-session-root), take
     `session_root_parent` in `create()` and pass it to `Runtime.__init__()`. Then get the root from
     `self.session_root(handle_id)` during the creation, from `recorded_session_root(data,
     handle_id)` in the class methods, and from `session.session_root` in the session. The example
     does not support this, so it uses `session_root_path`.
   - Make a directory there with `private_directory_command`, which first checks that the root is
     private. This command sets `umask 077` for its shell, so start the runtime in a separate
     command.
   - Remove files with `owned_root_command`. It does nothing if the root is no longer a directory of
     this user.
   - Remove your files by their own paths. The shared code removes the root with `rmdir`. A file
     that you leave makes the cleanup fail, and the record stays for a retry.
7. **Do not remove a directory recursively** if a mount can be below it.
8. **Name each program in one class variable**, and quote it with `shlex.quote` in each command. A
   user can then set an install path in one place. See [Executables](configuration.md#executables).
9. **Do not log command text, command output, or environment values.**

## Imports

| Name | Import from |
|---|---|
| `register_session_type`, `Session`, `SessionFactory`, `SessionRegistry`, `ResourceState`, `RuntimeStatus`, `ResolvedMount`, `MountSpec`, `SSHFSConfig`, `Transport`, `AutomaticRequest`, `Feature`, `ToolStatus`, the exceptions | `diavlos` |
| `SpooledSession`, `create_session` | `diavlos.session` |
| `Runtime` | `diavlos.runtime` |
| `SessionResourceData`, `OwnedResource` | `diavlos.registry` |
| `session_root_path`, `recorded_session_root` | `diavlos.session_root` |
| `private_directory_command`, `owned_root_command` | `diavlos.private_directory` |

## Limits of the example

- `terminate()` stops the `tail` process. The shell then exits after the command that it runs. The
  example does not kill a command that continues to run.
- The example needs `sh`, `tail`, `mkfifo`, and `pgrep` on the session host, and `timeout` and
  `/proc` on Linux.

## Related pages

- [Architecture](architecture.md): the components and design rules that a backend must fit.
- [Sessions](sessions.md): the built-in session types and the session API.
- [Registry](registry.md): records, status, reconciliation, and cleanup.
- [Concurrency](concurrency.md): the event loop and cancellation.
