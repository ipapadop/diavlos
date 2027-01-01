<!-- SPDX-License-Identifier: Apache-2.0 -->

# Contributing

Thank you for contributing to Diavlos. This page explains how to set up the project, check a change,
and submit it.

## Set up

Diavlos uses [`uv`](https://docs.astral.sh/uv/) and Python 3.11 or later. Install the dependencies:

```shell
uv sync
```

The pre-commit hooks are optional. They run ruff and pyright, but not the tests. The format hook
rewrites files. To install the hooks, run this command:

```shell
uvx pre-commit install
```

## Checks

Every change must pass these checks. The `linux` workflow runs them too:

```shell
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run codespell
uv run zizmor --offline .
uv run pytest --cov=diavlos
```

The last command fails if the unit tests cover less than the `fail_under` percentage in
`pyproject.toml`. The workflow also runs the unit tests with the lowest supported version of each
dependency, and checks the built package.

Integration tests run real tmux, screen, dtach, Docker, SSH, and SSHFS. The `integration` workflow
runs them for each pull request. On your machine, they are opt-in. See [Integration
testing](docs/integration-testing.md) for the prerequisites, then run this command:

```shell
uv run pytest --run-integration -m integration -rs
```

## Design

Before you change how components work together, read [Architecture](docs/architecture.md). It
describes the components, the design rules, and the code map.

## Coding standards

[`AGENTS.md`](AGENTS.md#coding-standards) holds the full standards. These are the main rules:

- Keep public code typed. `pyright` runs in strict mode over `src`.
- Do not use `typing.TYPE_CHECKING`. The only exception is the lazy Docker re-exports in the three
  package initializers that `AGENTS.md` lists.
- Prefer the package exceptions from `diavlos.exceptions`.
- Name every program that Diavlos runs by a class variable. Never hard-code it in a command.
- Write Google-style docstrings for public code.
- Add tests for new behavior and bug fixes.
- When behavior changes, update `README.md`, `AGENTS.md`, and `docs/`.

## Branches and commits

1. Work on a topic branch.
2. Write commit messages that follow [Conventional Commits](https://www.conventionalcommits.org/):
   `feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`.
3. If a user would notice the change, add an entry to `CHANGELOG.md` under `Unreleased`.
4. Open a pull request against `main`.

## Related pages

- [Architecture](docs/architecture.md): the design of Diavlos.
- [Custom backends](docs/custom-backends.md): how to write a session type of your own.
- [Security policy](SECURITY.md): how to report a vulnerability.
