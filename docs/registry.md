<!-- SPDX-License-Identifier: Apache-2.0 -->

# Session registry

This page describes the registry: what it records, how to save it, and how to use it to check,
sweep, and clean up sessions. The snippets run in a coroutine and use a `diavlos` object, an
instance of `Diavlos`.

`SessionRegistry` keeps the metadata of sessions in memory only. Each session has one record, stored
under its handle. `FileSessionRegistry` also saves each change to a file.

## Persistence

The registry is not saved unless you choose how:

- [Save to a file](#save-to-a-file) with `FileSessionRegistry`.
- [Hold a session](#hold-a-session), if several processes use the file.
- [Save each change](#save-each-change) in your own way, for example to a database.

You can also save the registry by hand. Serialize `registry.data`, a JSON-compatible dictionary, in
any way, and pass it back as `SessionRegistry(data)` to rebuild sessions later.

### Save to a file

`FileSessionRegistry` saves each change to a JSON file before Diavlos acts on it. Use it in place of
`SessionRegistry`:

```python
from diavlos import Diavlos, FileSessionRegistry, LocalTransport, SessionFactory

registry = FileSessionRegistry("~/.local/state/my-app/sessions.json")
diavlos = Diavlos(LocalTransport(), SessionFactory(), registry)
```

The first change creates the file, and its directory if necessary. Only the owner can read the file.
A crash leaves the old contents or the new contents, never a part.

Several processes can use one file:

- A change takes a lock on `FILE.save.lock`, loads the file again, and replaces only the record of its own
  session. The changes of other processes to other sessions stay.
- If another process changed the same session, the change raises `RegistryConflictError`, and the
  operation stops before its next step. Build a new `FileSessionRegistry` and a new `Diavlos` to
  continue from the current record. The error can reach you as the cause of another one, such as
  `SessionCleanupError`.
- `user_data` and the rest of a record do not conflict. One process can replace the `user_data` of a
  session while another one adds a forward.
- If another process ended a session, you can still terminate it, and `reconcile()` still releases it.
  Both remove what is left of it.
- A registry shows the file as it was when you built it, with its own changes. To see the sessions of
  other processes, build a new one.
- If another process holds the lock for longer than `lock_timeout`, by default 2 seconds, the change
  raises `RegistryLockError`.

A record that this version of Diavlos cannot read does not affect the other sessions. It can come from
another version, or from a custom backend that is not registered. Diavlos keeps it in the file as it
is, and does not act on its session:

- `registry.unreadable` maps its handle to an `UnreadableRecord` with the `reason` and the `record`.
  `registry.data` and `list_sessions()` do not have it.
- `session_status()` returns `UNUSABLE`, and `get_session()` of `Diavlos` returns `None`.
- `terminate_session()`, `cleanup_session()`, and the methods of the registry that read or change one
  record raise `RegistryDataError`. For `reconcile()`, see [Reconciliation](#reconciliation).

To use or end such a session, use the version that created it, or register its backend before you
load the file.

These limits apply:

- A change blocks the event loop while it waits for the lock and until the file is on disk. This
  usually takes milliseconds.
- `user_data` must be serializable as JSON.
- Use the file from one machine only, and on a local filesystem. The record of a local session does
  not name the machine, so from another machine the session looks vanished.
- Write to the file only through `FileSessionRegistry`. The lock does not stop other programs.

### Hold a session

A `FileSessionRegistry` refuses a conflicting change, but two processes can still work on the same
session until then. To keep others from a session for longer than one change, hold it:

```python
import asyncio

from diavlos import Diavlos, FileSessionRegistry, LocalTransport, SessionFactory

FILE = "~/.local/state/my-app/sessions.json"


async def create() -> str:
    async with FileSessionRegistry.hold_new(FILE) as registry:
        diavlos = Diavlos(LocalTransport(), SessionFactory(), registry)
        session = await diavlos.create_auto_session(workspace="/tmp")
        return session.handle_id


async def end(handle_id: str) -> None:
    async with FileSessionRegistry.hold(FILE, handle_id, wait=5) as registry:
        await Diavlos(LocalTransport(), SessionFactory(), registry).terminate_session(handle_id)


asyncio.run(end(asyncio.run(create())))
```

Both give a registry that is loaded after the lock is taken, so build the `Diavlos` object inside the
context. The lock ends with the context, or with the process if it crashes.

- `hold(path, handle_id)` holds one session, with or without a record. If another holder has the
  session, it raises `SessionBusyError` at once. With `wait`, it first tries again for that number of
  seconds.
- `hold(path, handle_id, shared=True)` shares the session with other holders that pass `shared=True`,
  and keeps out those that do not. Use it to run commands in a session that nobody may end meanwhile.
  Do not change the session then. If it has mounts, forwards, or reverse forwards, do not share it
  while you connect, because `get_session()` restores those that are missing and changes the record.
- `hold_new(path)` holds each session that the registry creates, from before its first record. Without
  it, another process that releases incomplete sessions can take the new session for one that a crash
  left.

These limits apply:

- The lock keeps out only other holders: callers of these methods, in any process, and
  [`diavlos-cli`](cli.md#commands-at-the-same-time). A plain `FileSessionRegistry` takes no such lock,
  and neither does `Diavlos.reconcile()`. To release the sessions that no longer run, hold each one,
  and check its `session_status()` again before you end it.
- A task that holds a session cannot hold it again: the second call raises `SessionBusyError`.
- Hold the sessions of one file from one event loop, as for [the other objects of a
  registry](concurrency.md#concurrency).
- If a program holds the lock of the whole file, as `diavlos-cli` 0.1.0 does, both methods raise
  `RegistryLockError` after `lock_timeout`, by default 2 seconds.

### Save each change

Session creation and termination record each step in the registry before they act on it, so an
interrupted operation can be found and cleaned up later. This record survives a crash only if you
save the registry each time it changes.

To do so, pass `on_change`. Diavlos calls it with `registry.data` after every mutation. The callback
must write the data durably before it returns. If it raises an exception, the registry rolls back
the mutation in memory, and the operation stops before it touches any external resource.

```python
import json
import os
from pathlib import Path

from diavlos import SessionRegistry

path = Path("sessions.json")


def save(data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        json.dump(data, stream)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


registry = SessionRegistry(json.loads(path.read_text()) if path.exists() else None, on_change=save)
```

This example is sufficient for one process. For a file that several processes share, use
[`FileSessionRegistry`](#save-to-a-file).

## Record contents

Each record has these parts:

| Key | Content |
| --- | --- |
| `schema_version` | The version of the record shape. |
| `type` | The session type: a `SessionType` value, or a name that a [custom backend](custom-backends.md) registered. |
| `state` | The lifecycle state. See [Lifecycle states](#lifecycle-states). |
| `data` | The data that Diavlos manages. It must match the schema of the type exactly. |
| `user_data` | A value of the caller. See [User data](#user-data). |

The schemas of the built-in types are `DockerSessionData`, `TmuxSessionData`, `ScreenSessionData`,
and `DtachSessionData`. The `handle_id` in `data` must be equal to the key of the record.

A handle names host paths that cleanup removes. It must therefore have 1 to 40 characters, each a
letter, a digit, `_`, `.`, or `-`, and it must start with a letter or digit. Generated handles are
UUIDs.

The constructor and `set_session()` raise `RegistryDataError` if a record breaks these rules. The
constructor of `FileSessionRegistry` [keeps such a record](#save-to-a-file) instead.
`SessionRegistry.validate(data)` does the same check without building a registry.

### Lifecycle states

The state of a record only moves forward:

| State | Meaning |
| --- | --- |
| `creating` | Creation is in progress, or it was interrupted. |
| `active` | Creation is complete. |
| `cleanup_pending` | Release of the session started and is not complete. |

A record in the `creating` or `cleanup_pending` state is incomplete. `list_sessions()` returns only
the active sessions, unless you pass `include_incomplete=True`.

### User data

A record can hold `user_data`, any value that the caller wants to associate with the session. The
default is `None`. Diavlos stores the value but never reads or validates it. If you save
`registry.data`, keep the value serializable.

- To set the value when you store a session, pass it to `create_session(..., user_data=...)` or
  `set_session(..., user_data=...)`.
- To read the value, call `registry.get_user_data(handle_id)`.
- To replace the value, call `registry.set_user_data(handle_id, value)`.

## Session status

`session_status()` reports the status of one handle and changes nothing:

```python
from diavlos import SessionStatus

match await diavlos.session_status(handle_id):
    case SessionStatus.ACTIVE:
        ...  # record active, runtime present
    case SessionStatus.VANISHED:
        ...  # record active, runtime gone
    case SessionStatus.INCOMPLETE:
        ...  # creating or cleanup-pending
    case SessionStatus.UNUSABLE:
        ...  # record cannot be read
    case SessionStatus.UNKNOWN:
        ...  # no such handle
```

`get_session()` gives less detail:

| Status | Result of `get_session()` |
| --- | --- |
| `ACTIVE` | Rebuilds the session and returns it. |
| `VANISHED` | Returns `None`, and keeps the record and the resources. See [Jobs of a session that ended](sessions.md#jobs-of-a-session-that-ended). |
| `INCOMPLETE` | Raises `SessionStateError`. See [Interrupted sessions](#interrupted-sessions). |
| `UNUSABLE` | Returns `None`. |
| `UNKNOWN` | Returns `None`. |

For a session on another host, `session_status()` and `get_session()` both raise `SessionHostError`.

## Reconciliation

`get_session()` never releases a session, so records whose runtime is gone accumulate. `reconcile()`
sweeps the whole registry. It probes the runtimes concurrently and releases the resources of each
session whose runtime is gone or whose data cannot be used. Then it returns a `ReconcileReport`:

```python
report = await diavlos.reconcile()
print(report.active, report.released, report.incomplete, report.failed)
```

| Field | Content |
| --- | --- |
| `active` | The handles whose runtime is present. |
| `released` | The handles whose resources were released and whose records were deleted. |
| `incomplete` | The handles of incomplete records, which the sweep did not change. |
| `failed` | The exception for each handle that could not be probed or released. |

A failure on one handle does not stop the sweep. In these cases, Diavlos always keeps the record and
reports the handle in `failed`:

- The session is on another host. The exception is a `SessionHostError`. If you use several hosts,
  call `reconcile()` on the `Diavlos` object of each host.
- `FileSessionRegistry` [cannot read the record](#save-to-a-file). The exception is a
  `RegistryDataError`.
- The handle is not a safe path component. The exception is a `RegistryDataError`, and Diavlos never
  releases such a record.

### Incomplete records

By default, `reconcile()` reports incomplete records and does not change them. In the registry, a
record that a crash left looks exactly like the record of a session that is being created now.

**Caution:** Do not pass `cleanup_incomplete=True` while a session is being created against the
registry. The sweep would release that session and break its creation.

If no session is being created, pass `cleanup_incomplete=True` to release the incomplete records
too. Alternatively, release them one at a time with `cleanup_session()`.

## Interrupted sessions

A crash or a failed cleanup can interrupt the creation or the termination of a session. The registry
then holds an incomplete record, and `cleanup_session()` completes the release. After a crash, this
is possible only if the registry was [saved at each change](#save-each-change).

**Caution:** Run this loop only when no session is being created against the registry, because it
also releases a session whose creation is in progress.

```python
for handle_id in diavlos.list_sessions(include_incomplete=True):
    if handle_id not in diavlos.list_sessions():
        await diavlos.cleanup_session(handle_id)
```

`cleanup_session()` releases the resources in this order, and then deletes the record:

1. The runtime.
2. The forwards and reverse forwards.
3. The mounts, and the directories made for them.
4. The session root.

If the [directory that you chose for the session
root](sessions.md#directory-of-the-session-root) does not exist, steps 3 and 4 fail.

If a resource cannot be released, `cleanup_session()` raises `SessionCleanupError`. Its
`failures` holds a `CleanupFailure` for each one, with a `phase`, a `resource_type`, a `locator`,
and an `error`. The record stays, so you can try again later. For an active session,
`cleanup_session()` raises `SessionStateError`.

Cleanup removes only what the registry proves that Diavlos created. For the effect on mount targets,
see [Interrupted sessions with mounts](sshfs-mounts.md#interrupted-sessions).

### Sessions that cannot be rebuilt

`get_session()` can fail to rebuild a session, for example with `MountRecoveryError` because a mount
cannot be restored. The record then stays active, so `cleanup_session()` refuses it. Release the
session by its handle, which needs no `Session` object:

```python
await diavlos.terminate_session(handle_id)
```

## Lost registry

If the registry is lost, for example because the container or virtual machine of the caller was
replaced, its sessions do not end. They go on with their jobs and files, and never expire. An empty
registry names none of them, so `list_sessions()` and `reconcile()` do not find them.

Diavlos can find such sessions on their host by what it marks, and end them one at a time. The search
returns an `UnrecordedReport`, whose `sessions` are `UnrecordedSession` objects:

```python
report = await diavlos.find_unrecorded_sessions()
for session in report.sessions:
    print(session.handle_id, session.session_type, session.name, session.status)

await diavlos.terminate_unrecorded_session(handle_id)
```

**Caution:** Another registry can hold the record of a session that this search finds, for example
that of another agent. End only a session that you know is yours. For this reason,
`terminate_unrecorded_session()` needs the whole handle, and nothing ends several sessions at once.
It refuses a session that has a record in the registry of the `Diavlos` object.

In the shell, use [`diavlos-cli list --unrecorded`](cli.md#sessions-without-a-record).

### What the search finds

| Session | Found by |
|---|---|
| tmux | The session option `@diavlos-handle` |
| Docker | The container label `diavlos.handle` |
| dtach, screen | The [session root](architecture.md#session-root) `diavlos-session-<handle>`, in `/tmp` |
| A session of any type that has ended | Its session root, if it is left |

- A session root can be in [a directory that you chose](sessions.md#directory-of-the-session-root). To
  search that directory too, pass `session_root_parent`. Without it, a dtach session there is not
  found, and the root of a tmux or Docker session there stays.
- `session_type` and `status` are `None` if only a session root is left that does not tell its type.
  The session can have ended, but it can also belong to a custom backend, or run where the search does
  not look, for example under another `TMUX_TMPDIR`. Diavlos refuses to end it if tmux could not be
  searched, because tmux can still run it.
- `not_searched` has the reason for each type that could not be searched, such as Docker without a
  daemon.
- `problem` has the reason if Diavlos refuses to end the session, for example because two tmux
  sessions have the same handle.

### What the release leaves

`terminate_unrecorded_session()` ends the runtime and its child processes, as `terminate_session()`
does, and deletes the session root with the output of the jobs. The marks do not tell the rest, so
it stays:

- **Mounts.** If anything is mounted in the session root, the session ends, but the root stays, and
  the method raises `SessionCleanupError` with its path. Unmount it, then call the method again. A
  mount of a tmux, screen, or dtach session is at the target that you chose. To find it, look for a
  source that starts with `diavlos-` in the output of `mount` on the session host.
- **Forwards.** A tunnel runs on the machine of the caller, and ends with it.
- **Processes that outlived the terminal** of a session that had already ended, other than its jobs.
  Diavlos finds the jobs by their files in the session root, and ends them.
- **The stop timeout** of the session is not known, so the default applies.

### End a session by hand

If you cannot run Diavlos, use these commands on the session host. Replace `HANDLE`, `NAME`, and `ID`.
First check that nothing is mounted in the session root, with `mount | grep HANDLE`.

| Type | Find | End |
|---|---|---|
| tmux | `tmux list-sessions -F '#{@diavlos-handle} #{session_name}'` | `tmux kill-session -t '=NAME'` |
| Docker | `docker ps -a --filter label=diavlos.handle --format '{{.ID}} {{.Label "diavlos.handle"}}'` | `docker rm -f ID` |
| screen | `ls /tmp/diavlos-session-*/screen` | `SCREENDIR=/tmp/diavlos-session-HANDLE/screen screen -S NAME -X quit` |
| dtach | `pgrep -af 'dtach -n .*/diavlos-session-'` | `pkill -f 'dtach -n /tmp/diavlos-session-HANDLE/'` |

Then delete the session root, `/tmp/diavlos-session-HANDLE`.

## Related pages

- [Sessions](sessions.md): create, use, and end a session.
- [SSHFS mounts](sshfs-mounts.md): how mounts are recorded, restored, and released.
- [Forwards](forwards.md): how forwards are recorded and restored.
- [Architecture](architecture.md#session-lifecycle): the design of the session lifecycle.
- [Command line](cli.md#registry-file): the registry file of `diavlos-cli`.
