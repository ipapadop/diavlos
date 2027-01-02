<!-- SPDX-License-Identifier: Apache-2.0 -->

# SSHFS mounts

A session can mount directories of the **caller**, the machine that runs Diavlos, on the **session
host**. This is reverse SSHFS: the remote host mounts the local directory. This page describes how to
configure, add, remove, secure, and recover these mounts.

The session owns its mounts:

- Diavlos makes the mounts declared at creation before the runtime starts.
- You can add more mounts while the session runs.
- Termination releases all of them.

A tmux, screen, or dtach session sees its mounts directly on the session host. For a Docker session,
Diavlos makes the mounts on the session host and binds those paths into the container. See [Docker
sessions](#docker-sessions).

## Reverse topology

Diavlos controls the session host through its transport. The session host then mounts the directory
of the caller over SSH:

```text
caller  --- ssh/transport --->  session host
        <-- sshfs connection --
```

The session host must therefore be able to connect to the caller over SSH without interaction. The
transport connects in the opposite direction, so a transport that works does not prove that this
connection works.

## Requirements

The **session host** needs:

- Linux, with FUSE available to the session user, or macOS with FUSE-T. See
  [macOS session hosts](#macos-session-hosts).
- `sshfs`, `stat`, `timeout`, `findmnt`, and `fusermount3` or `fusermount` on `PATH`. On macOS,
  Diavlos has replacements for the last three. On any host, `/usr/bin/perl` can replace `timeout`.
- Permission to mount, and write access to the target directories.
- An SSH key for the caller, and a `known_hosts` entry for the caller. See
  [Host keys](#host-keys).

The **caller** needs an SSH server that the session host can reach and that exports the source
directories.

Diavlos installs nothing. It checks the programs of the session host before it mounts, and raises
`MountSetupError` with the name of a missing program. It does not check keys in advance. A missing
or untrusted key makes the mount fail with `MountSetupError`, and the chained `TransportError` holds
the ssh error. During session creation, Diavlos raises `SessionSetupError`, and the
`MountSetupError` is its cause.

### Host keys

Mounts use these ssh options, which the ssh_config of the session host cannot override:

| Option | Effect |
| --- | --- |
| `BatchMode=yes` | An operation that prompts fails and does not hang. |
| `StrictHostKeyChecking=yes`, `NoHostAuthenticationForLocalhost=no`, `VerifyHostKeyDNS=no` | An unknown or changed host key of the caller makes the mount fail. |

Add the host key of the caller to the `known_hosts` file of the session host user. If you configure
`known_hosts_file`, add the key to that file instead.

A `KnownHostsCommand` or `HostKeyAlias` in the ssh_config of the session host still applies. Keep
both out of the configuration that applies to the caller.

### macOS session hosts

On macOS, install `sshfs` from [FUSE-T](https://www.fuse-t.org/), which needs no kernel extension.
With the full names, Homebrew [trusts](https://docs.brew.sh/Tap-Trust) only these two casks of the
tap:

```shell
brew install --cask macos-fuse-t/cask/fuse-t macos-fuse-t/cask/fuse-t-sshfs
```

It installs `/usr/local/bin/sshfs`. If that directory is not on the `PATH` of a command over SSH,
see [macOS session hosts](requirements.md#macos-session-hosts) for how to extend it.

> **Caution:** Every local user of the Mac can read the files of the caller through a FUSE-T mount,
> and write to them if the mount is read-write. This includes files that only their owner can read.
> FUSE-T serves the mount over NFS on the loopback of the Mac and does not check the user. A private
> parent directory hides the mount point, but not that server.

Diavlos therefore mounts onto a host without `fusermount` only if the configuration accepts this with
`allow_other`. Without it, the mount fails with `MountSetupError`. This also applies to macFUSE,
because Diavlos cannot tell from `sshfs` whether FUSE-T serves its mounts:

```python
config = SSHFSConfig(source_host="developer@caller.example", options=("allow_other",))
```

These differences also apply:

- Docker sessions cannot have mounts if Docker runs containers in a virtual machine, as it does on
  macOS. The virtual machine does not see the mounts of its host. Creation fails with
  `SessionSetupError`.
- `sshfs` does not exit if it cannot connect or the source does not exist. Diavlos stops it after 30
  seconds. To change that limit, set `SSHFSProvider.connect_timeout_seconds`. The error does not
  say why ssh failed.
- macOS caches the attributes of a mount for up to a minute, so a connection that hangs can be
  reported as healthy for that time.

## Usage

The snippets on this page run in a coroutine. Later snippets use the names that this one imports and
defines, and a `session` that still runs:

```python
from diavlos import (
    Diavlos,
    MountAccess,
    MountSpec,
    SessionFactory,
    SessionType,
    SSHFSConfig,
    terminating,
)
from diavlos.transport import SSHTransport

host = "user@session-host.example"
diavlos = Diavlos(SSHTransport(host), SessionFactory())

mounts = [MountSpec("/srv/source", "/workspace/source")]
config = SSHFSConfig(
    source_host="developer@caller.example",
    identity_file="/etc/diavlos/keys/caller",
    known_hosts_file="/etc/diavlos/ssh_known_hosts",
)

session = await diavlos.create_session(
    SessionType.TMUX,
    name="diavlos-mounted",
    workspace="/workspace",
    mounts=mounts,
    mount_config=config,
)
async with terminating(session):
    print((await session.run("ls /workspace/source")).stdout)
```

The end of the block calls `session.terminate()`, which unmounts every mount that the session made. It
removes only the directories that Diavlos made.

`diavlos.get_session(handle_id)` rebuilds the session and checks each mount. For tmux, screen, and
dtach sessions, it restores each missing mount. It cannot repair the declared mounts of a container.
See [Limits of declared mounts](#limits-of-declared-mounts).

### MountSpec

| Field | Meaning |
| --- | --- |
| `source_path` | Absolute path on the caller. |
| `target_path` | Absolute path where the session sees the mount: on the session host, or in the container for a Docker session. |
| `access` | `MountAccess.READ_ONLY` (the default) or `MountAccess.READ_WRITE`. |

**Caution: The access mode limits the mount, not the key.** The session host enforces the read-only
mode and `source_path` in its FUSE mount. But the key that it authenticates with, which is
`identity_file` or its default key, logs in as the caller account. Every process of the session host
user can use that key, including the commands of a tmux, screen, or dtach session. An unrestricted
key opens a shell or an SFTP session with the full access of the account. Restrict the key as
described in [Restricting the mount key](#restricting-the-mount-key), and prefer the read-only
default.

### Mount targets

A target must be absent, or be an existing empty directory. Diavlos never mounts over a path that
holds files, and never follows a symbolic link to a target. The targets of one session must not be
duplicates of each other or nest in each other.

Diavlos releases or restores a recorded mount only at the path that it resolved for the mount. This
path is the target or, for a Docker session, the path in the staging directory. A record that names
any other path raises `MountConfigurationError` before a command uses that path.

Release uses only the recorded path and the tag of the mount (see
[Mount identity](#mount-identity)). It never reads the recorded SSHFS configuration, so a mount
whose recorded configuration is missing or invalid can still be released. To restore or add a mount,
the configuration must be valid.

## Adding and removing mounts later

A running tmux, screen, or dtach session can add and remove mounts, and you do not have to create
the session again. For Docker, see [Mounting into a running
container](#mounting-into-a-running-container).

```python
await session.add_mounts([MountSpec("/srv/data", "/workspace/data")], config)
await session.remove_mount("/workspace/data")
```

Only the first mount of a session needs `mount_config`. After that, the session makes every mount
with the configuration that it recorded. While the session has mounts, a different configuration
raises `MountConfigurationError`.

An added mount obeys the same rules as a declared mount. Diavlos records each step before it does
the step. If an addition fails, Diavlos unmounts only what that call mounted. `session.mounts` lists
the mounts that the session owns.

### Interrupted additions

The record shows how far an interrupted addition got. The next rebuild of the session uses it:

| Interrupted | Recorded as | Effect of a rebuild |
| --- | --- | --- |
| Before it mounted anything | Planned | Drops the records of these mounts and does not touch their targets. |
| While it made a mount | Acquiring | Keeps the mount if it is healthy. Otherwise, releases it and drops its record. |

An `sshfs` process can continue to connect on the session host after the call that started it was
abandoned. Diavlos finds this process by the tag in its arguments and stops it first, so that it
cannot make the mount later. Diavlos never stops the `sshfs` process of a finished mount in this
way.

## Mount identity

Diavlos names each mount that it makes, because a target outlives its mount. After a restart of the
session host or a manual `umount`, the record of a tmux, screen, or dtach session still names the
target. A newer session or the user can then mount something else there.

Before each mount, Diavlos records a random tag, `diavlos-<32 hex digits>`, and passes it to sshfs
as `-o fsname=<tag>`, and on a host without `fusermount` also as `-o volname=<tag>`. The mount table of the session host
then shows the tag as the source of the mount, in place of `user@host:path`. A later process reads
the source with `findmnt -o SOURCE --mountpoint <path>`, or without `findmnt` with a system call of
macOS.

The tag is recorded before the mount exists, so a crash between the mount and the next record leaves
no unnamed mount. The mount ID of the kernel cannot identify a mount. Linux gives a new mount the
lowest free ID, so a mount made after another one was unmounted often gets the same ID.

Every local user can read the mount table. The tag therefore shows which mount Diavlos made, not who
made a mount. See [SECURITY.md](../SECURITY.md#known-limits).

### Release and the tag

Release unmounts a path only if the mount there has the recorded tag. One shell command does the
check and then the unmount. If another mount replaces the tagged mount in the instant between the
two, the command unmounts the replacement.

This risk applies to a mount at a target that the caller chose, and to a late mount of a Docker
session. It does not apply to a staged mount of a Docker session. The tag names the mount point of a
staged mount (see [Staged mounts](#staged-mounts)), so no other mount is ever made there.

### Another mount at the path

If the path holds a mount with another source, Diavlos reports `MountHealth.FOREIGN`:

- Release and `remove_mount()` do not change that mount or the directory under it. They log a
  warning and mark the record of the mount as released.
- A rebuild of the session raises `MountRecoveryError`. It does not unmount the other mount or mount
  over it. To drop the record, see
  [Sessions that cannot be rebuilt](registry.md#sessions-that-cannot-be-rebuilt).
- In a Docker session, the other mount also keeps the staging directory that holds it. Each cleanup
  reports that directory until you remove the mount manually.

If the path holds the tagged mount stacked with another one, the check raises `MountRecoveryError`.
Release then keeps the record, so that you can try again later.

### Tags of restored mounts

A mount that a rebuild restores gets a new tag, which Diavlos records before it makes the mount. A
staged mount of a Docker session is never restored. A new tag would need a new mount point, and the
container does not bind that point.

## Docker sessions

This section applies if Docker does not [run containers in a virtual
machine](requirements.md#docker-in-a-virtual-machine).

A Docker session mounts each source on the session host and binds it into the container at the
declared `target_path`, with the declared access mode:

```python
session = await diavlos.create_session(
    SessionType.DOCKER,
    image="alpine:3.20",
    mounts=[MountSpec("/srv/source", "/workspace/source")],
    mount_config=config,
)
```

If you declare mounts or reserve a `late_mount_root`, the mount arguments must be `MountSpec` values
and a typed `SSHFSConfig`. Diavlos validates them before it opens a Docker client. An invalid
configuration therefore raises `MountConfigurationError` even when the Docker daemon is unavailable.

### Access for the Docker daemon

**The Docker daemon must be able to enter the mount.** A FUSE mount is private to the user who made
it. A daemon that runs as root therefore cannot traverse it. The container then fails to start with
`error while creating mount source path`. Use one of these solutions:

- Run a rootless daemon as the same user.
- Mount with `allow_root`:

```python
config = SSHFSConfig(source_host="developer@caller.example", options=("allow_root",))
```

`allow_root` needs `user_allow_other` in `/etc/fuse.conf` on the session host, which an
administrator must set. It lets root read the files of the caller through the mount. `allow_other`
gives this access to every user on the session host, and is rarely the correct choice.

### Staged mounts

Diavlos makes each declared mount at `<session root>/mounts/<tag>`, in a private staging directory
on the session host. The [session root](sessions.md#directory-of-the-session-root) is
`/tmp/diavlos-session-<handle_id>` by default, and `<tag>` is the tag
of the mount.

No other user can create the session root or the staging directory first:

- Creation makes the session root with mode 0700 before anything on the session host names the
  handle.
- Each session creates its staging directory with mode 0700, and refuses one that already exists.
- Diavlos makes a later mount point in the session root only after it verifies that the root is
  private. No other user can create a mount point in that root.

The tag makes each mount point unique to its mount. An old record can therefore never name the mount
point of a newer mount.

Diavlos creates the container only after it prepares every mount, and removes the container before
it releases the mounts. It removes the session root after the mounts, with `rmdir` and never
recursively. A mount that could not be released therefore keeps its files, and the cleanup fails.

### Limits of declared mounts

- Diavlos does not inspect the image before it binds a mount. Docker creates a missing target
  directory. If the image has content at the target, the bind hides that content.
- Diavlos does not restart a stopped container or make its mounts again. Terminate the session and
  create a new one.
- A declared mount cannot be repaired under a running container. Docker binds the staged paths into
  the mount namespace of the container when the container starts. A mount that is made again on the
  session host later never reaches the container.

Because of the last limit, a rebuild of a Docker session only verifies the declared mounts. It
raises `MountRecoveryError` if one is missing or stale. Release the session as described in
[Sessions that cannot be rebuilt](registry.md#sessions-that-cannot-be-rebuilt), and create a new
one.

### Mounting into a running container

A container cannot take a new bind while it runs. If a Docker session will mount later, reserve a
directory for the late mounts at creation:

```python
session = await diavlos.create_session(
    SessionType.DOCKER,
    image="alpine:3.20",
    late_mount_root="/mnt/late",
    mount_config=config,
)
await session.add_mounts([MountSpec("/srv/data", "/mnt/late/data")])
await session.remove_mount("/mnt/late/data")
```

Diavlos binds `<session root>/mounts/late` at `late_mount_root` with `rslave` propagation. A mount
that is made under this directory on the session host then appears in the container, and disappears
when it is unmounted. Diavlos makes an added mount at `<session root>/mounts/late/<target name>`,
the name that the container sees. A later mount at the same target therefore uses the same mount
point again.

The bind is read-only, so the container cannot create files directly in `late_mount_root`. Otherwise,
it could replace a mount point with a symbolic link and redirect the mount to another directory of
the Docker host. The access mode of each mount still applies inside that mount, also after the
container restarts.

These rules apply:

- The target of each added mount must be a direct child of `late_mount_root`.
- `late_mount_root` needs `mount_config` at creation, even without declared mounts.
- `late_mount_root` must not overlap the target of a declared mount.
- The container must not need another directory under `late_mount_root` when it starts, such as its
  working directory. Docker cannot create it there, so the creation of the container fails.
- Docker accepts `rslave` only if the host directory is on a shared or slave mount. This is true for
  `/tmp` on most systemd hosts. On other hosts, including Docker Desktop, the creation of the
  container fails.
- A Docker daemon that runs as root needs `allow_root` for an added mount too.

While the container runs, you can remove only the mounts under `late_mount_root`. The declared
mounts stay bound into the container until it stops. A rebuild of the session restores an added
mount that is missing or stale, as it does for tmux, screen, and dtach.

## SSHFSConfig

| Field | Meaning |
| --- | --- |
| `source_host` | `user@host` of the caller, as the session host reaches it. An IPv6 address needs no brackets. |
| `port` | SSH port of the caller. The default is 22. |
| `identity_file` | Absolute path, on the session host, of the key that the session host authenticates with. If it is set, ssh offers no agent key or default key file (`IdentitiesOnly=yes`). ssh still offers an `IdentityFile` from the ssh_config of the session host. |
| `known_hosts_file` | Absolute path, on the session host, of the file with the host key of the caller. If it is set, ssh reads only this known-hosts file and ignores the user and system files. |
| `options` | Extra SSHFS options. |

The configuration holds file locations and never secrets, so it is safe to store in the registry.

### Supported options

The list of supported options is short, so that it can be audited:

- `allow_other`, `allow_root`
- `reconnect`, `serveraliveinterval`, `serveralivecountmax`
- `cache`, `kernel_cache`, `auto_cache`
- `entry_timeout`, `attr_timeout`, `negative_timeout`

`SSHFSConfig` rejects a malformed option with `MountConfigurationError`. An unsupported option fails
later, when Diavlos makes the mount: `add_mounts()` raises `MountSetupError`, and session creation
raises `SessionSetupError`.

### Characters refused in paths

`identity_file` and `known_hosts_file` must not contain a comma, `=`, a backslash, a quote,
whitespace, or a control character. Otherwise, `SSHFSConfig` raises `MountConfigurationError`.

FUSE splits an `-o` value at commas. SSH splits a configuration value at whitespace, at quotes, and,
before OpenSSH 8.7, at `=`. A path with such a character could add options outside the supported
set, such as `ProxyCommand` or `ssh_command`, or read files that the caller did not name.

## Restricting the mount key

Give the session host a key of its own and set it as `identity_file`, so that ssh offers no agent
key or default key file. On the caller, restrict the key in the `authorized_keys` file of the
account that `source_host` names:

```text
restrict,command="internal-sftp -R" ssh-ed25519 AAAA... diavlos-mount
```

- `restrict` turns off port, agent, and X11 forwarding, and terminal allocation.
- `command=` runs the built-in SFTP server of sshd for every request of the client, so the key opens
  no shell.
- `-R` refuses every write. For a read-write mount, omit `-R`.

### Confine the key to one directory

With the restriction above, the key can still read every file that the caller account can read, not
only `source_path`. `internal-sftp -d` sets only the starting directory. To confine the key to one
directory, give it a dedicated account and jail that account:

1. Make sure that root owns every component of the `ChrootDirectory` path, and that no other user
   can write to any of them. sshd requires this.
2. Add this block to the `sshd_config` of the caller:

   ```text
   Match User diavlos-mount
       ChrootDirectory /srv/export
       ForceCommand internal-sftp -R
       DisableForwarding yes
       PermitTTY no
   ```

3. Set `source_host` to the dedicated account, such as `diavlos-mount@caller.example`.
4. Set `source_path` to a path inside the jail: `/` for `/srv/export` itself, or `/source` for
   `/srv/export/source`.

For a read-write mount, omit `-R`, and mount a directory below the root of the jail that the account
can write to, such as `/source`.

## Interrupted sessions

[Interrupted sessions](registry.md#interrupted-sessions) describes how to complete an interrupted
creation or termination with `release_incomplete_session()`. Cleanup treats mounts as follows:

- It leaves a target directory that existed before the mount.
- It reports a path that was replaced after Diavlos recorded it, and does not delete that path.

If `get_session()` raises `MountRecoveryError`, the record stays active and
`release_incomplete_session()` refuses it. Release the session as described in
[Sessions that cannot be rebuilt](registry.md#sessions-that-cannot-be-rebuilt).

## Errors

| Exception | Raised when |
| --- | --- |
| `MountConfigurationError` | The mount or SSHFS configuration is invalid or untyped. |
| `MountSetupError` | The session host lacks a program, a target is unusable, or the mount fails. |
| `SessionSetupError` | Session creation fails. If a mount failed, a `MountSetupError` is the cause. |
| `MountRecoveryError` | A rebuild cannot safely verify or restore a mount. |
| `MountCleanupError` | A mount or directory cannot be released. |
| `SessionCleanupError` | Cleanup left resources behind. `failures` lists each one as a `CleanupFailure`. |

All of them derive from `DiavlosError`.

## Related pages

- [Session registry](registry.md): persistence, reconciliation, and cleanup.
- [Sessions](sessions.md): session types and their options.
- [Requirements](requirements.md): the programs that each feature needs.
- [Security policy](../SECURITY.md#threat-model): the threat model and known limits.
- [Integration tests](integration-testing.md): the tests that use real SSHFS mounts.
