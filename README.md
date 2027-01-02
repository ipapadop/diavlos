<!-- SPDX-License-Identifier: Apache-2.0 -->

# Diavlos

[![linux](https://github.com/ipapadop/diavlos/actions/workflows/linux.yml/badge.svg)](https://github.com/ipapadop/diavlos/actions/workflows/linux.yml)
[![macos](https://github.com/ipapadop/diavlos/actions/workflows/macos.yml/badge.svg)](https://github.com/ipapadop/diavlos/actions/workflows/macos.yml)
[![PyPI](https://img.shields.io/pypi/v/diavlos)](https://pypi.org/project/diavlos/)
[![Python versions](https://img.shields.io/pypi/pyversions/diavlos)](https://pypi.org/project/diavlos/)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue)][license]

**Agents:** to run your work in Diavlos sessions, start with the [skill][agent-skill-file] or the
shorter [quick reference][agent-quick-reference]. To change the code of Diavlos, read [`AGENTS.md`][agents].

**Status:** version 0.2.0. The API may change between minor versions while Diavlos is at 0.x.

Diavlos is a Python library for crash-safe sessions in Docker, tmux, screen, or dtach, on the local machine
or on a remote host over SSH. A session continues to run after your program exits. Diavlos records
each resource before it creates it, so a later process can find the session again, or remove exactly
what Diavlos created.

To recover after a crash, the [registry][registry-persistence] must be saved each time it changes.
Use `FileSessionRegistry`, or save it in your own way.

Use Diavlos to:

- Create a session [without the name of a tool][automatic-sessions]. Diavlos picks one that works on
  the host.
- Run commands in a session, and get the exit code and output of each one.
- Start long jobs, and let a later process stream their output and get their exit code.
- Open an interactive shell in a session.
- Copy files into and out of a session, one by one or from a manifest.
- Work on your local files from a remote session, with [reverse SSHFS][sshfs-mounts]. The remote host
  mounts directories of your machine, so you do not copy them first.
- Forward ports in both directions.
- Find, rebuild, and clean up sessions from a saved registry.

Diavlos is an asyncio library. Every call that reaches a host is a coroutine.

## Why not plain ssh and tmux?

You can do the same work with `ssh`, `tmux`, and `docker` alone. Diavlos adds what you would otherwise
write around them:

| Task | With `ssh`, `tmux`, or `docker` | With Diavlos |
|---|---|---|
| Get the result of a command in a shell that keeps its state | `tmux send-keys` returns before the command ends. You add markers, poll the screen, and parse it | `exec` waits, prints stdout and stderr separately, and exits with the status of the command |
| Run a job that outlives your program | You save its output, process ID, and exit status yourself | A job keeps all three, and a later process can read them |
| Continue after a crash | You remember which sessions, forwards, and mounts were yours | The registry has a record of each one, written before it is created |
| Clean up | You end each process, forward, and mount yourself | `terminate` releases what the record lists, and reports what it could not release |
| Change the host or the session type | You write other commands | The same calls work locally, over SSH, and in containers, with [some differences][sessions] |

Use the plain tools if you need only one command whose shell does not have to stay, or a terminal that
only you type in.

**Tokens of an agent:** with the [quick reference][agent-quick-reference], a simple task costs about as many
tokens as with the plain tools. A task with several jobs or forwards, which a second agent takes over,
cost 13% to 35% less in our tests with two models. A long series of short commands cost up to 29% more,
because each call names the program and the session again. [Results][benchmark-results] has all numbers
and their limits.

## How it works

```mermaid
flowchart LR
    App["Your application"] --> Diavlos
    Diavlos --> Registry["SessionRegistry"]
    Diavlos --> Session["Session<br/>(Docker, tmux, screen, dtach)"]
    Session --> Transport["Transport<br/>(local, SSH)"]
    Transport --> Host["Session host"]
```

- `Diavlos` is the entry point. It creates sessions on one host and finds them again.
- A **session** is a Docker container, a tmux session, a GNU Screen session, or a dtach process that Diavlos owns.
- A **transport** runs commands and copies files, locally or over SSH.
- The **registry** records each session in memory, and optionally in a file.

[Architecture][architecture] describes the components and the design rules.

## Installation

Diavlos needs Python 3.11 or later and runs on Linux and macOS. Windows is not supported. See
[Requirements](https://github.com/ipapadop/diavlos/blob/main/docs/requirements.md#supported-platforms).

> **Note:** macOS support is tested only on the hosted runners of GitHub, where one machine is both
> the caller and the session host. It is untested on a real configuration, such as your own Mac with
> a remote host. Docker on macOS also has limits.

```shell
python -m pip install diavlos  # with pip
uv add diavlos                 # or in a uv project
```

For Docker sessions on a remote host, include the `docker-ssh` extra:

```shell
python -m pip install "diavlos[docker-ssh]"  # with pip
uv add "diavlos[docker-ssh]"                 # or in a uv project
```

To use changes that are not released yet, install the current `main` branch from GitHub:

```shell
python -m pip install "diavlos @ git+https://github.com/ipapadop/diavlos@main"  # with pip
uv add "diavlos @ git+https://github.com/ipapadop/diavlos@main"                 # or in a uv project
```

Diavlos does not install the programs that it runs, such as `tmux`, `screen`, `dtach`, `ssh`, and the Docker
daemon. [Requirements][requirements] lists the programs that each feature needs and the versions that
were tested.

## Quick start

The examples need a version after 0.2.0. In version 0.2.0, `run()` is `exec_cmd()`, and `name` is
`session_name`.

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
        name="diavlos-demo",
        workspace=str(workspace),
    )
    try:
        result = await session.run("echo 'hello from Diavlos'", timeout=30)
        print(result.exit_code, result.stdout)
    finally:
        await session.terminate()


asyncio.run(main())
```

### Use a remote host

Configure SSH keys or an SSH agent for the host first. Then pass an `SSHTransport`:

```python
from diavlos import Diavlos, SessionFactory
from diavlos.transport import SSHTransport

host = "user@example.com"
diavlos = Diavlos(SSHTransport(host), SessionFactory())
```

The other calls do not change. [Transports][transports] describes how Diavlos uses SSH.

### Mount local directories in a remote session

With reverse SSHFS, the session host mounts a directory of your machine over SSH. With the `diavlos`
of the previous example:

```python
from diavlos import MountSpec, SessionType, SSHFSConfig

session = await diavlos.create_session(
    SessionType.TMUX,
    name="review",
    workspace="/tmp",
    mounts=[MountSpec("/home/me/project", "/tmp/project")],
    mount_config=SSHFSConfig("me@my-machine.example.com"),
)
print((await session.run("ls /tmp/project")).stdout)
await session.terminate()  # Also removes the mount.
```

A mount is read-only by default. The session host needs `sshfs`, and must be able to log in to your
machine over SSH without a prompt. Restrict the key that it uses, because commands in the session can
use it too. [SSHFS mounts][sshfs-mounts] describes the setup, the key, mounts in Docker containers,
and how to add and remove mounts while a session runs.

### Use the command line

`diavlos-cli` records its sessions in a JSON file, so that later commands can find them:

```shell
handle=$(diavlos-cli create auto /srv/project --host user@host)
diavlos-cli exec "$handle" 'make -j8 2>&1 | tail'
diavlos-cli attach "$handle"
diavlos-cli list
diavlos-cli terminate "$handle"
```

[Command line][cli] describes each command.

### Run the examples

The [`examples/`][examples] directory has a program for each session type and for each main
feature, such as jobs, the registry, file copies, forwards, and mounts.

### Use Diavlos from an agent

Install the [agent skill][agent-skill]. The agent then loads the instructions only for work that needs
a session. This repository is a plugin marketplace for it. In Claude Code:

```text
/plugin install diavlos --marketplace ipapadop/diavlos
```

[Agent skill][agent-skill] has the commands for Codex, Copilot, Cursor, Gemini CLI, and other agents.
If most of the work needs sessions, copy the [quick reference][agent-quick-reference] into the
instructions that the agent always loads instead. `diavlos-cli --help` prints the address of the skill.

## Documentation

| Page | Content |
|---|---|
| [Quick reference for agents][agent-quick-reference] | A short text for the instructions of an agent |
| [Agent skill][agent-skill] | How to install the skill in each agent, and its manifests |
| [Requirements][requirements] | Platforms, programs for each feature, and tested versions |
| [Sessions][sessions] | Session types, commands, output, file copies, and termination |
| [Transports][transports] | Local and SSH transports, shared connections, and SSH configuration |
| [Forwards][forwards] | Forwards and reverse forwards |
| [SSHFS mounts][sshfs-mounts] | Reverse SSHFS: directories of your machine in a session |
| [Registry][registry] | Persistence, session status, and recovery of interrupted sessions |
| [Concurrency][concurrency] | Parallel work and cancellation |
| [Configuration][configuration] | Paths of executables, and logging |
| [Command line][cli] | `diavlos-cli` and its registry file |
| [Architecture][architecture] | Components, design rules, and code map |
| [Custom backends][custom-backends] | How to add a session type |
| [Integration testing][integration-testing] | Tests against real hosts and daemons |
| [Releasing][releasing] | The steps for an agent that prepares a release |
| [Changelog][changelog] | Changes in each version |

## Contributing

[`CONTRIBUTING.md`][contributing] describes the setup, the checks, and the workflow.

An agent that changes the code of Diavlos must read [`AGENTS.md`][agents]. It gives the rules of
the code, the commands, and the checks before a commit.

## Security

Diavlos trusts its caller and runs commands as given. Do not take host names, paths, or session
names from untrusted users. Before you give a session code that you do not control, read the
[known limits][security-known-limits]. To report a vulnerability, see
[`SECURITY.md`][security].

## License

Copyright Yiannis Papadopoulos.

Diavlos is released under the Apache License, Version 2.0. See [`LICENSE`][license].

<!-- Full addresses, because PyPI shows this page without the repository. -->

[agent-quick-reference]: https://github.com/ipapadop/diavlos/blob/main/docs/agent-quick-reference.md
[agent-skill]: https://github.com/ipapadop/diavlos/blob/main/docs/agent-skill.md
[agent-skill-file]: https://github.com/ipapadop/diavlos/blob/main/skills/diavlos/SKILL.md
[agents]: https://github.com/ipapadop/diavlos/blob/main/AGENTS.md
[architecture]: https://github.com/ipapadop/diavlos/blob/main/docs/architecture.md
[automatic-sessions]: https://github.com/ipapadop/diavlos/blob/main/docs/sessions.md#automatic-sessions
[changelog]: https://github.com/ipapadop/diavlos/blob/main/CHANGELOG.md
[cli]: https://github.com/ipapadop/diavlos/blob/main/docs/cli.md
[concurrency]: https://github.com/ipapadop/diavlos/blob/main/docs/concurrency.md
[configuration]: https://github.com/ipapadop/diavlos/blob/main/docs/configuration.md
[contributing]: https://github.com/ipapadop/diavlos/blob/main/CONTRIBUTING.md
[custom-backends]: https://github.com/ipapadop/diavlos/blob/main/docs/custom-backends.md
[benchmark-results]: https://github.com/ipapadop/diavlos/blob/main/benchmarks/RESULTS.md
[examples]: https://github.com/ipapadop/diavlos/blob/main/examples/README.md
[forwards]: https://github.com/ipapadop/diavlos/blob/main/docs/forwards.md
[integration-testing]: https://github.com/ipapadop/diavlos/blob/main/docs/integration-testing.md
[releasing]: https://github.com/ipapadop/diavlos/blob/main/docs/releasing.md
[license]: https://github.com/ipapadop/diavlos/blob/main/LICENSE
[registry]: https://github.com/ipapadop/diavlos/blob/main/docs/registry.md
[registry-persistence]: https://github.com/ipapadop/diavlos/blob/main/docs/registry.md#persistence
[requirements]: https://github.com/ipapadop/diavlos/blob/main/docs/requirements.md
[security]: https://github.com/ipapadop/diavlos/blob/main/SECURITY.md
[security-known-limits]: https://github.com/ipapadop/diavlos/blob/main/SECURITY.md#known-limits
[sessions]: https://github.com/ipapadop/diavlos/blob/main/docs/sessions.md
[sshfs-mounts]: https://github.com/ipapadop/diavlos/blob/main/docs/sshfs-mounts.md
[transports]: https://github.com/ipapadop/diavlos/blob/main/docs/transports.md
