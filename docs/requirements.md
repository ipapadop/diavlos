<!-- SPDX-License-Identifier: Apache-2.0 -->

# Requirements

This page lists the platforms that Diavlos supports, the programs that each feature needs, and the
versions that the tests ran with.

## Supported platforms

Diavlos requires Python 3.11 or later. The caller and the session host can each run Linux or macOS:

| Feature | Linux | macOS |
|---|---|---|
| tmux and dtach sessions, jobs, SSH, and forwards | Yes | Yes |
| Docker sessions | Yes, with limits if Docker [runs containers in a virtual machine](#docker-in-a-virtual-machine) | With the same limits, and not in the regular tests |
| SSHFS mounts for tmux and dtach sessions, by session host | Yes | Yes, with FUSE-T |
| SSHFS mounts for Docker sessions, by session host | Yes, unless Docker runs containers in a virtual machine | No |

screen sessions, with the same features except [interrupts](sessions.md#interrupting-a-command), need a
Linux session host. They are not supported on a macOS session host, because they need `timeout`.

Windows is not supported, because the transports and sessions run POSIX tools such as `ssh`, `tmux`,
and `dtach`.

## Required programs

Diavlos runs the programs in this table but does not install them. The program and the service of
the backend that you select must be available before you create a session. A host needs only the
programs of the features that use it.

| Feature | Caller | Session host |
|---|---|---|
| `SSHTransport`, port forwards | OpenSSH client 8.7 or later (`ssh`, `scp`) | `sshd` with the SFTP subsystem |
| Jobs | | `base64`, `find`, and [process information](#process-information). For a Docker session, these and `/bin/sh` in the image, and a writable `/tmp` in the container |
| tmux sessions | | `tmux` 2.1 or later, `base64`, `pgrep`, `pkill`, `timeout`, and [process information](#process-information) |
| screen sessions, not on macOS | | `screen` 4.0 or later, `/bin/bash`, `base64`, `pgrep`, `pkill`, `timeout` of GNU coreutils, and [process information](#process-information) |
| dtach sessions | | `dtach`, `/bin/bash` unless you pass another `shell`, `base64`, `pgrep`, `pkill`, `timeout` of GNU coreutils, and [process information](#process-information) |
| [Automatic sessions](sessions.md#automatic-sessions) and the check of the tools | | `sed`, and what the picked session type needs |
| Docker sessions | For a remote host, the `docker-ssh` extra | A Docker daemon that the caller can reach. File copies and `interactive_shell()` also need the `docker` CLI |
| Reverse forwards into Docker sessions | | `ss` or `netstat`. Also `GatewayPorts clientspecified` in the configuration of `sshd`, unless Docker [runs containers in a virtual machine](forwards.md#reverse-forwards-of-a-remote-docker-session) |
| SSHFS mounts | See [SSHFS mounts](sshfs-mounts.md) | See [SSHFS mounts](sshfs-mounts.md) |

If a program is not on `PATH`, set its path as [Executables](configuration.md#executables)
describes.

### Process information

Diavlos identifies a process by its start time and its POSIX session, so that it never signals
another process that has the same ID. It reads them from `/proc`, and on macOS, which has none, with
`/usr/bin/perl`. On a host that offers neither, the command of a job does not run, and Diavlos reports an
error instead of killing the processes that a session leaves.

On macOS, only root can read the start of another user's process by the clock that never changes. If
only such processes are left of a session, as from `sudo`, a retry of its cleanup fails until they
end.

On Linux, the caller also needs `/proc`, to close a forward [whose control socket is
gone](forwards.md#tunnels-rebuilds-and-release).

### macOS session hosts

macOS includes every program that the table names, except these:

- `tmux` and `dtach`. Install them, for example with Homebrew.
- `timeout`, `ss`, and `findmnt`. Diavlos has [replacements](configuration.md#common-utilities).
- `sshfs`. Install [FUSE-T](sshfs-mounts.md#macos-session-hosts).

The replacement of `timeout` does not apply to screen sessions, which are not supported on macOS.

A command over SSH does not read the login profile, which is where Homebrew extends `PATH`. If
Diavlos does not find `tmux` or `dtach`, do one of these on the session host or in your program:

- Extend `PATH` in `~/.zshenv`, or in `~/.bashrc` if the login shell is bash.
- Set the [path of the program](configuration.md#executables), such as `/opt/homebrew/bin/tmux`.

### Docker in a virtual machine

Docker on macOS runs containers in a Linux virtual machine. The regular tests [do not cover
it](integration-testing.md). The Docker integration tests that need no
SSHFS ran separately, with Python 3.12 and Colima on macOS 15 (Intel): 24 passed, and one that does not
apply to macOS was skipped.

These limits apply to every Docker host that runs containers in a virtual machine. Diavlos recognizes
one by comparing the kernel that Docker reports with the kernel of the host. Docker Desktop on Linux
is probably one too, but was not tested.

- Declare each forward when you create the session, because you cannot [add one
  later](forwards.md#docker-sessions).
- A Docker session cannot have [SSHFS mounts](sshfs-mounts.md#macos-session-hosts).
- A reverse forward has [another address](forwards.md#reverse-forwards-of-a-remote-docker-session).

### Remote Docker hosts

For a remote Docker session, the Docker SDK connects to `ssh://<host>`. This connection needs
`paramiko`, which the `docker-ssh` extra installs:

```shell
python -m pip install "diavlos[docker-ssh]"
```

The Docker calls of a session share one SSH connection, and each command that runs at the same time
needs at least one SSH session of its own in it. sshd allows ten by default and refuses more, so
increase `MaxSessions` on the host if you run more than about eight commands at once.

## What has been tested

Except where a result names another system, the results in this section are from one Linux machine. A
version that is not in the tables can work, but no test ran with it.

### Test suites

- The unit suite passed on Linux with Python 3.11.15, 3.12.14, 3.13.15, and 3.14.4.
- On macOS 26 (arm64), the unit suite passed with Python 3.11 and 3.14, and the integration tests
  that do not need Docker passed with Python 3.12. These ran on a GitHub-hosted runner, with OpenSSH
  10.5p1, tmux 3.8a, dtach 0.9, and FUSE-T 1.2.9. The unit tests of Linux commands skip themselves
  there.
- On macOS 15 (Intel), the unit suite and the integration tests that need neither Docker nor SSHFS
  passed once with Python 3.12.
- The integration suite passed, with no test skipped, with Python 3.14.4 on Ubuntu 26.04 (Linux
  7.0). This suite uses real sessions, daemons, and network connections. The SSH host was
  `localhost` in each test.
- The SSH tests of tmux and dtach sessions also passed against a [separate SSH
  host](integration-testing.md#a-separate-ssh-host). This container runs Alpine Linux 3.20, and
  shares no files, processes, or network addresses with the caller.

[Integration testing](integration-testing.md) describes how to run each suite.

### Tested versions

| Component | Tested version |
|---|---|
| OpenSSH client and server | 10.2p1. The SSH tests also ran on Ubuntu 24.04 with the server 9.6p1, and the clients 9.6p1 and 8.7p1 |
| tmux | 2.1, 2.6, 2.9a, 3.0a, 3.2a, 3.3a, 3.4, 3.5a, and 3.6 |
| dtach | 0.9 |
| GNU Screen | 4.09.01 |
| Docker daemon and CLI | 29.10.2 |
| Docker SDK for Python | 7.2.0. The unit tests also ran with 7.1.0 |
| SSHFS | 3.7.3, with FUSE 3.18.2 |
| Shells for the session commands | bash 5.3.9, dash 0.5.12, zsh 5.9 |
| Container image | `alpine:3.20` |

The tmux versions older than 3.6 were built from the release sources and ran the local tmux tests.
The other tests ran with tmux 3.6. The tmux and dtach sessions also ran with `zsh` as their shell.

### Tested features

The integration suite covers these features:

| Feature | Tested with |
|---|---|
| Commands and output capture | tmux, dtach, and Docker sessions, each local and over SSH |
| Automatic sessions, and the check of the tools | tmux, screen, dtach, and Docker, each local and over SSH |
| Creation, `exec_cmd()`, the end of jobs at termination, and rebuild from a registry | screen sessions, each local and over SSH |
| Interrupts | tmux and dtach sessions, each local and over SSH |
| Jobs | tmux, dtach, and Docker sessions, each local; tmux and Docker sessions over SSH |
| File copies | Local and SSH transports; tmux and Docker sessions |
| Rebuild from a registry | tmux, dtach, and Docker sessions |
| Port forwards | tmux sessions over SSH; Docker sessions, local and over SSH |
| Reverse forwards | tmux sessions over SSH; Docker sessions over SSH |
| SSHFS mounts declared at creation | tmux, dtach, and Docker sessions |
| SSHFS mounts added later | tmux and Docker sessions |
| `diavlos-cli`: sessions, commands, and jobs | Local tmux sessions |
| `diavlos-cli`: refused input of `exec`, and sessions after the registry is lost | Local tmux, screen, dtach, and Docker sessions |
| `diavlos-cli`: `create auto` | tmux sessions, local and over SSH |
| `diavlos-cli`: file copies | tmux, dtach, and Docker sessions, each local and over SSH |
| `diavlos-cli`: forwards and reverse forwards | tmux and Docker sessions over SSH |
| `diavlos-cli`: interrupts and terminal output | Local tmux sessions |
| `diavlos-cli`: mounts | Local tmux sessions |
| `diavlos-cli`: container options, except limits, GPUs, and devices | Local Docker sessions |
| `diavlos-cli`: forwards declared at creation | Docker sessions, local and over SSH |
| `examples/interactive.py`, `examples/container.py` | A local Docker session |
| `examples/commands.py`, `jobs.py`, `registry.py`, `files.py`, and `parallel.py` | Local tmux sessions |
| `examples/reverse_forward.py`, `examples/mounts.py` | tmux sessions over SSH |

The unit suite tests manifest sync and `reconcile()`. The integration suite runs them only through
`diavlos-cli` and in the examples. The unit suite also runs the custom backend of
[`examples/custom_backend.py`](../examples/custom_backend.py) on a real local shell.

### Not tested

- An SSH host on another physical machine, over a real network.
- Port forwards, reverse forwards, SSHFS mounts, and file copies of screen sessions.
- An OpenSSH server older than 9.6.
- macOS outside the hosted runners of GitHub, such as on a personal Mac.
- Docker sessions with Docker Desktop, or with macOS on arm64.
- SSHFS mounts of the directories of a macOS caller onto Linux. The tests on macOS mount from macOS
  onto macOS.
- SSHFS mounts with macFUSE, or on macOS with an Intel processor.
- Versions of macOS older than 15.

### Continuous integration

The workflows in [`.github/workflows/`](../.github/workflows/) run the unit suite on Python 3.11 to
3.14 on Linux, and on Python 3.14 on macOS. They run the integration tests on Python 3.12:
all of them on Linux, and those that need neither Docker nor screen on macOS. In these tests, the
runner is also the remote host.

## Related pages

- [Configuration](configuration.md): set the path of each program.
- [Transports](transports.md): use Diavlos over SSH.
- [SSHFS mounts](sshfs-mounts.md): what mounts need on each host.
- [Integration testing](integration-testing.md): run the test suites.
