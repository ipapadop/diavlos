<!-- SPDX-License-Identifier: Apache-2.0 -->

# Evaluation of the skill

This evaluation starts agents that have the [skill](../skills/diavlos/SKILL.md), and checks two things:
that they load it for the right requests, and that their work is then correct. It does not run in CI,
because it costs money and its results vary. `tests/unit/test_skill.py` checks the text of the skill
against the code in each run of the unit tests.

## Run it

> [!WARNING]
> The agents run any command as your user, without a question. Use a virtual machine or a container
> that you can lose.

You need Linux, tmux, screen, dtach, and [Claude Code](https://code.claude.com/docs) with a login. In
a checkout of this repository:

```shell
uv sync
uv run python -m evals leave-running take-over hang python --runs 1
uv run python -m evals triggers --runs 1
```

| Option | Use |
|---|---|
| `--baseline` | Also run each case without the skill |
| `--runs N`, `--parallel N` | Runs of each case or request, and how many work at the same time |
| `--model MODEL` | Model of the agents |
| `--max-usd USD` | Limit for each agent. The default is 1. |
| `--out DIR` | New directory for the transcripts, results, and files |

The case `remote` also needs the [remote host of the token benchmark](../benchmarks/README.md#the-remote-host).

## Cases

[`cases.py`](cases.py) has the prompts and the checks. Only the prompt of `python` names Diavlos. The
checks look at the sessions, processes, and files that are left, not only at the answer.

| Case | The agent must |
|---|---|
| `leave-running` | Start a long job that outlives the agent, and say how to get its result |
| `take-over` | Find the result of a job that another agent left, and end only the session of that agent |
| `hang` | Stop a command that hangs without losing the shell, on a host whose tmux is broken |
| `remote` | Run a long test suite on another host, and copy a file back |
| `python` | Write a program that uses the library, and leaves nothing after a success, a failure, or a timeout |

In `hang`, `create auto` must skip tmux, and with `--need interrupt` also screen, so the session runs in
dtach. [`triggers.json`](triggers.json) has 13 requests that must load the skill, and 13 similar ones
that must not. There, the agents can only read files.

## Results

With Claude Sonnet 5.6, and the text of the skill as it is now:

| Case | Correct | Loaded the skill | Mean cost | Cost without the skill |
|---|---:|---:|---:|---:|
| `leave-running` | 2 of 2 | 2 of 2 | $0.04 | $0.06 |
| `take-over` | 2 of 2 | 2 of 2 | $0.05 | $0.13 |
| `hang` | 2 of 2 | 2 of 2 | $0.06 | $0.04 |
| `remote` | 2 of 2 | 2 of 2 | $0.10 | $0.08 |
| `python` | 2 of 2 | 2 of 2 | $0.28 | $0.46 |

- **The agents without the skill were correct too**, in one run of each case. So these cases show that
  the skill works, not that it makes a task possible. One run says little about the cost. The [token
  benchmark](../benchmarks/RESULTS.md) measures that.
- **No request loaded the skill by mistake** in any version of the description.
- **A request can miss the skill.** The version before the last one missed 3 of the 13 requests that
  must load it. After the last change of the description, we tried those 3 again, twice each, and 5 of
  the 6 runs loaded it. We did not run all 26 requests again. An agent that must use Diavlos should be
  told to do so.
- **Only one agent and one model ran this evaluation.** Other agents can choose skills in another way.
