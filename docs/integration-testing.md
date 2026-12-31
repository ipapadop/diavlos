<!-- SPDX-License-Identifier: Apache-2.0 -->

# Integration testing

This page explains how to run the integration tests and what each group of tests needs. The tests
use real commands, filesystems, sessions, daemons, and network services. They are opt-in, so the
normal unit suite remains safe on machines without those capabilities.

## Commands

The first command runs the unit suite only. The others run all integration tests, or one group:

```shell
uv run pytest
uv run pytest --run-integration -m integration -rs
uv run pytest --run-integration -m "integration and local" -rs
uv run pytest --run-integration -m "integration and ssh" -rs
uv run pytest --run-integration -m "integration and docker" -rs
```

## SSH

Set `DIAVLOS_TEST_SSH_HOST` to a host that is already in `known_hosts`. The default is `localhost`.
The tests have these prerequisites:

- Authentication must work non-interactively, through an SSH key or an agent.
- Transfers need an OpenSSH 8.7 or later client, and an SFTP subsystem on that host.

The probe and the test transport use batch mode, a five-second connection timeout, disabled stdin,
and a ten-second outer operation timeout. As a result, tests never request a password or a host-key
confirmation, and they cannot wait indefinitely.

### A separate SSH host

With `localhost`, a path or port of the wrong machine still works. To test against a host that
shares neither, start the container in `tests/integration/remote_host`:

```shell
mkdir -p /tmp/diavlos-keys && cp ~/.ssh/id_ed25519.pub /tmp/diavlos-keys/authorized_keys
docker build --tag diavlos-remote-host tests/integration/remote_host
docker run --detach --init --name diavlos-remote-host --publish 127.0.0.1:2222:22 \
  --volume /tmp/diavlos-keys:/keys:ro diavlos-remote-host
```

Add a `Host diavlos-remote` entry for port 2222 of `127.0.0.1` and the user `root` to
`~/.ssh/config`, and connect once to accept the host key. Then run the tests that need no Docker
daemon or mount there:

```shell
DIAVLOS_TEST_SSH_HOST=diavlos-remote uv run pytest --run-integration \
  -m "integration and ssh and not docker and not sshfs" -rs
```

`--init` matters, because a container without an init process keeps killed processes as zombies.

## Docker

Set `DIAVLOS_TEST_DOCKER_IMAGE` to a small image that is already present on each tested daemon. The
default is `alpine:3.20`. Probing never pulls an image. A custom test image must provide `sh`. Its
configured command must remain running when the container starts with an allocated TTY.

Local Docker tests need a reachable daemon that the environment configures. Docker-over-SSH tests
also need:

- the [SSH](#ssh) prerequisites
- `paramiko`, which is in the dev dependencies and in the `docker-ssh` extra
- a daemon that is reachable through `ssh://$DIAVLOS_TEST_SSH_HOST`

### Reverse forwards

The Docker reverse-forward tests also need:

- `ss` on the Docker host
- `nc` in the image
- `GatewayPorts clientspecified` in the `sshd_config` of the host
- a firewall that lets containers reach the host

A probe opens one forward on the default bridge gateway. If sshd listens anywhere else, the probe
skips the tests. The probe does not check the firewall or `nc`, so the tests fail if either is
missing.

## SSHFS mounts

The mount tests run only if you set the two required variables:

| Variable | Required | Meaning |
|---|---|---|
| `DIAVLOS_TEST_SSHFS_SOURCE_HOST` | Yes | The `user@host` that the session host uses to reach the caller over SSH. |
| `DIAVLOS_TEST_SSHFS_SOURCE_PATH` | Yes | The caller directory to mount. |
| `DIAVLOS_TEST_SSHFS_PORT` | No | The SSH port of the caller. The default is 22. |
| `DIAVLOS_TEST_SSHFS_IDENTITY_FILE` | No | The SSH identity file for the mount. |
| `DIAVLOS_TEST_SSHFS_KNOWN_HOSTS_FILE` | No | The known-hosts file that holds the host key of the caller. |

The tests run against the local transport, so this machine is both the caller and the session host.
Two conditions apply:

- The source directory must be writable, because the fixtures create and remove files in it.
- Mounts check the host key of the caller strictly. The key of the source host must already be in
  `known_hosts`, or in `DIAVLOS_TEST_SSHFS_KNOWN_HOSTS_FILE` if you set it. An untrusted key skips
  the suite.

```shell
DIAVLOS_TEST_SSHFS_SOURCE_HOST="$USER@localhost" \
DIAVLOS_TEST_SSHFS_SOURCE_PATH=/tmp/diavlos-source \
uv run pytest --run-integration -m sshfs -rs
```

Before a test runs, the fixture checks the session host for the [programs that a mount
needs](sshfs-mounts.md#requirements). It then mounts and unmounts the source once.
If a program is missing or the mount fails, the test is skipped with that reason.

The Docker case also probes an `allow_root` mount, which needs `user_allow_other` in
`/etc/fuse.conf`. See [SSHFS mounts](sshfs-mounts.md). One tmux case stages mounts through the mount
manager, so the tests cover the tag-named staging points without `allow_root`.

## Skip and failure policy

A test that runs for more than two minutes fails. `timeout` in `pyproject.toml` sets this limit.

These conditions skip the dependent tests with an actionable reason:

- a missing executable
- an unreachable daemon
- an unavailable image
- a failed non-interactive SSH probe

After a probe succeeds, a failure to create, execute, synchronize, rebuild, or terminate a resource
fails the test.

Fixtures use UUID names, isolated in-memory registries, and best-effort finalizers. Register a
finalizer that is a coroutine with `support.add_finalizer(request, ...)`, which awaits it on the
event loop of the test. `request.addfinalizer` would only call it.

## CI

The integration workflow runs all integration tests on an ephemeral GitHub-hosted runner. It runs for
each push to a pull request or to `main`, each week, and on demand.

The workflow installs tmux, screen, dtach, and SSHFS, pulls the test image, and configures the SSH
server of the runner. The runner is thus the SSH host, the Docker host, and the caller. The workflow
fails if a test is skipped, because a skip means that the runner lacks something.

The macos workflow runs the tests that need neither Docker nor screen on a macOS runner. It runs for
each push to a pull request or to `main`, and on demand. It installs tmux, dtach, and FUSE-T with
Homebrew, puts tmux and dtach on the `PATH` of SSH commands, and turns on the SSH server of the
runner. It also fails if one of these tests is skipped. Docker cannot run there, because the arm64
runners do not support virtual machines.

**Caution:** The workflows must use only a disposable test target, such as the runner itself. Never
use a developer or production SSH target.

## Related pages

- [Requirements](requirements.md): the programs that each feature needs, and the tested versions.
- [SSHFS mounts](sshfs-mounts.md): mount configuration and its prerequisites.
- [Contributing](../CONTRIBUTING.md): the checks that every change must pass.
