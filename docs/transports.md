<!-- SPDX-License-Identifier: Apache-2.0 -->

# Transports

A transport runs the commands and copies the files of a session. This page describes the local
transport, the SSH transport, and the parts of your ssh_config that Diavlos applies.

The snippets on this page run in a coroutine.

## Local transport

`LocalTransport()` runs commands in a local shell and copies files on the caller. It takes no
parameters. Use it for sessions on the machine that runs Diavlos.

## SSH usage

```python
from diavlos import Diavlos, SessionFactory, SessionType
from diavlos.transport import SSHTransport

host = "user@example.com"
diavlos = Diavlos(SSHTransport(host), SessionFactory())
session = await diavlos.create_session(
    SessionType.TMUX,
    session_name="diavlos-remote",
    workspace="/tmp",
)
```

A `Diavlos` manages the sessions of one host, and the record of each session names it. The default
is the host of the `SSHTransport`. With a transport class of your own, pass `host`. Diavlos refuses
a session that was recorded on another host with `SessionHostError`, because through the wrong host
a running session looks vanished. For several hosts, use one `Diavlos` for each. They can share a
registry.

SSH and SCP use the system clients. Before you run Diavlos non-interactively, configure the host
keys and key-based or agent-based authentication.

### SSHTransport parameters

All parameters except `host` are keyword-only.

| Parameter | Default | Meaning |
|---|---|---|
| `host` | required | SSH host, such as `user@host`. See [Hosts, paths, and commands](#hosts-paths-and-commands). |
| `batch_mode` | `False` | If `True`, non-interactive calls disable prompts and standard input. They run in a session of their own, so Ctrl-C at a terminal reaches them only as a [cancellation](concurrency.md#cancellation). |
| `connect_timeout` | `None` | Connection timeout in seconds for non-interactive calls. `None` leaves the limit to ssh. |
| `timeout` | `None` | Time limit in seconds for each non-interactive command or transfer. If you set it, it also replaces `cleanup_timeout`. |
| `cleanup_timeout` | `60` | Time limit in seconds for each command that releases something, plus the `stop_timeout` of the session. `None` removes the limit. See [Releases and removals](concurrency.md#releases-and-removals). |
| `multiplex` | `True` | If `True`, calls use [shared connections](#shared-connections). |
| `address_family` | `None` | `"inet"` connects over IPv4 only, `"inet6"` over IPv6 only. `None` leaves the choice to your ssh_config. See [Address family](#address-family). |

### Hosts, paths, and commands

- **Host**: A host raises `ValueError` if it is empty, starts with `-`, or contains `/`,
  whitespace, or a control character. An IPv6 host such as `2001:db8::5` works without brackets.
- **Remote path**: Transfers use `scp -s`, the SFTP protocol, so a remote path is taken
  literally. It reaches no remote shell, and no wildcard in it is expanded.
- **Home directory**: A remote path that is empty or starts with `~` raises `ValueError`. Write a
  path relative to the home directory without the `~/`. Write a file named `~x` as `./~x`.
- **Local path**: A local path is also taken literally. `report:v2.txt` and `-a` name local
  files, not a host or an option.
- **Command**: A command that starts with `-` reaches the remote shell, not the option parser of
  ssh.

### Address family

ssh tries the addresses of a host in turn. If a host has an IPv6 address that does not answer, each
new connection waits for a timeout before it uses IPv4. To skip the wait, choose the family:

```python
transport = SSHTransport("user@example.com", address_family="inet")
```

This applies to commands, transfers, and interactive attaches. [Forwards](forwards.md) and
`diavlos-cli` do not use the parameter. For them, set the family in your ssh_config, which also
covers all other calls of `ssh` and `scp`:

```text
Host example.com
    AddressFamily inet
```

The connection of the Docker SDK does not use `ssh`, and ignores both settings.

## Failed commands

If a command fails, `run()` and `interactive()` raise `TransportError`. Its `exit_code` is the exit
code of the command, or `None` if none is known, for example because the connection failed or a time
limit expired. The `ssh` client also exits with 255 for its own failures, so over SSH a command that
exits with 255 has an `exit_code` of `None` too.

## Shared connections

`SSHTransport` shares one master connection across all commands and transfers. It shares a second
master across interactive attaches. Only the first call of each kind pays for the TCP and
authentication handshake.

Each master stays open for 60 seconds after its last call, or until `close()`. Every transport has
this method, and for one that keeps nothing open, such as `LocalTransport`, it does nothing.
After `close()`:

- An idle master ends at once.
- A master that another process or task is using ends when that call does.
- The transport stays usable, and the port forwards of a session stay open.

Transports with a different `address_family` do not share a master, because a call that joins a
master uses the connection of that master.

`close()` cannot find a master if a `Match` block in your ssh_config sets the host name, port,
user, or jump host by remote command or session type. That master ends after its 60 seconds.

Control sockets are in a directory that only the user can access. It is under `XDG_RUNTIME_DIR`, or
under the system temporary directory if that variable is unset or not an absolute path. If the path
of the temporary directory is too long for a socket, as on macOS, it is under `/tmp`. A path in
`XDG_RUNTIME_DIR` is always used, so keep it short, and without `%` and spaces. If no such private
directory is available, the transport turns multiplexing off. A host can delete the directory from
`/tmp`, so Diavlos checks it before each use, and makes it again if it is gone.

To opt out, pass `SSHTransport(host, multiplex=False)`. Commands and transfers then also ignore a
`ControlMaster` and `ControlPath` that your ssh_config sets. Interactive attaches ignore them only
if you set `address_family`.

## SSH configuration

### Commands and transfers

`run()`, `push()`, and `pull()` forward nothing that your ssh_config sets for the host. Every
tmux, screen, and dtach command and every Docker file copy goes through them. They pass these options:

| Option | Effect |
|---|---|
| `ClearAllForwardings=yes` | Commands never get the port forwards that you configured. |
| `ForwardAgent=no` | Commands never get your agent. |
| `ForwardX11=no` | Commands never get your X11 display. |
| `PermitLocalCommand=no` | No `LocalCommand` runs. |
| `RemoteCommand=none` | A `RemoteCommand` that you configured does not run. `ssh` would refuse every other command next to it. |
| `RequestTTY=no` | The host allocates no terminal, which would mix standard error into the output. |
| `ServerAliveInterval=15`, `ServerAliveCountMax=3` | A call fails about a minute after its connection died. These values replace those of your ssh_config. |

A Docker session runs its commands through the SSH connection of the Docker SDK instead.

### Interactive attaches

> **Caution:** If your ssh_config forwards your agent to the host, the remote user and root can sign
> with your keys for as long as the interactive master is open.

`interactive()` uses your ssh_config, including `ForwardAgent`, because you drive it. For this reason,
it has a master of its own. Only a `RemoteCommand` is ignored, because `ssh` refuses it next to the
command that attaches.

A forwarded agent and the port forwards that your ssh_config sets stay open as long as that master.
It runs during the attach and for 60 seconds after the attach ends. `close()` ends an idle master at
once. But while any connection through one of those port forwards is open, the master keeps the
agent and every forward open. A second `close()` does not reach that master.

## Related pages

- [Forwards](forwards.md): port forwards that a session owns.
- [Concurrency](concurrency.md): what a cancellation does to a command or a copy.
- [Configuration](configuration.md#executables): the paths of the `ssh` and `scp` programs.
- [Sessions](sessions.md#copying-files): file copies.
- [Security policy](../SECURITY.md#threat-model): the threat model.
