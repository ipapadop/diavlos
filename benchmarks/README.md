<!-- SPDX-License-Identifier: Apache-2.0 -->

# Token benchmark

This benchmark measures how many tokens an agent uses for the same task with Diavlos and with the
plain tools: tmux, `ssh`, and `scp`. [Results](RESULTS.md) has what we measured. The benchmark does not
run in CI, because it costs money and its results vary.

## Run it

> [!WARNING]
> The agents run any command as your user, without a question. Use a virtual machine or a container
> that you can lose.

You need Linux, tmux, `curl`, and [Claude Code](https://code.claude.com/docs) with a login. In a
checkout of this repository:

```shell
uv sync
uv run python -m benchmarks run state job hang --dry-run
uv run python -m benchmarks run state job hang
```

The second command prepares the runs and starts no agent, so it costs nothing. The third one starts 5
agents for each task with tmux and 5 with the quick reference, and prints a comparison. Each run has a directory with its
prompts, its transcripts, and its own tmux server and registry. `results.csv` has the counts.

| Option | Use |
|---|---|
| `--instructions NAME ...` | What the prompt teaches the agent. See [Instructions](#instructions). |
| `--runs N`, `--parallel N` | Runs of each task, and how many work at the same time |
| `--model MODEL` | Model of the agents |
| `--max-usd USD` | Limit for each agent. The default is 5. |
| `--checkout PATH` | Another checkout of Diavlos, with its command line and its docs. Run `uv sync` there first. |

`uv run python -m benchmarks report FILE` compares the results of a file again.

### The remote host

The tasks `remote`, `forwards`, and `killed` need an SSH host with the name `buildbox`, which shares no files or
ports with your machine. The container of the integration tests does this:

```shell
mkdir -p /tmp/diavlos-keys && cp ~/.ssh/id_ed25519.pub /tmp/diavlos-keys/authorized_keys
docker build --tag diavlos-remote-host tests/integration/remote_host
docker run --detach --init --name buildbox --hostname buildbox --publish 127.0.0.1:2222:22 \
  --volume /tmp/diavlos-keys:/keys:ro diavlos-remote-host
```

Add a `Host buildbox` entry for port 2222 of `127.0.0.1` and the user `root` to `~/.ssh/config`, and
connect once to accept the host key. After the runs, remove the container with
`docker rm --force buildbox`. If an agent leaves an `ssh` process on your machine, end it yourself.
Agents see the sessions of other runs on `buildbox`, so use `--parallel 1` for these tasks.

## Tasks

[`tasks.py`](tasks.py) has the prompts, the files, and the checks. The number of a run seeds its data,
so run 3 has the same data with each kind of instructions.

| Task | The agent must | Agents |
|---|---|---:|
| `state` | Run eight steps that depend on the directory and the variables of one shell | 1 |
| `job` | Start a long build that fails, work while it runs, and find the error | 1 |
| `hang` | Find a session of someone else, stop its hanging command, and go on in the same shell | 1 |
| `remote` | Copy files to a host, start a server and a job there, and use a port forward | 1 |
| `long` | Run thirty steps in one shell, some with a very long output that hides an error | 1 |
| `forwards` | Start three jobs and forwards in both directions. A second agent finds them, finishes, and cleans up. | 2 |
| `pipeline` | Start three jobs in one shell. A second agent finds them, and corrects and repeats one that failed. | 2 |
| `killed` | The same as `forwards`, but the first agent has the whole task, and is killed while the jobs run | 2 |
| `service` | Start a server, find its wrong setting, correct it, and start it again in the same shell | 1 |
| `matrix` | Run the same tests in four configurations at the same time, and compare the results | 1 |

A run is correct if the last answer has all values, and the files, sessions, and processes that the task
names are as they should be. The medians of a report are those of the correct runs. The check does not look for processes that an agent left on `buildbox`.

## Instructions

| Name | The prompt has |
|---|---|
| `quick-reference` | The text of the [quick reference](../docs/agent-quick-reference.md) |
| `guide` | The order to read the [guide for agents](../docs/agent-guide.md) |
| `tmux` | The order to use the plain tools, and four tips that save tokens |
| `tmux-plain` | The same without the tips |

## What it measures

`Cost` is in tokens of fresh input: 0.1 for each input token of each request, 1.15 more for each token
that the agent adds to its context, and 5 for each token of output. These are the price ratios of Claude
models with a cache for five minutes, if the cache always hits. The real use of the cache is also in
`results.csv`, but it depends on the time between requests and on other agents.

The agent sends its whole context with each request, so the number of requests and the size of the
system prompt have the largest effect. Compare only runs with the same agent, model, and configuration.
