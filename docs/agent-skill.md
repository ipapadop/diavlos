<!-- SPDX-License-Identifier: Apache-2.0 -->

# Agent skill

[`skills/diavlos`](../skills/diavlos/SKILL.md) is a skill in the [Agent
Skills](https://agentskills.io) format. It teaches an agent to run long, remote, and stateful shell
work with `diavlos-cli`. The agent sees only its description, about 320 tokens, until a task needs it.
It then loads the main file, about 2,300 tokens, and opens a reference file only for a special case.

Use the skill if only some of the work needs sessions. If almost all of it does, put the [quick
reference](agent-quick-reference.md) into the instructions that the agent always loads. You do not
need both.

## Install it

This repository is a marketplace for the plugins of each agent below. The skill needs `diavlos-cli`:

```shell
uv tool install git+https://github.com/ipapadop/diavlos
```

Version 0.1.0, the latest release, does not have `create auto`, which the skill uses.

| Agent | Install the skill | Update it |
|---|---|---|
| Claude Code | `claude plugin marketplace add ipapadop/diavlos`, then `claude plugin install diavlos@diavlos` | `claude plugin update diavlos@diavlos` |
| Codex | `codex plugin marketplace add ipapadop/diavlos`, then `codex plugin add diavlos@diavlos` | `codex plugin marketplace upgrade` |
| GitHub Copilot CLI | `copilot plugin marketplace add ipapadop/diavlos`, then `copilot plugin install diavlos@diavlos` | `copilot plugin update diavlos` |
| VS Code | The command **Chat: Install Plugin from Source**, with `ipapadop/diavlos` | In the list of plugins |
| Cursor | **Customize**, then **From GitHub Repository** | In the list of plugins |
| Gemini CLI | `gemini extensions install https://github.com/ipapadop/diavlos` | `gemini extensions update diavlos` |
| Qwen Code | `qwen extensions install ipapadop/diavlos:diavlos` | `qwen extensions update diavlos` |
| Factory Droid | `droid plugin marketplace add ipapadop/diavlos`, then `droid plugin install diavlos@diavlos` | `droid plugin update` |
| Junie | `/extensions marketplace add ipapadop/diavlos`, then `/extensions install diavlos` | `/extensions update diavlos` |
| Antigravity | `agy plugin install https://github.com/ipapadop/diavlos` | Install it again |
| Goose | `goose plugin install https://github.com/ipapadop/diavlos.git` | `goose plugin update diavlos` |
| Devin | `devin plugins install ipapadop/diavlos` | `devin plugins update diavlos` |
| Kimi Code | `/plugins install https://github.com/ipapadop/diavlos` | Install it again |
| Kiro | **Import power from a repository URL** | Import it again |
| Pi | `pi install git:github.com/ipapadop/diavlos` | `pi update --extensions` |
| OpenHands | `/add-skill ipapadop/diavlos/skills/diavlos` | Add it again |
| Amp | `amp skill add ipapadop/diavlos` | Add it again |
| OpenCode, Cline, Kilo Code, and others | `npx skills add ipapadop/diavlos` | `npx skills update` |

We installed the plugin with Claude Code and Codex from GitHub, and with Copilot CLI, Gemini CLI, and
Qwen Code from a local checkout, and found the skill with `npx skills`. We did not run the commands for the other
agents. They are from the documentation of each agent, or for Antigravity from a README of a third party. Only Claude Code ran the [evaluation](../evals/README.md).

An agent without any of this can use a copy of the directory `skills/diavlos` in its own directory for
skills. Many agents read `~/.agents/skills`.

## The manifests

Each agent looks for a file of its own, but all of them lead to the one copy of the skill:

| File | Read by |
|---|---|
| `plugin.json` | The [Agent Plugins](https://agent-plugins.org) format: Codex, Copilot, VS Code, Cursor, Qwen Code, Antigravity, Kiro, Goose, Devin, and OpenHands |
| `.claude-plugin/marketplace.json` | Claude Code, Codex, Copilot CLI, Factory Droid, Junie, and `npx skills` |
| `.cursor-plugin/marketplace.json` | Cursor |
| `gemini-extension.json` | Gemini CLI |
| `.kimi-plugin/plugin.json` | Kimi Code |

- **The root of the repository is the root of the plugin**, because several agents install a plain
  repository address. Do not add a directory `agents`, `commands`, `hooks`, `rules`, or `bin`, or a
  file `mcp.json`, `.mcp.json`, `GEMINI.md`, or `QWEN.md` to the root: some agents would load it as
  a part of the plugin.
- **The version is that of the package.** `tests/unit/test_skill.py` compares them, and it checks
  each command, option, error message, and link in the skill against the code.
- **The skill follows `main`**, so it can describe a command that the latest release does not have.
