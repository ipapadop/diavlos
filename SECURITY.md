<!-- SPDX-License-Identifier: Apache-2.0 -->

# Security policy

This page explains how to report a vulnerability in Diavlos, what Diavlos trusts, and which limits
are known.

## Supported versions

The current version is 0.2.0. Only the latest version gets security fixes.

## Reporting a vulnerability

Do not open a public issue. Report vulnerabilities privately through [GitHub Security
Advisories](https://github.com/ipapadop/diavlos/security/advisories/new). Include the Diavlos
version, the session type and transport, and the steps to reproduce.

## Threat model

Diavlos runs shell commands on local and remote hosts by design. It trusts its caller:

- Diavlos executes the commands passed to `run_cmd()` and `exec_cmd()` as given, with the
  permissions of the user that runs them.
- Host names, paths, session names, image names, and manifest contents must not come from untrusted
  users. Diavlos quotes them where it renders commands, but it does not decide whether a caller may
  use them.
- `SSHTransport` uses the system `ssh` and `scp` clients and their configuration, including host key
  checking. Diavlos does not handle passwords or keys.
- The registry is held in memory by default. An application that saves it owns the file and its
  permissions. `FileSessionRegistry` makes its file readable only by the owner.
  See [Persistence](docs/registry.md#persistence).

A vulnerability is a way for input that respects these rules to do something that the caller did not
ask for. Examples are to run commands, to read or write files, and to open network access.

### Known limits

The caller is trusted. What runs inside a session is not trusted. A session can run code that the
caller does not control, such as an agent. That code can write files, listen on ports, and use every
credential that the session user can read. The following limits are known. They are not
vulnerabilities.

#### A pull from a terminal session follows symlinks

A tmux, screen, or dtach session can put a symlink where the caller expects a file. The caller then
receives any file of the session host that the transport user can read. A Docker session refuses a
symlink that leads out of the copy. See [Copying files](docs/sessions.md#copying-files).

#### A read-only mount does not restrict the mount key

The session host mounts with an SSH key. Unless the caller restricts that key, it gives every
process of the session user a shell on the caller account. The commands of a tmux, screen, or dtach
session are such processes. See [Restricting the mount
key](docs/sshfs-mounts.md#restricting-the-mount-key).

#### A session can forge its own results

Code that runs as the session user can change the files and the shell that report an exit code or
output. It can therefore report success for a command that failed or never ran. If you do not trust
that code, do not rely on a result from its session. Check the result from outside the session.

#### A session can make a call wait or return much output

A call to a session ends when the session answers, and its output has no size limit. Code that runs
as the session user can delay the answer, for example if it changes the programs of a container.
Diavlos ignores a job whose files were replaced, but code can still replace a file between the check
and its use. If you do not trust that code, limit each call with `asyncio.timeout()`.

#### Forwards accept every connection that reaches them

Diavlos adds no authentication to a forward or a reverse forward. These users and containers can
reach them:

| Session | Forward | Reverse forward |
|---|---|---|
| Every session | Every local user of the caller | Every local user of the session host |
| Docker session, in addition | Every local user of the Docker host | Every local user of the Docker host, and every container on that host |

A reverse forward of a Docker session listens on an address of the Docker host. A machine on the same
network can possibly reach that address too, because Linux by default accepts packets for any of its
addresses on every interface. To prevent this, let the firewall accept the port only from the Docker
networks.

See [Port forwards](docs/forwards.md#port-forwards) and [Reverse
forwards](docs/forwards.md#reverse-forwards).

#### A forward does not authenticate its target

A forward leads to an address and a port, not to a specific program. If the service in the session
stops, another user of that host can listen on its port. If a container stops, another container can
get its address. Use a protocol that authenticates the server, such as TLS, before you send
credentials through a forward.

#### Command text is not secret

Exceptions that report a command include its text, and so does the traceback of a command that
failed. An application may log them, though Diavlos does not. Other users of a host can also see
command text in process arguments. See [Secrets in commands](docs/sessions.md#secrets-in-commands).

#### A session root that vanishes can be taken

A session keeps its working files in the [session root](docs/architecture.md#session-root),
by default `/tmp/diavlos-session-<handle>`. Diavlos makes it with mode 0700 at creation, before
anything on the session host names the handle.

The root can be removed while the session runs, for example when `/tmp` is cleaned. Another local
user who knows the handle can then create the root first. `ps` shows the handle once the session
runs.

Diavlos refuses such a root. `exec_cmd()`, copies, and new mounts fail and do not write into it.
Termination leaves it alone. To prevent this, keep the session root in a [directory that only you can
write to](docs/sessions.md#directory-of-the-session-root). Diavlos checks the owner and
the mode of that directory, but not the directories above it.

It does not check access control lists. On macOS, a list can let other users add, rename, or delete
entries of a directory although its mode does not show it. They could then replace the root. Before
you choose a directory there, look at its list with `ls -lde`.

#### Another local user can block forwards of the caller

If `XDG_RUNTIME_DIR` is not set, SSH control sockets are in `diavlos-ssh-<user ID>` below the
temporary directory, or below `/tmp` if its path is too long, as on a Mac. Another local user of the caller can make that
directory first. Diavlos does not use such a directory. It then cannot open forwards and reverse
forwards to a remote session, and opens an SSH connection for each command. No other user can use a
connection of yours. To prevent this, set `XDG_RUNTIME_DIR` to a directory that only you can access,
with a short path.

#### A tmux tag does not prove who set it

A tmux session carries its handle in the user option `@diavlos-handle`. Diavlos acts only on a
session with the recorded name and that tag. The tag proves that Diavlos created a session, but not
who set the tag:

- Any process of the session user can set `@diavlos-handle`.
- tmux reads a server, window, or pane option of that name before the option of the session. It
  reads a global session option when the session has none.

`terminate_unrecorded_session()` and `diavlos-cli terminate --unrecorded` have no recorded name to
compare. They act on the one tmux session or container with the handle that the caller gives, and
refuse if several have it. They delete a session root only if it belongs to the session user. See [Lost
registry](docs/registry.md#lost-registry).

#### A mount tag does not prove who made a mount

Diavlos gives each mount a random source name, `diavlos-<32 hex digits>`. It unmounts a recorded
mount, or reports it healthy, only while the mount at its path still has that name. The name proves
only which mount Diavlos made. Two risks follow:

- **A copied name.** The name is in the mount table of the session host, which every local user can
  read. After the mount of the session vanishes, a process that can mount at the same path can mount
  there under that name. Releasing the record then unmounts that mount. fusermount still refuses to
  unmount the mount of another user.
- **A mount between the check and the unmount.** The check and the unmount are two programs in one
  shell command. A mount placed at the path between them is unmounted instead. fusermount unmounts
  only a FUSE mount of the session user. On a Mac, `umount` has no such limit: it unmounts any mount
  that the session user can unmount, and for root that is every mount.

The risk depends on the mount point:

| Mount | At risk | Reason |
|---|---|---|
| Staged mount of a Docker session | No | Its point, `<session root>/mounts/<tag>`, is named by its own tag, so no other mount is ever made there. Only the session user can create anything in the session root. |
| tmux, screen, or dtach mount | Yes | The caller chooses its target. |
| Late mount of a Docker session | Yes | Its point is `<session root>/mounts/late/<target name>`. The container sees the mount by that name, and a later mount at the same target reuses the point. Only a process of the session user can place a mount there. The container cannot, because it sees the directory that holds the point read-only, unless its options let it mount file systems, as `privileged` does. |

See [Mount identity](docs/sshfs-mounts.md#mount-identity).

#### Every user of a Mac can read an SSHFS mount there

FUSE-T serves a mount on macOS over NFS on the loopback and does not check the user. Every local
user of the Mac can read the files of the caller through the mount, and write to them if it is
read-write. This includes files that only their owner can read. Diavlos refuses such a mount unless
the configuration accepts it with `allow_other`. See [macOS session
hosts](docs/sshfs-mounts.md#macos-session-hosts).

#### An interactive attach applies the caller's ssh_config

Commands and transfers forward nothing that the ssh_config of the caller sets. `interactive()` uses
that ssh_config, except for a `RemoteCommand`, on a master of its own. As a result, its
agent, X11, and port forwarding open, and its `LocalCommand` runs.

A forwarded agent lets root and the session user on the session host sign with the keys of the
caller. The agent and the port forwards stay open for as long as that master runs: during the attach
and for 60 seconds after it ends. A connection through one of those port forwards keeps the master
alive for as long as the connection lasts.

`SSHTransport.close()` ends an idle master at once, but not a master with such a connection. See
[SSH configuration](docs/transports.md#ssh-configuration).
