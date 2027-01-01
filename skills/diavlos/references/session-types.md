<!-- SPDX-License-Identifier: Apache-2.0 -->

# Session types

`diavlos-cli create auto WORKSPACE` takes the first of tmux, screen, and dtach that works on the host
and has each feature that you name with `--need`. It checks the host in each call.
`diavlos-cli tools [--host HOST]` shows which types work, and why another does not. You need it only
to explain a failure.

| `--need` | The session can | Types |
|---|---|---|
| `jobs` | Run background jobs | All |
| `attach` | Give the terminal to a person | All |
| `capture` | Show the terminal to `capture`. A dtach session then keeps a log | All |
| `interrupt` | Stop a command with `interrupt` | tmux and dtach |
| `isolation` | Run apart from the host, in a container | Docker |

Repeat the option for several features: `--need interrupt --need capture`.

## Name a type yourself

| Type | Use it for | State between two `exec` calls |
|---|---|---|
| `create tmux NAME WORKSPACE` | A session that a person attaches to by name. No other session may have the name | The directory and exported variables stay |
| `create screen NAME WORKSPACE` | The same, on a Linux host with screen and without tmux | The directory and exported variables stay |
| `create dtach WORKSPACE` | A host where only dtach works. It does not enter `WORKSPACE`, so run `cd` first | The directory and exported variables stay |
| `create docker IMAGE` | A container with options, such as limits, GPUs, or ports | Only files stay |

Leave `diavlos-cli attach HANDLE` to the user, because it needs a terminal. One tmux, screen, or dtach
session has one shell, so parallel agents block each other. Use one session for each agent.

## Docker

```shell
diavlos-cli create auto /work --need isolation --image debian
```

- Each `exec` and each job starts anew, so begin with `cd DIR &&`, and set variables again.
- The files of the host are not in the container. Copy them with `diavlos-cli push`.
- On your own machine, declare [port forwards](files-and-ports.md#reach-a-port-of-the-session) when you
  create the container.
- If the main process of the image ends, use `create docker IMAGE --command 'sleep infinity'`.

More: [command line](https://github.com/ipapadop/diavlos/blob/main/docs/cli.md),
[requirements](https://github.com/ipapadop/diavlos/blob/main/docs/requirements.md).
