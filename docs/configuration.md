<!-- SPDX-License-Identifier: Apache-2.0 -->

# Configuration

This page describes how to set the path of each program that Diavlos runs, and how to configure
logging.

## Executables

Diavlos finds each program by name on `PATH`. One class variable holds the name of each program. If
a program is not on `PATH`, set its variable once, before you create a session:

```python
from diavlos.runtime.dtach import DtachRuntime
from diavlos.runtime.tmux import TmuxRuntime
from diavlos.transport import SSHTransport

TmuxRuntime.executable = "/opt/homebrew/bin/tmux"
DtachRuntime.executable = "/nix/store/…/bin/dtach"
SSHTransport.executable = "/usr/local/bin/ssh"
```

**Caution:** Do not change these variables while sessions exist. `reconcile()` can release the
record of a session that still runs. See
[Changes while sessions exist](#changes-while-sessions-exist).

If one process must use two installations of a program, define a subclass:

```python
from diavlos.runtime.tmux import TmuxRuntime


class VendoredTmux(TmuxRuntime):
    executable = "/opt/vendored/bin/tmux"
```

### Variables

`executable` names the main program of a class. The variable of a helper program starts with the
name of the helper.

| Class | Variables |
|---|---|
| `TmuxRuntime` | `executable` (tmux), `pgrep_executable`, `pkill_executable`, `timeout_executable` |
| `ScreenRuntime` | `executable` (screen), `pgrep_executable`, `pkill_executable`, `timeout_executable` |
| `DtachRuntime` | `executable` (dtach), `pgrep_executable`, `pkill_executable`, `timeout_executable` |
| `DockerRuntime` | `executable` (docker, for the `exec` and `cp` commands that a session runs), `ss_executable` |
| `SSHTransport` | `executable` (ssh), `scp_executable` |
| `SSHFSProvider` | `executable` (sshfs), `findmnt_executable`, `stat_executable`, `timeout_executable`, `unmount_executables` |

- A session uses the program of its runtime class, so the session needs no override of its own.
- A forward uses the `ssh` of `SSHTransport`, so the forward needs no override of its own. The
  forward reads `SSHTransport.executable` from the class, and a subclass of `SSHTransport` has no
  effect on it. To change the `ssh` that forwards use, assign to `SSHTransport.executable`.
- `DtachRuntime` finds its process by the name of the executable, so a dtach binary that is
  installed under a different name also works.

### Changes while sessions exist

Diavlos reads the variables when it renders a command. It does not write them into the session
record. As a result, `reconcile()` probes a tmux, screen, or dtach runtime through the *current*
executable. If that program does not find the runtime, `reconcile()` treats the runtime as gone and
releases its record. [Reconciliation](registry.md#reconciliation) describes this operation.

### Common utilities

The rendered shell snippets also use common utilities. The shell on the session host finds them on
its own `PATH`, and no class variable names them: `sh`, `mkdir`, `rmdir`, `rm`, `mv`, `cat`,
`printf`, `head`, `tail`, `tee`, `wc`, `ls`, `mkfifo`, `find`, `sleep`, `id`, `sed`, `cut`, `grep`,
`tr`, `touch`, `ps`, `uname`, and `base64`. All except `base64` are POSIX utilities.

If a host lacks one of these programs, as macOS does, Diavlos uses a replacement:

| Variable | Replacement |
|---|---|
| `timeout_executable` | `/usr/bin/perl`. A path that you set gets no replacement. Screen sessions still need `timeout`. |
| `findmnt_executable` | `/usr/bin/perl`, on macOS only |
| `unmount_executables` | `/sbin/umount`, on macOS only |
| `ss_executable` | `netstat` |
| `pkill_executable` | `/usr/bin/perl`, on macOS only. tmux sessions still need `pkill`. |

The directory checks for mounts also take `timeout` from `PATH`. `timeout_executable` applies only
to the probes of `SSHFSProvider` and the runtimes.

## Logging

Diavlos logs through the standard `logging` module. Its loggers have the names of its modules, under
`diavlos`. Diavlos sets no level and adds only a `NullHandler`, so it prints nothing until your
application configures logging:

```python
import logging

logging.basicConfig(level=logging.INFO)
logging.getLogger("diavlos").setLevel(logging.DEBUG)  # more, or less, from Diavlos alone
```

| Level | Content |
|---|---|
| `INFO` | A session is created or released. A mount or forward is added, restored, moved, or removed. A job is started or cancelled |
| `WARNING` | A problem that no exception reports, such as a staging directory that Diavlos could not remove |
| `DEBUG` | The steps in between, such as the start of a container or an attach to a session |

Diavlos does not log an error that it raises.

Messages name sessions by handle. They never contain command text, command output, or environment
values. They do contain host paths, mount sources, and the names of containers, images, and tmux
and screen sessions.

## Related pages

- [Requirements](requirements.md): the programs that each feature needs.
- [Transports](transports.md): options of the SSH transport.
- [Forwards](forwards.md): how forwards use `ssh`.
- [Registry](registry.md): session records and `reconcile()`.
- [Command line](cli.md): log options of `diavlos-cli`.
