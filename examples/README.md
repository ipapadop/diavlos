<!-- SPDX-License-Identifier: Apache-2.0 -->

# Examples

Each example is a complete program for one part of Diavlos. Start with `commands.py`, which needs
only `tmux` on the caller, the machine that runs the example.

## Run an example

1. In a checkout of this repository, install the dependencies with `uv sync`.
2. Run the example from the root of the repository:

   ```shell
   uv run python examples/commands.py
   ```

To see the arguments of an example that takes any, add `--help`.

Each example prints its steps and terminates its sessions, also when a step fails. The exception is
`registry.py start`, which leaves its session running for `resume`.

## Local examples

These examples need no other host and no input.

| Example | Shows | Needs |
|---|---|---|
| [`commands.py`](commands.py) | Exit codes, output, timeouts, a directory and variables for one command, and the text of the terminal | `tmux` |
| [`jobs.py`](jobs.py) | Durable jobs: start, stream, wait, cancel, list, and remove | `tmux` |
| [`registry.py`](registry.py) | A registry file, and a second program that finds the session and its job | `tmux` |
| [`files.py`](files.py) | File copies in both directions, a manifest, and the failures of a manifest | `tmux` |
| [`parallel.py`](parallel.py) | Several sessions at the same time | `tmux` |
| [`container.py`](container.py) | The environment, directory, user, and limits of a container | A Docker daemon and the `docker` CLI |
| [`custom_backend.py`](custom_backend.py) | A session type of your own | `pgrep`, and `timeout` on Linux |

Run `registry.py` two times:

```shell
uv run python examples/registry.py start
uv run python examples/registry.py resume
```

It keeps its registry in `/tmp/diavlos-example-registry.json`. To use another file, pass
`--registry` to both commands.

## Interactive example

[`interactive.py`](interactive.py) runs a command, opens an interactive shell in the session, and
then finds the session again from its registry record. It needs a terminal. It works with each
session type, on the caller or on another host:

```shell
uv run python examples/interactive.py
uv run python examples/interactive.py --type dtach --host user@example.com
uv run python examples/interactive.py --type docker --image alpine:3.20
```

To continue the example, leave its shell:

| Session | How to leave |
|---|---|
| tmux | Press `Ctrl-b`, then `d`. |
| screen | Press `Ctrl-a`, then `d`. |
| dtach | Press `Ctrl-\`. |
| Docker | Run `exit`. |

In a tmux, screen, or dtach session, `exit` ends the session, so the example cannot find it again.

## Network examples

These examples connect to another host over SSH and need no input.

| Example | Shows | Arguments |
|---|---|---|
| [`forward.py`](forward.py) | A server in the session that the caller can reach | `<host> <session> <workspace>` |
| [`reverse_forward.py`](reverse_forward.py) | A service of the caller that the session can reach | `<host> <session> <workspace>` |
| [`mounts.py`](mounts.py) | Directories of the caller in a session: one mount declared at creation, and one added later | `<host> <session> <workspace> <source-host>` |

The two forward examples need `python3` on the host. For the mount example, the host must be able to
connect to the caller over SSH. See the [requirements of
mounts](../docs/sshfs-mounts.md#requirements).

## Arguments for a remote host

- `<host>` is an SSH host, such as `user@example.com`. SSH must connect to it with a key or an
  agent, and its host key must be in `known_hosts`. If the caller runs an SSH server, you can use
  `localhost`.
- `<session>` is a name for the new tmux session. No tmux session on the host can have that name.
- `<workspace>` is the absolute path of a directory that exists on the host.
- `<source-host>` is the `user@host` that the remote host uses to connect to the caller.

For example:

```shell
uv run python examples/reverse_forward.py user@example.com demo /tmp
```

## Related pages

- [Sessions](../docs/sessions.md): commands, jobs, file copies, and container options.
- [Requirements](../docs/requirements.md): the programs that each feature needs.
- [Command line](../docs/cli.md): `diavlos-cli`, a larger application that uses Diavlos.
