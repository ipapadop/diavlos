<!-- SPDX-License-Identifier: Apache-2.0 -->

# Forwards

A forward makes a port of a session reachable on the caller. A reverse forward makes a port of the
caller reachable from inside a session. This page describes how to use both, and who can connect to
them.

The snippets on this page run in a coroutine. They use this `diavlos`:

```python
from diavlos import Diavlos, SessionFactory
from diavlos.transport import SSHTransport

host = "user@example.com"
diavlos = Diavlos(SSHTransport(host), SessionFactory())
```

## Port forwards

> **Caution:** Forward only services that authenticate their clients, unless you trust every local
> user of the machines below. Diavlos adds no authentication.
>
> - A forward listens on the loopback of the caller, so every local user of the caller can connect.
> - A Docker session also publishes each declared forward on the loopback of the Docker host, so
>   every local user of that host can connect.

Declare a forward when you create the session:

```python
from diavlos import ForwardSpec, SessionType

session = await diavlos.create_session(
    SessionType.TMUX,
    name="dev",
    workspace="/srv/app",
    forwards=[ForwardSpec(session_port=8000)],
)
print(session.forwards[0].caller_port)  # A free port, unless caller_port= names one.
```

The fields of a `ForwardSpec` are keyword-only:

| Field | Default | Meaning |
|---|---|---|
| `session_port` | required | The port to reach in the session. |
| `caller_port` | `None` | The port on the caller. `None` takes a free port, or `session_port` for a [session on the caller](#sessions-on-the-caller) without a container. |
| `target_host` | `127.0.0.1` | The address of the port, as the session host reaches it. Not for Docker sessions. |

[`examples/forward.py`](../examples/forward.py) serves HTTP from a tmux session and
sends several requests through one forward at once.

### Adding and removing forwards later

A running session can also open and close forwards. Diavlos records each one before it starts, as it
does a declared forward, and releases it with the session:

```python
forward = (await session.add_forwards([ForwardSpec(session_port=9000)]))[0]
...
await session.remove_forward(forward.caller_port)
```

All objects built for one session, such as one from each `get_session()` call, share a lock on the
resources of the session. They read these resources from the record. Changes made through different
objects in one process therefore do not overwrite each other. This lock does not cover separate
processes that share serialized registry data.

Mounts work the same way, with `add_mounts()` and `remove_mount()`. See
[Adding and removing mounts later](sshfs-mounts.md#adding-and-removing-mounts-later).

### Sessions on the caller

A session on the caller already reaches its own ports, so its forwards resolve to the port itself
and own no tunnel. A local tmux, screen, or dtach session therefore rejects a forward with another
`caller_port` or another `target_host`.

### Docker sessions

A Docker forward reaches a port of the container itself, so it rejects a `target_host`. The rest
depends on where the container runs:

| | Remote Docker session | Local Docker session |
|---|---|---|
| Declared forward | Docker publishes the port on a host port that it chooses, because Diavlos checked the local port only on the caller. The forward tunnels to that host port. | Docker publishes the port at creation. There is no tunnel. |
| Forward added later | A running container cannot publish another port, so the forward tunnels to the network address of the container. If Docker runs containers in a virtual machine, as on macOS, its host cannot reach that address, and the addition raises `ForwardSetupError`. | Not possible. Declare every forward at creation. |
| Release | With the session, or with `remove_forward()`. | Only with the session. |

A restarted container can come back at a new address or host port. When Diavlos rebuilds a remote
Docker session, it moves any tunnel whose target changed.

### Tunnels, rebuilds, and release

Each forward that needs a tunnel is an SSH master of its own. The record names its control socket,
so a later process can check or close it, and no process ID can go stale. The master opens none of
the port forwards, agent forwarding, X11 forwarding, or `LocalCommand` that your ssh_config sets for
the host. It carries only the forward that Diavlos adds through its control socket.

A forward holds no state, so a session rebuilt from the registry restarts each forward whose tunnel
is gone. If one cannot be restarted, for example because another program uses its local port, the
session is rebuilt without it. Diavlos logs a warning, and the `state` of that forward is no longer
`owned`, unless its tunnel still runs. The next rebuild tries again. `remove_forward()` or
`remove_reverse_forward()` drops it. To get the error, call `restore_forwards()` or
`restore_reverse_forwards()`. Both try every forward before they raise `ForwardSetupError`.

Each `ssh` command that opens, checks, or closes a tunnel is stopped after 60 seconds. The limits of
the `SSHTransport` do not apply to it. A `ConnectTimeout` in your ssh_config does. An open tunnel has
no time limit.

Mounts differ: Diavlos restores a mount only after its target passes safety checks, and it
reports a declared Docker mount instead of making it again. See [SSHFS mounts](sshfs-mounts.md).

A control socket can vanish while its tunnel is open. A logout can remove `XDG_RUNTIME_DIR`, and a
cleanup of old files in `/tmp` does not recognize that `ssh` uses the socket. Diavlos then finds the
`ssh` process by the socket path in its arguments and ends it, both to release the forward and to
restore it. If the directory of the socket cannot be made again as a private one, a restore leaves
the tunnel open and recorded. Otherwise the restore closes the tunnel before it connects again. If
`ssh` then cannot connect, for example because the SSH agent is gone, the forward stops working.
Diavlos reports the failure and keeps the record, so a later `restore_forwards()` can restore it.
On a system other than Linux and macOS, Diavlos cannot find the process. It logs a warning, and you
must check for such a process yourself.

Diavlos releases forwards with the session. It reports a failure to close one in the same way as a
failure to release a mount, and keeps the record for a retry.

## Reverse forwards

> **Caution:** Reverse-forward only a service that authenticates its clients. Diavlos adds no
> authentication.
>
> - For a tmux, screen, or dtach session, a reverse forward listens on the loopback of the session
>   host, so every local user of that host can connect. A service without authentication is
>   acceptable only if you trust every user there.
> - For a Docker session, it listens on the gateway of the container. The gateway is an address of
>   the Docker host, not of the container, and by default Docker does not filter traffic from
>   containers to their host. Every container on that host, on any network, and every local user of
>   the host can connect. If the service does not authenticate its clients, give such sessions a
>   Docker host of their own. If Docker runs containers in a virtual machine, as on macOS, the
>   reverse forward listens on the loopback of the Docker host. The same containers and users can
>   connect.

In this example, an agent in the session reports to a message broker on the caller:

```python
from diavlos import ReverseForwardSpec, SessionType

session = await diavlos.create_session(
    SessionType.TMUX,
    name="agent",
    workspace="/srv/app",
    reverse_forwards=[ReverseForwardSpec(caller_port=1883)],
)
broker = session.reverse_forwards[0]
print(broker.session_host, broker.session_port)  # For example, 127.0.0.1 40621.
```

The fields of a `ReverseForwardSpec` are keyword-only:

| Field | Default | Meaning |
|---|---|---|
| `caller_port` | required | The port of the caller to reach. |
| `session_port` | `None` | The port that the session connects to. `None` lets the session host choose one. |
| `target_host` | `127.0.0.1` | The address of the port, as the caller reaches it. |

If you do not set `session_port`, the session host chooses a free port. Several sessions on one host
can then each reach the same service of the caller. To ask for a specific port, set `session_port=`.

Each reverse forward is an SSH master of its own. Diavlos records and releases it like a forward. A
rebuilt session restarts a dead one on the port that it recorded, so a program that was told to
connect there keeps working.

[`examples/reverse_forward.py`](../examples/reverse_forward.py) connects from a tmux
session to a service on the caller.

To change the reverse forwards while the session runs, use `add_reverse_forwards()` and
`remove_reverse_forward(caller_port)`.

A tmux, screen, or dtach session on the caller already reaches the ports of the caller, so its
reverse forwards own no tunnel. Their `session_port` can only be the `caller_port`. A local Docker
session takes no reverse forwards, because no SSH connection would carry them.

### Reverse forwards of a remote Docker session

A container has a loopback of its own, so a reverse forward of a remote Docker session listens on
the gateway of the container. `session_host` names that address.

Docker can run containers in a virtual machine, as it does on macOS, and sshd cannot listen on their
gateway then. The reverse forward listens on the loopback of the Docker host, and `session_host` is
`host.docker.internal`, the name by which a container reaches it. The default configuration of sshd
works there, and Diavlos refuses a listener on every interface, as `GatewayPorts yes` makes.

> **Caution:** `GatewayPorts clientspecified` lets every user of that sshd choose where a reverse
> forward listens. Set it in a `Match User` block for the user of the transport only.

Without a virtual machine, as is usual on Linux, the Docker host needs this configuration:

1. In the sshd configuration, set `GatewayPorts clientspecified` for the user of the transport.
2. If the Docker host has a firewall, let the container reach the port.

With another `GatewayPorts` value, sshd ignores the address that it is asked for and still reports
success:

| `GatewayPorts` | sshd listens on | Result |
|---|---|---|
| `no` | loopback | The container cannot reach the port. |
| `yes` | every interface | The whole network of the Docker host could reach the port of the caller. |
| `clientspecified` | the gateway | The container can reach the port. |

Diavlos therefore checks the listeners of the Docker host with `ss`, or with `netstat` on a host
without `ss`. It fails a reverse forward that listens anywhere but the gateway, or the loopback if
there is a virtual machine, with a message that names the setting it needs.

## Errors

| Exception | Raised when |
|---|---|
| `ForwardConfigurationError` | A forward is invalid, two forwards ask for the same port, the session cannot take the forward, or no forward has the port to remove. |
| `ForwardSetupError` | A forward cannot be opened or restored. |
| `ForwardCleanupError` | `remove_forward()` or `remove_reverse_forward()` cannot close the tunnel. The forward stays recorded. |

If a declared forward cannot be opened after the session is recorded, creation raises
`SessionSetupError`. All of them derive from `DiavlosError`.

## Related pages

- [Transports](transports.md): SSH connections and the use of your ssh_config.
- [SSHFS mounts](sshfs-mounts.md): directories of the caller in a session.
- [Registry](registry.md#reconciliation): health checks and recovery.
- [Concurrency](concurrency.md#cancellation): a cancelled addition or removal of a forward.
- [Security policy](../SECURITY.md#known-limits): known limits.
