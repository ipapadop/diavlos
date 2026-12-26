<!-- SPDX-License-Identifier: Apache-2.0 -->

# Diavlos

[![quality](https://github.com/ipapadop/diavlos/actions/workflows/quality.yml/badge.svg)](https://github.com/ipapadop/diavlos/actions/workflows/quality.yml)
[![PyPI](https://img.shields.io/pypi/v/diavlos)](https://pypi.org/project/diavlos/)
[![Python versions](https://img.shields.io/pypi/pyversions/diavlos)](https://pypi.org/project/diavlos/)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

**Status:** alpha. Diavlos is at 0.x, and its API may change between minor versions.

Diavlos is a Python library for crash-safe sessions in Docker, tmux, or dtach, on the local machine
or on a remote host over SSH. A session continues to run after your program exits. Diavlos records
each resource before it creates it, so a later process can find the session again, or remove exactly
what Diavlos created.

To recover after a crash, your application must save the
[registry](docs/registry.md#save-each-change) each time it changes.

Use Diavlos to:

- Run commands in a session, and get the exit code and output of each one.
- Start long jobs, and let a later process stream their output and get their exit code.
- Open an interactive shell in a session.
- Copy files into and out of a session, one by one or from a manifest.
- Forward ports in both directions, and mount directories of the caller, the machine that runs
  Diavlos, in a session over SSHFS.
- Find, rebuild, and clean up sessions from a registry that your application stores.

Diavlos is an asyncio library. Every call that reaches a host is a coroutine.

## How it works

```mermaid
flowchart LR
    App["Your application"] --> Diavlos
    Diavlos --> Registry["SessionRegistry"]
    Diavlos --> Session["Session<br/>(Docker, tmux, dtach)"]
    Session --> Transport["Transport<br/>(local, SSH)"]
    Transport --> Host["Session host"]
```

- `Diavlos` is the entry point. It creates sessions on one host and finds them again.
- A **session** is a Docker container, a tmux session, or a dtach process that Diavlos owns.
- A **transport** runs commands and copies files, locally or over SSH.
- The **registry** records each session in memory. Your application saves it.

[Architecture](docs/architecture.md) describes the components and the design rules.

## Installation

Diavlos needs Python 3.11 or later and runs on Linux. macOS is untested, and Windows is not
supported.

```shell
python -m pip install diavlos
```

For Docker sessions on a remote host, install the `docker-ssh` extra:

```shell
python -m pip install "diavlos[docker-ssh]"
```

Diavlos does not install the programs that it runs, such as `tmux`, `dtach`, `ssh`, and the Docker
daemon. [Requirements](docs/requirements.md) lists the programs that each feature needs and the
versions that were tested.

## Quick start

### Run a command in a local session

This example needs `tmux`:

```python
import asyncio
from pathlib import Path

from diavlos import Diavlos, SessionFactory, SessionType
from diavlos.transport import LocalTransport


async def main() -> None:
    workspace = Path("/tmp/diavlos-demo")
    workspace.mkdir(parents=True, exist_ok=True)
    diavlos = Diavlos(LocalTransport(), SessionFactory())
    session = await diavlos.create_session(
        SessionType.TMUX,
        session_name="diavlos-demo",
        workspace=str(workspace),
    )
    try:
        result = await session.exec_cmd("echo 'hello from Diavlos'", timeout=30)
        print(result.exit_code, result.stdout)
    finally:
        await session.terminate()


asyncio.run(main())
```

### Use a remote host

Configure SSH keys or an SSH agent for the host first. Then pass an `SSHTransport`, and pass the
same host to `Diavlos`:

```python
from diavlos import Diavlos, SessionFactory
from diavlos.transport import SSHTransport

host = "user@example.com"
diavlos = Diavlos(SSHTransport(host), SessionFactory(), host=host)
```

The other calls do not change. [Transports](docs/transports.md) describes how Diavlos uses SSH.

### Use the command line

`diavlos-cli` records its sessions in a JSON file, so that later commands can find them:

```shell
handle=$(diavlos-cli create tmux build /srv/project --host user@host)
diavlos-cli exec "$handle" 'make -j8 2>&1 | tail'
diavlos-cli attach "$handle"
diavlos-cli list
diavlos-cli terminate "$handle"
```

[Command line](docs/cli.md) describes each command.

### Run the examples

The [`examples/`](examples/README.md) directory has a program for each session type and for each main
feature, such as jobs, the registry, file copies, forwards, and mounts.

### Use Diavlos from an agent

The [guide for agents](docs/agent-guide.md) tells a coding agent how to run its work in sessions. To
let an agent use Diavlos, refer it to that page.

## Documentation

| Page | Content |
|---|---|
| [Guide for agents](docs/agent-guide.md) | How an agent runs commands and long jobs in sessions |
| [Requirements](docs/requirements.md) | Platforms, programs for each feature, and tested versions |
| [Sessions](docs/sessions.md) | Session types, commands, output, file copies, and termination |
| [Transports](docs/transports.md) | Local and SSH transports, shared connections, and SSH configuration |
| [Forwards](docs/forwards.md) | Forwards and reverse forwards |
| [SSHFS mounts](docs/sshfs-mounts.md) | Directories of the caller in a session |
| [Registry](docs/registry.md) | Persistence, session status, and recovery of interrupted sessions |
| [Concurrency](docs/concurrency.md) | Parallel work and cancellation |
| [Configuration](docs/configuration.md) | Paths of executables, and logging |
| [Command line](docs/cli.md) | `diavlos-cli` and its registry file |
| [Architecture](docs/architecture.md) | Components, design rules, and code map |
| [Custom backends](docs/custom-backends.md) | How to add a session type |
| [Integration testing](docs/integration-testing.md) | Tests against real hosts and daemons |
| [Changelog](CHANGELOG.md) | Changes in each version |

## Contributing

[`CONTRIBUTING.md`](CONTRIBUTING.md) describes the setup, the checks, and the workflow.

An agent that changes the code of Diavlos must read [`AGENTS.md`](AGENTS.md). It gives the rules of
the code, the commands, and the checks before a commit.

## Security

Diavlos trusts its caller and runs commands as given. Do not take host names, paths, or session
names from untrusted users. Before you give a session code that you do not control, read the
[known limits](SECURITY.md#known-limits). To report a vulnerability, see
[`SECURITY.md`](SECURITY.md).

## License

Copyright 2025-2026 Yiannis Papadopoulos.

Diavlos is released under the Apache License, Version 2.0. See [`LICENSE`](LICENSE).
