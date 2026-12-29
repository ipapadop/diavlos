<!-- SPDX-License-Identifier: Apache-2.0 -->

# Requirements

This page lists the platforms that Diavlos supports, the programs that each feature needs, and the
versions that the tests ran with.

## Supported platforms

Diavlos requires Python 3.11 or newer and runs on Linux. macOS is untested. Windows is not
supported, because the transports and sessions run POSIX tools such as `ssh`, `tmux`, and `dtach`.

## Required programs

Diavlos runs the programs in this table but does not install them. The program and the service of
the backend that you select must be available before you create a session. A host needs only the
programs of the features that use it.

| Feature | Caller | Session host |
|---|---|---|
| `SSHTransport`, port forwards | OpenSSH client 8.7 or later (`ssh`, `scp`). Linux `/proc`, to close a forward [whose control socket is gone](forwards.md#tunnels-rebuilds-and-release) | `sshd` with the SFTP subsystem |
| Jobs | | `base64`, `find`, and Linux `/proc`. For a Docker session, these and `/bin/sh` in the image, and a writable `/tmp` in the container |
| tmux sessions | | `tmux` 2.1 or later, `base64`, `pgrep`, `pkill`, `timeout`, and Linux `/proc` |
| dtach sessions | | `dtach`, `/bin/bash` unless you pass another `shell`, `base64`, `pgrep`, `pkill`, `timeout` of GNU coreutils, and Linux `/proc` |
| Docker sessions | For a remote host, the `docker-ssh` extra | A Docker daemon that the caller can reach. File copies and `interactive_shell()` also need the `docker` CLI |
| Reverse forwards into Docker sessions | | `ss`, and `GatewayPorts clientspecified` in the configuration of `sshd` |
| SSHFS mounts | See [SSHFS mounts](sshfs-mounts.md) | See [SSHFS mounts](sshfs-mounts.md) |

If a program is not on `PATH`, set its path as [Executables](configuration.md#executables)
describes.

### Remote Docker hosts

For a remote Docker session, the Docker SDK connects to `ssh://<host>`. This connection needs
`paramiko`, which the `docker-ssh` extra installs:

```shell
python -m pip install "diavlos[docker-ssh]"
```

## What has been tested

Except where a result names another system, the results in this section are from one machine. A
version that is not in the tables can work, but no test ran with it.

### Test suites

- The unit suite passed on Linux with Python 3.11.15, 3.12.14, 3.13.15, and 3.14.4.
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
| Interrupts | tmux and dtach sessions, each local and over SSH |
| Jobs | tmux, dtach, and Docker sessions, each local; tmux and Docker sessions over SSH |
| File copies | Local and SSH transports; tmux and Docker sessions |
| Rebuild from a registry | tmux, dtach, and Docker sessions |
| Port forwards | tmux sessions over SSH; Docker sessions, local and over SSH |
| Reverse forwards | tmux sessions over SSH; Docker sessions over SSH |
| SSHFS mounts declared at creation | tmux, dtach, and Docker sessions |
| SSHFS mounts added later | tmux and Docker sessions |
| `diavlos-cli`: sessions, commands, and jobs | Local tmux sessions |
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
- An OpenSSH server older than 9.6.
- macOS.

### Continuous integration

The workflows in [`.github/workflows/`](../.github/workflows/) run the unit suite on Python 3.11 to
3.14. They run the integration tests, with SSH and SSHFS, on Python 3.12. In these tests, the runner
is also the remote host.

## Related pages

- [Configuration](configuration.md): set the path of each program.
- [Transports](transports.md): use Diavlos over SSH.
- [SSHFS mounts](sshfs-mounts.md): what mounts need on each host.
- [Integration testing](integration-testing.md): run the test suites.
