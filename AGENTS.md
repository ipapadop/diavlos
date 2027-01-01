<!-- SPDX-License-Identifier: Apache-2.0 -->

# Instructions for agents

This file gives the instructions for coding agents that work on this repository. Diavlos is a Python
package that manages durable shell-like sessions in Docker, tmux, screen, and dtach, locally or over
SSH.
[`README.md`](README.md) is the overview for users. If you only use Diavlos and do not change it,
read the [skill](skills/diavlos/SKILL.md) instead.

## Read before you change code

[`docs/architecture.md`](docs/architecture.md) gives the design rules, their reasons, and the code
map. Read the section for your change before you edit `src/diavlos/`. Then read the page of the
component:

| Change | Read |
|---|---|
| Session creation, commands, output, or termination | [Sessions](docs/sessions.md), [Session lifecycle](docs/architecture.md#session-lifecycle) |
| Registry, records, or `reconcile()` | [Registry](docs/registry.md) |
| SSH or local transport | [Transports](docs/transports.md) |
| Port forwards or reverse forwards | [Forwards](docs/forwards.md) |
| Mounts | [SSHFS mounts](docs/sshfs-mounts.md) |
| Anything that can be cancelled, times out, or overlaps | [Concurrency](docs/concurrency.md), [Asyncio and cancellation](docs/architecture.md#asyncio-and-cancellation) |
| Program paths or logging | [Configuration](docs/configuration.md) |
| `diavlos-cli` | [Command line](docs/cli.md) |
| Base classes that a custom backend extends | [Custom backends](docs/custom-backends.md) |
| Anything that affects trust or exposure | [Security policy](SECURITY.md) |
| The skill for agents, or its manifests | [Agent skill](docs/agent-skill.md) |
| Integration tests | [Integration testing](docs/integration-testing.md) |
| The version, or a release | [Releasing](docs/releasing.md) |

## Design rules

These rules protect the resources of users. The architecture page gives the reason for each one.

- **Record first.** Record a resource in the registry before you create it, and delete the record
  only after the resource is released.
- **Release from the record.** A release uses only what the record holds. It acts only on a resource
  that the record proves Diavlos created. Examples are a mount with the recorded tag and a tmux
  session with the recorded handle. The only exception is a [session without a
  record](docs/architecture.md#sessions-without-a-record), which the caller must name by its handle.
- **One record shape.** The registry accepts only the shape that the current code writes, and
  refuses anything else. Do not add code paths, defaults, or fields for records of an earlier
  version.
- **Validate handles.** `schema.validate_handle_id` is the only rule for a handle ID, because a
  handle names host paths that cleanup removes.
- **Keep working files in the session root.** Every file that a session keeps on its host is in
  `diavlos-session-<handle>`, below `/tmp` or the directory that the caller chose. Code for an
  existing session takes the root from the record. Removal must never descend into a mount.
- **Release in sequence.** Mount setup, forward setup, and every release are sequential, so that
  cleanup is crash-safe.
- **Lock changes to mounts and forwards.** The `ResourceLock` of the session serializes them. The
  managers read the recorded list and take the lock themselves, so other code holds no copy of the
  list. Work that you start through `map_bounded` must not take the lock.

## Development environment

- Python 3.11 or later. Use no syntax newer than 3.11, such as PEP 695 type parameters.
- `uv` for packages, `ruff` for linting and formatting, and `pyright` in strict mode over `src`.
- `pytest` with `pytest-asyncio` in auto mode. An `async def` test runs on an event loop of its own,
  and a coroutine that is never awaited fails the run.

## Commands

| Task | Command |
|---|---|
| Install dependencies | `uv sync` |
| Lint | `uv run ruff check .` |
| Format | `uv run ruff format .` |
| Check types | `uv run pyright` |
| Check spelling | `uv run codespell` |
| Audit the workflows | `uv run zizmor --offline .` |
| Run the unit tests | `uv run pytest -q` |
| Run the integration tests | See [Integration testing](docs/integration-testing.md) |
| Build the release artifacts | `uv build --no-sources` |
| Run an example | See [Examples](examples/README.md) |
| Evaluate the skill | See [Evaluation of the skill](evals/README.md). It costs money, so ask first. |
| Measure the tokens of an agent | See [Token benchmark](benchmarks/README.md). It costs money, so ask first. |

## Coding standards

### Scope

- Preserve public behavior, unless the task asks for a breaking change.
- Add a dependency only when it is necessary. Use `uv add`, and keep `pyproject.toml` and `uv.lock`
  consistent.
- Do not commit to `main`. Use a feature branch and a pull request. Write commit messages that
  follow [Conventional Commits](CONTRIBUTING.md#branches-and-commits).

### Types and imports

- Type all public code. `pyright` does not check the tests, which may use lighter annotations where
  the Ruff configuration allows it.
- Narrow external data, such as registry records, manifests, and serialized mounts, with
  `isinstance` and a `cast`. The type checker then sees the shape that the runtime check enforces.
- Ship the `py.typed` marker with the package.
- Import only the public `diavlos` package in `cli.py`, because it is also an example application.
- Import names for annotations normally, not under `typing.TYPE_CHECKING`. The only exceptions are
  `diavlos`, `diavlos.session`, and `diavlos.runtime`. They type their Docker re-exports under
  `TYPE_CHECKING`, because `__getattr__` imports these names on first use, so that importing Diavlos
  skips the Docker SDK. `tests/unit/test_static_conventions.py` enforces this rule.

### Asyncio

- Define every function that reaches a host with `async def`.
- Do not block the event loop. Run a child process with `transport.process.run_process`, wait with
  `asyncio.sleep`, and put a Docker SDK call or a file call in `concurrency.call_in_thread`. The only
  exception is `registry/file.py`: a change of the registry is synchronous, so it blocks for a short
  time until the change is saved.
- Start threads only in `concurrency.py`. `tests/unit/test_static_conventions.py` enforces this
  rule.
- Overlap independent work with `concurrency.map_bounded`, not with a thread pool.
- Wrap a step that acquires something on a host in `concurrency.settled`. Wherever a failure rolls
  back, roll back on `asyncio.CancelledError` too. If `concurrency.was_abandoned` is true, skip the
  rollback and keep the record.
- Limit a wait with `concurrency.within`, not `asyncio.timeout`.
- Wrap every release or rollback of something on a host in `transport.releasing.releasing`, so that
  the `cleanup_timeout` of the transport limits its commands.

### Commands on hosts

- Keep command construction explicit, and cover it with tests.
- Render each backend program from the class variable that names it, and quote it. Never hard-code a
  program name. See [Executables](docs/configuration.md#executables).

### Errors and logging

- Prefer the exceptions of `diavlos.exceptions` for Diavlos, session, transport, and sync failures.
- Log only through a module-level `logger = logging.getLogger(__name__)`. The library adds only the
  `NullHandler` in `diavlos/__init__.py`. Levels and other handlers belong to the application, and
  `diavlos/cli.py` is one.
- Use lazy formatting, such as `logger.info("message %s", value)`, not an f-string.
- Log a change of a session, mount, or forward at `INFO`, a problem that no exception reports at
  `WARNING`, and the steps in between at `DEBUG`. Do not log an error that you raise.
- Never log command text, command output, environment values, or `user_data`. The message of a
  transport or Docker SDK error can contain them, so log the type name of the error.
- Never pass `exc_info`, because a traceback also shows the error that a caller handles.
  `tests/unit/test_logging.py` enforces these rules.

### Style

- Follow the rules under `[tool.ruff]` in `pyproject.toml`.
- Start each file with `SPDX-License-Identifier: Apache-2.0` in a comment, if its format has
  comments. Generated files, such as `uv.lock`, are an exception.
- Use `pathlib.Path` for local paths when practical.
- Write Google-style docstrings for public modules, classes, functions, and methods where they are
  useful. Avoid docstring changes in tests that have no other purpose.
- Order the methods of a class: special methods, public methods, then private helpers.

### Tests

- Write or update tests for new behavior, bug fixes, and regression risks.
- Make the fake of a coroutine a coroutine too: give a mock `spec=`, or use `AsyncMock`.
- For a mocked registry, use `tests.unit.fakes.registry_mock`, because its lock must be real.

### Documentation

- Give each fact one home. `README.md` holds the overview and the quick start, the pages in `docs/`
  hold the detail, and `docs/architecture.md` holds the design rules and the code map.
- When you change a command, an option, or an error message, update the [skill](skills/diavlos/SKILL.md)
  and the [quick reference](docs/agent-quick-reference.md) too.
- When you change behavior, update the page of the component. When you add, move, or remove a
  module, update the code map.
- Add user-visible changes to `CHANGELOG.md` under `Unreleased`.

## Verification

Before you submit a change:

1. Run `uv run ruff check .`.
2. Run `uv run ruff format .`.
3. Run `uv run pyright` and `uv run codespell`.
4. Run the tests of the code that you changed, then the full suite with
   `uv run pytest -q --cov=diavlos`.
5. If you changed the packaging, run `uv build --no-sources`.
6. If you changed `.github/`, run `uv run zizmor --offline .`.
7. Compare `AGENTS.md`, `README.md`, and `docs/` with your change, and correct what no longer
   matches.
