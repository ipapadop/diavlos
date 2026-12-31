<!-- SPDX-License-Identifier: Apache-2.0 -->

# Files and ports

## Copy files

```shell
diavlos-cli push HANDLE LOCAL REMOTE
diavlos-cli pull HANDLE REMOTE LOCAL
```

Both copy a file or a directory. Use an absolute path in the session. To copy many files at once, use
`diavlos-cli push-manifest`, see [copies from a
manifest](https://github.com/ipapadop/diavlos/blob/main/docs/cli.md#copies-from-a-manifest).

If a copy fails with `symlinks lead out of it`, a link in the directory names a file elsewhere. Do
not copy that file instead, unless the user asks for it.

**Caution:** `pull` from a tmux, screen, or dtach session follows symlinks. If the session runs code
that you do not trust, that code can make `pull` copy another file of the session host.

## Reach a port of the session

```shell
job=$(diavlos-cli start HANDLE 'python3 -m http.server 8000 --bind 127.0.0.1')
port=$(diavlos-cli forward HANDLE 8000)
curl --max-time 10 --retry 5 --retry-connrefused "http://127.0.0.1:$port/"
```

- `forward` prints the local port. Start the server as a job, so that it does not block the shell.
- `terminate` closes all forwards. To close one early: `diavlos-cli remove-forward HANDLE "$port"`.
- If you lose the port, run `diavlos-cli forwards --json HANDLE`.
- For a container on your own machine, `forward` fails. Declare the port when you create it:
  `diavlos-cli create docker IMAGE --forward 8000`.

**Caution:** Other local users can connect to a forward, and Diavlos adds no authentication. Before
you forward a service that does not authenticate its clients, ask the user.

## Let the session reach a port of this machine

`diavlos-cli reverse-forward HANDLE PORT` prints the address to use in the session.
`diavlos-cli remove-reverse-forward HANDLE PORT` closes it.

## Mount a directory

`diavlos-cli mount` makes a directory of this machine available in a remote session with SSHFS, so
that you need not copy it. It has requirements on both hosts. See
[mounts](https://github.com/ipapadop/diavlos/blob/main/docs/cli.md#mounts).
