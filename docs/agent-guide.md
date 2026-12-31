<!-- SPDX-License-Identifier: Apache-2.0 -->

# Guide for agents that use Diavlos

The guide is now the agent skill of Diavlos. Start with [`SKILL.md`](../skills/diavlos/SKILL.md),
which has the common path. Then read only the page that you need:

| Page | Content |
|---|---|
| [Errors and recovery](../skills/diavlos/references/recovery.md) | Error messages, commands that hang, and lost sessions |
| [Session types](../skills/diavlos/references/session-types.md) | Automatic selection, features, and Docker |
| [Files and ports](../skills/diavlos/references/files-and-ports.md) | File copies, port forwards, and mounts |
| [Python](../skills/diavlos/references/python.md) | Programs that use the library |

[Agent skill](agent-skill.md) describes how to install it, so that an agent loads it by itself. The
[quick reference](agent-quick-reference.md) is a shorter text for the instructions that an agent
always loads. If you change the code of Diavlos, read [`AGENTS.md`](../AGENTS.md) instead.
