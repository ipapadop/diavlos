<!-- SPDX-License-Identifier: Apache-2.0 -->

# Use Diavlos from Python

`diavlos` is an asyncio library, so each call that reaches a host is a coroutine. This program runs a
job in a session of the first type that works on the host, and always cleans up. This page needs a
version after 0.2.0. In version 0.2.0, `run()` is `exec_cmd()`, `required_features` is `needs`, and
`name` is `session_name`.

```python
import asyncio
import sys
from pathlib import Path

from diavlos import Diavlos, DiavlosError, FileSessionRegistry, SessionFactory
from diavlos.transport import LocalTransport


async def main() -> int:
    registry = FileSessionRegistry(Path("~/.local/state/my-tool/sessions.json"))
    diavlos = Diavlos(LocalTransport(), SessionFactory(), registry)
    session = await diavlos.create_auto_session(workspace="/srv/project")
    try:
        version = await session.run("git rev-parse HEAD", timeout=30)
        version.check()  # Raises SessionExecutionError if the command failed.
        job = await session.start_job("make test")
        result = await job.wait(timeout=600, max_output_bytes=2000)
        print(version.stdout.strip(), result.exit_code, result.stdout)
        return result.exit_code
    finally:
        await session.terminate()


try:
    sys.exit(asyncio.run(main()))
except DiavlosError as error:
    sys.exit(f"Diavlos failed: {error}")
```

- **End each session in a `finally` block**, unless its work must go on. A session does not end with
  your program. `async with terminating(session):` from `diavlos` does the
  same.
- **A command that fails is a result, not an exception.** Use `result.ok`, `result.exit_code`,
  `result.stdout`, and `result.stderr`, or `result.check()` to raise an error. All package errors
  derive from `DiavlosError`.
- **Limit long output.** `run()` and `job.wait()` return everything by default. With
  `max_output_bytes=N`, they return the end of each stream, `result.truncated` tells whether one was
  cut, and `result.stdout_size` is the full size. A job keeps the rest,
  `run()` does not.
- **Set a timeout.** After a `SessionTimeoutError` of `run()`, the command still runs, and
  `error.stdout` holds its output so far. `await session.interrupt()` stops it. After one of
  `job.wait()`, the job still runs, and you can wait again. Read what it wrote until then with
  `async for part in job.stream(follow=False)`. Each part has a `stream`, `"stdout"` or `"stderr"`,
  and a `text`.
- **Signals:** Ctrl+C cancels `main()`, so the `finally` block runs. For `SIGTERM`, do the same at the
  start of `main()`: `asyncio.get_running_loop().add_signal_handler(signal.SIGTERM,
  asyncio.current_task().cancel)`. You need no other cleanup code or child process.
- **Save the registry.** Without the third argument, it is in memory, and nothing can find the
  session after a crash. With a `FileSessionRegistry`, a later process continues:
  `session = await diavlos.get_session(handle_id)`, then `job = await session.get_job(job_id)`. Both
  return `None` if there is nothing. The IDs are `session.handle_id` and `job.id`.
- **Remote host:** use `SSHTransport("user@host")` from `diavlos.transport` in place of
  `LocalTransport()`. The rest stays the same.

## Pick the session type

`create_auto_session()` takes the needs of the program, as `diavlos-cli create auto` does:

```python
from diavlos import Feature

session = await diavlos.create_auto_session(
    workspace="/srv/project", required_features={Feature.INTERRUPT}
)
print(session.session_type)
```

`required_features={Feature.ISOLATION}, image="debian"` gives a container. If no type works, the
call raises `NoUsableToolError`, whose `reasons` holds the reason for each type. `name=NAME` names
the tmux or screen session, and raises `SessionNameError` if the name is taken.
`session_types=("tmux", "screen")` limits the types that can be picked. To name one type, use
`create_session(SessionType.TMUX, name=NAME, workspace=DIR)`.

More: [sessions](https://github.com/ipapadop/diavlos/blob/main/docs/sessions.md),
[persistence](https://github.com/ipapadop/diavlos/blob/main/docs/registry.md#persistence),
[examples](https://github.com/ipapadop/diavlos/tree/main/examples).
