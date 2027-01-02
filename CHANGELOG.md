<!-- SPDX-License-Identifier: Apache-2.0 -->

# Changelog

All notable changes to this project are documented in this file. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `name` and `session_types` for `Diavlos.create_auto_session()`. They set the name of the tmux or
  screen session or of the container, and limit the types that Diavlos can pick. Custom backends
  find the name in `AutomaticRequest.name`. See [Choose the name and the
  types](docs/sessions.md#choose-the-name-and-the-types).
- `SessionNameError`, a `SessionSetupError` for a session name that is taken or not valid.
- `terminating()`, which ends a session at the end of an `async with` block, also after an error or a
  cancellation. See [End a session with a block](docs/sessions.md#end-a-session-with-a-block).

### Changed

- **Breaking:** Many names of the library are clearer, and match the command line. No old name still works:

  | Before | Now |
  |---|---|
  | `Session.exec_cmd()` | `Session.run()` |
  | `Session.run_cmd()` | `Session.send_command()`, not in a Docker session |
  | `Session.interactive_shell()` | `Session.attach()` |
  | `Session.sync_local_to_remote()`, `sync_remote_to_local()` | `Session.push()`, `pull()` |
  | `Session.sync_from_manifest()` | `Session.push_manifest()` |
  | `Session.get_context()` | `Session.manifest_variables()` |
  | `Session.reconcile_mounts()`, `reconcile_forwards()`, `reconcile_reverse_forwards()` | `Session.restore_mounts()`, `restore_forwards()`, `restore_reverse_forwards()` |
  | `Session.DEFAULT_SYNC_WORKERS`, `Diavlos.DEFAULT_RECONCILE_WORKERS` | `Session.DEFAULT_PUSH_CONCURRENCY`, `Diavlos.DEFAULT_RECONCILE_CONCURRENCY` |
  | `Diavlos.cleanup_session()` | `Diavlos.release_incomplete_session()` |
  | `Diavlos.list_sessions()` | `Diavlos.list_handles()` |
  | `SessionRegistry.get_session()`, `set_session()`, `delete_session()`, `list_sessions()` | `SessionRegistry.get_record()`, `set_record()`, `delete_record()`, `list_handles()` |
  | `register_session()` | `register_session_type()` |
  | `SessionStatus.VANISHED`, `"vanished"` | `SessionStatus.ENDED`, `"ended"` |
  | `BatchSyncError.errors` | `BatchSyncError.failures` |
  | `NoUsableToolError.tools` | `NoUsableToolError.reasons` |
  | `session_name` of tmux and screen sessions, as an argument and an attribute | `name` |
  | `needs` of `create_auto_session()` and `AutomaticRequest` | `required_features` |
  | `cleanup_incomplete` of `reconcile()` | `include_incomplete` |
  | `max_workers` | `max_concurrency` |
  | `context` of `resolve_manifest()` | `variables` |
  | `session_type_val` of `SessionFactory` | `session_type` |
  | `ForwardSpec(remote_port, local_port)` | `ForwardSpec(session_port, caller_port)` |
  | `ReverseForwardSpec(local_port, remote_port, local_host)` | `ReverseForwardSpec(caller_port, session_port, target_host)` |
  | `ResolvedForward.local_port` | `ResolvedForward.caller_port` |
  | `ResolvedReverseForward.local_port`, `remote_port`, `remote_host` | `ResolvedReverseForward.caller_port`, `session_port`, `session_host` |

- **Breaking:** Records have a new shape, with `schema_version` 2. Diavlos does not read a record of an
  earlier version, and shows its session as `unusable`. End your sessions with the earlier version
  before you upgrade.
- **Breaking:** `diavlos-cli` prints the status `ended` in place of `vanished`. The option
  `--max-workers` of `push-manifest` is now `--max-concurrency`, and `--mount-root` of `create docker`
  is `--late-mount-root`.
- `diavlos-cli forward` and `reverse-forward` exit with 2 if a port or an address is not valid, as for
  other arguments. Before, they exited with 1.
- `attach()` of a screen session attaches also if another terminal is attached, as it does in a tmux
  session. Before, it failed. See [Opening an interactive shell](docs/sessions.md#opening-an-interactive-shell).
- A screen session no longer inherits `COLORTERM`, so that programs do not send 24-bit colors, which
  GNU Screen 4 does not support. See [screen](docs/sessions.md#screen).

### Removed

- **Breaking:** `run_cmd()` of a Docker session. Use `run()`, which passes the command to a shell and
  returns a `CommandResult`. Call `check()` on it to raise an error for a nonzero exit code. Join a list
  of arguments with `shlex.join()`.

### Fixed

- The release of a screen session could end processes that do not belong to it. Diavlos took the process
  ID of screen from the name of the first socket in the directory of the session. If a file such as
  `1.name` was there, the release ended the children of process 1 that belong to the user, and with
  them the whole login session. Diavlos now finds screen by its owner and its command line.
- A screen session that a user renamed counted as vanished, and `reconcile()` then ended it. Diavlos
  now finds it by the process ID of screen. If the new name is too long for screen, Diavlos keeps the
  session too.
- A tmux session that a user renamed counted as vanished, and `reconcile()` then ended the programs
  in it. Diavlos now finds a tmux session by its tag, whatever its name is.
  `terminate_unrecorded_session()` also no longer refuses a tmux session whose name Diavlos would not
  create. See [tmux](docs/sessions.md#tmux).
- A tmux session could not start in a directory whose name is not valid UTF-8 if the `timeout` of the
  session host comes from uutils coreutils, as on Ubuntu 26.04. `create_auto_session()` refused such a
  directory too.
- `attach()` of a dtach session, `interactive_shell()` until now, showed an empty screen if a terminal
  of the same size had been attached before. The program in the session now draws its screen on each
  attach. See [dtach](docs/sessions.md#dtach).
- A tmux session whose name is not valid UTF-8 kept running without a tag after its creation failed,
  because tmux changes such a name. Diavlos now refuses the name with `SessionNameError`.

## [0.2.0] - 2027-01-01

### Added

- GNU Screen sessions, with the session type `screen`, `ScreenSession`, and `diavlos-cli create screen`.
  They need a Linux session host, and have no `interrupt()`. See [screen](docs/sessions.md#screen).
- `Diavlos.create_auto_session()` and `diavlos-cli create auto`, which create a session without the
  name of a type. Diavlos picks the first of tmux, screen, and dtach that works on the host, or
  Docker if you ask for isolation. `Session.session_type` names the picked type. See [Automatic
  sessions](docs/sessions.md#automatic-sessions).
- `Diavlos.check_tools()` and `diavlos-cli tools`, which report which session types work on a host,
  with their version, their features, and the reason if one does not work.
- Custom backends can take part in both. See [Take part in automatic
  creation](docs/custom-backends.md#5-take-part-in-automatic-creation).
- `enter_workspace` for dtach sessions, which starts the shell in the `workspace`.
- `SessionSetupError.failed_step`, which names the step at which a creation failed.
- `diavlos-cli` takes the name of a session, or the first characters of its handle, in place of the
  handle. `list` shows the names. See [Names and short handles](docs/cli.md#names-and-short-handles).
- `diavlos-cli status`, which shows a session with its jobs and forwards in one call.
- `diavlos-cli` takes the first characters of the ID of a job in place of the ID.
- `--max-lines` for `diavlos-cli exec`, `wait`, and `logs`, which limits how many lines they print. See
  [Long output](docs/cli.md#long-output).
- `max_output_bytes` for `exec_cmd()` and `Job.wait()`, which returns only the end of a long output.
  `CommandResult` then has the full size of each stream, and `truncated` tells whether one was cut.
  Without it, both return everything, as before. See [Limit the
  output](docs/sessions.md#limit-the-output).
- `tail_bytes` for `Job.stream()`, which starts near the end of the output.
- `FileSessionRegistry`, an optional registry that saves each change to a JSON file. Several processes
  can share the file. The registry stays in memory by default, and `on_change` is unchanged. See
  [Save to a file](docs/registry.md#save-to-a-file).
- macOS, for the caller and for the session host: tmux and dtach sessions, jobs, SSH, forwards, and
  SSHFS mounts with FUSE-T, which need `allow_other`. Docker on macOS has limits and is not in the
  regular tests. See [Requirements](docs/requirements.md#supported-platforms).
- `session_root_parent` for `create_session()`, and `diavlos-cli create --session-root-parent`, which
  keep the files of a session outside `/tmp`. The host can delete old files from `/tmp`, also those of
  a running job. See [Directory of the session root](docs/sessions.md#directory-of-the-session-root).
- `diavlos-cli push` and `pull`, which copy files and directories to and from a session. See
  [File copies](docs/cli.md#file-copies).
- `diavlos-cli forward`, `reverse-forward`, `forwards`, `remove-forward`, and
  `remove-reverse-forward`, which manage the forwards of a session. `forwards` shows whether each
  one is open. A forward stays open after the command exits. See
  [Port forwards](docs/cli.md#port-forwards).
- `diavlos-cli create docker --forward`, which declares a port forward. A Docker session on the
  local machine takes forwards only at creation.
- `Session.interrupt()` and `diavlos-cli interrupt`, which stop the command that keeps a tmux or
  dtach session busy. The session and its jobs go on. See
  [Interrupting a command](docs/sessions.md#interrupting-a-command).
- `SessionTimeoutError.stdout` and `stderr`, which hold the end of what a timed-out `exec_cmd()`
  command had written. `diavlos-cli exec --timeout` prints it.
- `diavlos-cli capture`, which prints the recent output of the terminal of a session.
- `--cwd` and `--env` for `diavlos-cli exec` and `start`.
- `Diavlos.find_unrecorded_sessions()` and `terminate_unrecorded_session()`, and `--unrecorded` for
  `diavlos-cli list` and `terminate`, which find and end the sessions that no record names, as after
  the registry is lost. See [Lost registry](docs/registry.md#lost-registry).
- `diavlos-cli create --label`. `list` shows the label and the time of creation of each session.
- `diavlos-cli mount`, `mounts`, and `remove-mount`, which manage the SSHFS mounts of a session. See
  [Mounts](docs/cli.md#mounts).
- Options of `diavlos-cli create docker` for the environment, directory, user, main process,
  network, limits, GPUs, devices, and mounts of the container. See
  [Container options](docs/cli.md#container-options).
- `diavlos-cli push-manifest`, which copies the files that a JSON manifest lists. See
  [Copies from a manifest](docs/cli.md#copies-from-a-manifest).
- A [skill for agents](docs/agent-skill.md), which replaces the guide for agents, and manifests that let
  Claude Code, Codex, Copilot, Cursor, Gemini CLI, and other agents install it from this repository.
- A [quick reference for agents](docs/agent-quick-reference.md), a short text for the instructions
  that an agent always loads.
- `Diavlos.get_ended_session()`, which finds the jobs of a tmux, screen, or dtach session whose shell
  has ended. `diavlos-cli jobs`, `logs`, `wait`, `cancel`, and `remove-job` work on such a session too.
  See [Jobs of a session that ended](docs/sessions.md#jobs-of-a-session-that-ended).
- `SessionExecutionError.stdout` and `stderr`, which hold the end of what an `exec_cmd()` command had
  written when it ended its session. `diavlos-cli exec` prints it.

### Security

- A copy of a directory to a session followed symlinks out of that directory, so the author of a
  repository could add private files of the caller. A copy from a container followed symlinks of the
  container on the Docker host. Both copies now fail with a `TransportError` that names the links.
  Version 0.1.0 has this problem. See [Copying files](docs/sessions.md#copying-files).
- A forward whose control socket was gone stayed open after `terminate()` or `remove_forward()`
  reported success. A logout or a cleanup of `/tmp` can remove the socket. Diavlos now finds the
  `ssh` process of the forward and ends it. Version 0.1.0 has this problem. To find a forward that
  an earlier version left open, run `ps -eo pid,args | grep 'diavlos-ssh-.*fwd-'`.
- Code in a session could make `list_jobs()` and the calls of a job wait forever, or return very much
  data, by replacing a file of a job with a FIFO or a large file. Diavlos now ignores such a job.
  Version 0.1.0 has this problem.
- Cleanup removed a container by its recorded ID without a look at its owner. The container must now
  have the label of the session. Version 0.1.0 has this problem.
- Another local user who made a deleted directory of SSH control sockets again could make
  `SSHTransport.close()` wait forever, and block the cleanup of a session. Diavlos no longer uses a
  control socket whose directory is not private. Version 0.1.0 has this problem.

### Changed

- Do not use one registry file with version 0.1.0 and this version at the same time. Version 0.1.0
  writes the whole file and can undo the changes of this version. See [Commands at the same
  time](docs/cli.md#commands-at-the-same-time).
- `get_session()` no longer releases a session whose runtime is gone. It returns `None`, as before, but
  keeps the record. If your application relied on the release, call `terminate_session()` or
  `reconcile()`.
- A Docker daemon that runs containers in a virtual machine, on any system, is recognized by its
  kernel. Creation with SSHFS mounts, and a forward that is added later, then fail with a clear error.
- A host without `timeout` can have SSHFS mounts if it has `/usr/bin/perl`.
- A Docker host without `ss` can have reverse forwards if it has `netstat`.
- SSH control sockets are in `/tmp` if the path of the temporary directory is too long for them.
- `exec_cmd()` in tmux and dtach sessions makes fewer calls to the session host, and returns sooner
  after the command ends. The host now waits for the result, for up to 5 seconds in each call. In a
  tmux session, one call writes and starts the command. If that call times out, the error says that
  the command may or may not run. A transport of your own that limits each command must return the
  limit from `Transport.call_time_limit()`.
- Creation of a tmux session fails if its workspace does not exist or cannot be entered. Before, the
  session started in the home directory without a warning.
- A tmux session that an earlier version created, and that still runs, takes no more commands,
  because it does not name its first pane. To go on with it, run
  `tmux set-option -t =NAME: @diavlos-pane "$(tmux display-message -p -t =NAME: '#{pane_id}')"` on its
  host while its original pane is active.
- A `diavlos-cli` command that needs a session that another command uses now fails at once, instead of
  waiting. See [Commands at the same time](docs/cli.md#commands-at-the-same-time).
- `exec_cmd()`, `run_cmd()`, `start_job()`, and `interrupt()` raise `SessionExecutionError` if a tmux
  session has ended, as in screen and dtach sessions. Before, they raised `TransportError`, which now
  means that the host or tmux failed.
- The end of a Docker session also deletes the anonymous volumes of its container, such as those that a
  `VOLUME` of the image makes. Before, they stayed on the host, and nothing named them. Named volumes
  stay.
- `SSHTransport` ignores a `RemoteCommand` in your ssh_config, and a `RequestTTY` except for interactive
  attaches. Before, the first made every command fail, and the second mixed standard error into the
  output.
- `diavlos-cli` refuses an empty `WORKSPACE` and an empty source of a mount, which stood for the current
  directory, and `--source-port 0`, which stood for 22.
- `Session.session_type` is a property without a setter, so a custom session class that assigns
  `self.session_type` fails with an `AttributeError`. Remove the assignment.
- `--timeout` of `diavlos-cli exec` and `wait` now limits the whole call, with the time to reach the
  host. See [Time limits](docs/cli.md#time-limits).

### Fixed

- A tmux session whose name has letters outside ASCII no longer counts as `vanished` on a host without
  a UTF-8 locale. Before, `reconcile()` then deleted its record and its files, and tmux kept it.
- A tmux session takes commands while an attached user scrolls back in it. Before, the copy mode of
  tmux swallowed them, and `exec_cmd()` waited in vain. A command ends the copy mode.
- Docker sessions over SSH reuse their SSH sessions. Before, nearly every request opened one and kept
  it, so that sshd, which allows ten by default, could refuse the next one. `exec_cmd()` then failed
  and lost the result of a command that had run.
- `exec_cmd()` in a Docker session waits for a command that closes or redirects its own output.
  Before, it failed as soon as the output ended.
- The `SessionExecutionError` of `run_cmd()` in a Docker session has the `exit_code`.
- On a host with the `timeout` of BusyBox, such as Alpine, the end of a dtach session kills a process
  that ignores `SIGTERM`.
- A mount target that is a symbolic link is refused also if it is given with a `/` at its end.
- A mount that fails no longer removes an empty target directory that someone else made in the meantime.
- If the registry cannot save a new forward, its tunnels are closed. Before, they stayed open without
  a record.
- `diavlos-cli` works with a closed standard output or error, prints characters that the locale does
  not have as escapes, and reports a registry path with an unknown home directory as an error instead
  of a traceback. It also exits with 141 if a command fails after the reader of its output is gone.
- Ending the processes of a session and cancelling a job work on a host that does not let the user
  read `/proc/uptime`, as Android is expected to do. Before, both failed if such processes ran.
- One record that this version of Diavlos cannot read no longer blocks every session in the file.
  `diavlos-cli list` shows it as `unusable` with the reason, and `FileSessionRegistry.unreadable` names it.
  Diavlos does not change the record or act on its session. Before, every command failed. See
  [Records that cannot be read](docs/cli.md#records-that-cannot-be-read).
- `exec_cmd()` in a tmux or dtach session survives a lost SSH connection. It tries again for up
  to a minute, but not after its timeout, and returns the result. Before, it failed at once, and the
  result was lost. If it gives up, the `TransportError` says that the command may still run
  and where its result is. See [Lost connection during a
  command](docs/sessions.md#lost-connection-during-a-command). For this, the output of a command
  stays in the private session root for a while after it was read.
- The error of an `ssh` command that fails without a message gives its exit status. Before, the reason
  was empty.
- `diavlos-cli exec` refuses to run when redirected standard input already contains bytes and
  warns if a pipe remains open with no bytes available. Use `push` or pipe input inside the
  command instead. Empty or closed input still works.
- Creation of a tmux session fails if the tmux server does not answer within 5 seconds, or hangs for
  30 seconds while it starts the session. A short `timeout` of the `SSHTransport` shortens both.
  Before, it waited forever, or until the `timeout` of the `SSHTransport`.
- The end of a tmux session that hangs fails after a few seconds and keeps the record. Before, it
  could wait forever on the local machine.
- A relative `workspace` of a tmux session is always below the current directory of the session
  host. Before, `CDPATH` could lead to another directory, and `-` meant the previous one.
- If the connection to the Docker daemon is lost during a creation, the record is kept, so that
  `cleanup_session()` can remove a container that the daemon still finishes. Before, no record named
  that container. See [Lost connection to Docker](docs/sessions.md#lost-connection-to-docker).
- A command that only reads, such as `diavlos-cli logs`, no longer deletes the output of the jobs of a
  session whose shell has ended.
- `terminate_session()` and `reconcile()` now kill the processes, also the jobs, that a session left
  after its shell ended. Before, a tmux session left them running, and nothing could find them any
  more. See [Processes that outlive the terminal](docs/sessions.md#processes-that-outlive-the-terminal)
  for the limits. A process in a dtach or screen session now has the variable `DIAVLOS_SESSION`, which
  holds the handle.
- A dtach session whose shell has ended counts as `vanished` at once, also while a job runs.
  `exec_cmd()` then fails soon. Before, it waited until its timeout, or without end. A dtach session
  that an earlier version created keeps the old behavior, and `interrupt()` cannot stop its commands.
- A tmux session whose first pane is closed counts as `vanished`, also if the user has another
  pane or window open. `reconcile()` then ends the tmux session with its other panes. Before, the
  session stayed `active`, and commands went to another pane.
- A host that does not answer, or a slow image pull, no longer blocks `diavlos-cli` commands on
  other sessions. Before, every command waited for it.
- `exec_cmd()`, `run_cmd()`, and `start_job()` in a tmux session no longer run text that a user has
  typed without Enter. They delete it. Before, `exec_cmd()` could run that text in place of the
  command and return its exit code. It now raises `SessionExecutionError` if the command did not run.
- A tmux session uses only its first pane. Before, commands went to the active pane, which has another
  directory and other variables after a user splits the window.
- A look at a job keeps the host from deleting its files from `/tmp`. If they are deleted, `cancel()`
  raises `SessionExecutionError`. Before, it could report success for a job that kept running.
- An `SSHTransport` makes its directory for control sockets again if the host deleted it. Before,
  each later command failed. A recorded forward does the same when it is restored.
- A forward that cannot be restored no longer blocks its session. `get_session()` logs a warning
  instead of raising `ForwardSetupError`, restores the other forwards, and lets you remove the broken
  one. See [Tunnels, rebuilds, and release](docs/forwards.md#tunnels-rebuilds-and-release).
- Each `ssh` command of a forward now ends after 60 seconds, so that a host that stopped answering
  does not hold the lock of the session or the registry.
- A cancelled call that has a time limit now returns only after the process that it waited for has
  ended.
- `diavlos-cli` no longer reports an error if a program such as `head` closes its output early. It
  exits with 141.
- A local Docker session that declares several forwards of one container port now publishes all of
  their local ports, not only the last.
- A copy of a directory into itself, in a local tmux or dtach session, now fails with an error.
  Before, it copied its own output again and again.

## [0.1.0] - 2026-12-26

Initial public version.

### Added

#### Sessions

- Durable sessions in Docker, tmux, and dtach, on the local machine or on a remote host over SSH. A
  session continues to run after the program that created it exits. See
  [Sessions](docs/sessions.md).
- An asyncio API. Every call that reaches a host is a coroutine, and a cancelled call releases what
  it made or keeps a record for a later cleanup. See [Concurrency](docs/concurrency.md).
- `exec_cmd()`, which runs a command and returns its exit code and output. It takes a timeout, a
  directory, and environment variables. `run_cmd()` sends a command to a tmux or dtach session
  without waiting for it.
- Durable jobs: `start_job()` runs a command in the background of a session. A later process can
  stream its output, wait for its exit code, cancel it, or remove it. See
  [Durable jobs](docs/sessions.md#durable-jobs).
- `interactive_shell()`, which opens a terminal in a session, and `capture_output()`, which returns
  its recent output.
- File copies in both directions, and batch copies from a JSON manifest. See
  [Copying files](docs/sessions.md#copying-files).
- `ContainerOptions`, which sets the environment, directory, user, command, limits, GPUs, devices,
  and network of a container. See [Container options](docs/sessions.md#container-options).

#### Forwards and mounts

- Port forwards and reverse port forwards that a session owns. See [Forwards](docs/forwards.md).
- Reverse SSHFS mounts, which make directories of the caller available in a session. The session owns
  them, and they are read-only by default. See [SSHFS mounts](docs/sshfs-mounts.md).
- Forwards and mounts can be declared at creation, or added and removed while a session runs. The
  linked pages give the limits for Docker sessions.

#### Recovery and cleanup

- A session registry that records each resource before Diavlos creates it. The application saves
  the registry through the `on_change` callback, and a later process can then find each session
  again. See [Registry](docs/registry.md).
- `reconcile()`, which releases what vanished sessions left behind, and `cleanup_session()` and
  `terminate_session()`, which release a session from its record alone.
- Release acts only on resources that the record proves Diavlos created.

#### SSH

- `SSHTransport`, which uses the system `ssh` and `scp` clients and shares connections between
  calls. It has options for time limits, batch mode, and IPv4 or IPv6. See
  [Transports](docs/transports.md).
- Commands and copies do not use the agent, X11, or port forwarding that your ssh_config sets.

#### Command line and extensions

- `diavlos-cli`, which creates, lists, inspects, attaches to, and ends sessions, and runs commands
  and jobs in them. It keeps its sessions in a JSON file. See [Command line](docs/cli.md).
- `register_session()`, which adds a session type of your own. See
  [Custom backends](docs/custom-backends.md).
- Example programs for each main feature in [`examples/`](examples/README.md), and a
  [guide for agents](https://github.com/ipapadop/diavlos/blob/v0.1.0/docs/agent-guide.md) that run
  their work in sessions.
- Type annotations for the public API, with a `py.typed` marker.

### Requirements

- Python 3.11 or later on Linux. macOS is untested, and Windows is not supported.
- The `docker-ssh` extra for Docker sessions on a remote host.
- tmux 2.1 or later for tmux sessions, and an OpenSSH client 8.7 or later for remote hosts.
  [Requirements](docs/requirements.md) lists the programs that each feature needs.

### Security

- [`SECURITY.md`](SECURITY.md) describes the threat model and the known limits. Read it before you
  give a session code that you do not control.
- Docker binds `late_mount_root` read-only, so a container can write only inside the mounts under it.
  It cannot redirect a late mount to another directory of the Docker host.
- Diavlos finds and signals only the dtach processes of the session user, so a process of another
  local user cannot make a session look alive or block its release.
- `diavlos-cli` escapes control characters in errors and in the job commands that `jobs` lists.

[Unreleased]: https://github.com/ipapadop/diavlos/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/ipapadop/diavlos/releases/tag/v0.2.0
[0.1.0]: https://github.com/ipapadop/diavlos/releases/tag/v0.1.0
