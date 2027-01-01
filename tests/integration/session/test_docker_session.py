# SPDX-License-Identifier: Apache-2.0
import contextlib
import uuid
from pathlib import Path

import docker
import paramiko
import pytest

from diavlos.container_options import ContainerOptions
from diavlos.diavlos import Diavlos
from diavlos.exceptions import SessionSetupError, SessionTimeoutError, TransportError
from diavlos.registry import SessionRegistry
from diavlos.session import DockerSession, SessionFactory
from diavlos.session_type import SessionType
from diavlos.transport import LocalTransport, SSHTransport, Transport

pytestmark = [pytest.mark.integration, pytest.mark.docker]


@pytest.mark.parametrize(
    ("client_fixture", "transport_fixture", "host_fixture"),
    [
        pytest.param(
            "docker_client",
            "local_transport",
            None,
            marks=pytest.mark.local,
            id="local",
        ),
        pytest.param(
            "ssh_docker_client",
            "ssh_transport",
            "ssh_host",
            marks=pytest.mark.ssh,
            id="ssh",
        ),
    ],
)
async def test_docker_lifecycle(
    request: pytest.FixtureRequest,
    client_fixture: str,
    transport_fixture: str,
    host_fixture: str | None,
    docker_image: str,
    isolated_registry: SessionRegistry,
) -> None:
    client: docker.DockerClient = request.getfixturevalue(client_fixture)
    transport: Transport = request.getfixturevalue(transport_fixture)
    host = request.getfixturevalue(host_fixture) if host_fixture is not None else None
    expected_transport_type = SSHTransport if host_fixture is not None else LocalTransport
    assert isinstance(transport, expected_transport_type)

    name = f"diavlos-integration-{uuid.uuid4().hex}"
    session: DockerSession | None = None
    rebuilt: DockerSession | None = None
    try:
        created = await DockerSession.create(
            transport,
            isolated_registry,
            image=docker_image,
            name=name,
            host=host,
        )
        assert isinstance(created, DockerSession)
        session = created
        assert await session.run_cmd(["sh", "-c", "printf diavlos-docker"]) == "diavlos-docker"
        assert (await session.get_context())["home"] == (
            await session.run_cmd(["sh", "-c", "cd && pwd"])
        ).strip()
        assert session.handle_id in isolated_registry.list_sessions()

        stored = isolated_registry.get_session(session.handle_id)
        assert stored is not None
        assert stored["type"] == SessionType.DOCKER.value
        assert stored["data"]["host"] == host

        restored = await Diavlos(
            transport=transport,
            factory=SessionFactory(),
            registry=isolated_registry,
            host=host,
        ).get_session(session.handle_id)
        assert isinstance(restored, DockerSession)
        rebuilt = restored
        assert rebuilt.container_id == session.container_id
        assert rebuilt.host == host

        await rebuilt.terminate()
        assert rebuilt.handle_id not in isolated_registry.list_sessions()
        with pytest.raises(docker.errors.NotFound):
            client.containers.get(rebuilt.container_id)
    finally:
        with contextlib.suppress(Exception):
            client.containers.get(name).remove(force=True)
        if session is not None:
            with contextlib.suppress(Exception):
                session.docker_client.close()
        if rebuilt is not None:
            with contextlib.suppress(Exception):
                rebuilt.docker_client.close()
        with contextlib.suppress(Exception):
            for handle_id in isolated_registry.list_sessions():
                with contextlib.suppress(Exception):
                    isolated_registry.delete_session(handle_id)


@pytest.mark.local
async def test_exec_cmd(
    docker_client: docker.DockerClient,
    docker_image: str,
    local_transport: LocalTransport,
    isolated_registry: SessionRegistry,
) -> None:
    name = f"diavlos-integration-{uuid.uuid4().hex}"
    session = await SessionFactory().create(
        SessionType.DOCKER,
        local_transport,
        isolated_registry,
        image=docker_image,
        name=name,
    )
    assert isinstance(session, DockerSession)

    try:
        result = await session.exec_cmd("printf out; printf err >&2; exit 3")
        assert (result.exit_code, result.stdout, result.stderr) == (3, "out", "err")

        # A shell runs the command, so a pipeline is a pipeline here too.
        assert (await session.exec_cmd("printf 'a\\nb\\n' | wc -l")).stdout.strip() == "2"

        scoped = await session.exec_cmd(
            'pwd; echo "$A"; exit 3', cwd="/etc", env={"A": "it's $HOME"}
        )
        assert (scoped.exit_code, scoped.stdout) == (3, "/etc\nit's $HOME\n")
        assert (await session.exec_cmd('pwd; echo "${A-unset}"')).stdout == "/\nunset\n"
        missing = await session.exec_cmd("echo ran", cwd="/missing")
        assert not missing.ok
        assert "ran" not in missing.stdout.split()

        with pytest.raises(SessionTimeoutError) as raised:
            await session.exec_cmd("echo out; echo err >&2; sleep 30", timeout=1)
        assert (raised.value.stdout, raised.value.stderr) == ("out\n", "err\n")

        assert isinstance(await session.capture_output(lines=5), str)
    finally:
        with contextlib.suppress(Exception):
            await session.terminate()


@pytest.mark.local
async def test_options_apply_to_commands(
    docker_client: docker.DockerClient,
    docker_image: str,
    local_transport: LocalTransport,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    network = docker_client.networks.create(f"diavlos-integration-{uuid.uuid4().hex}")
    session: DockerSession | None = None
    try:
        session = await DockerSession.create(
            local_transport,
            isolated_registry,
            image=docker_image,
            options=ContainerOptions(
                environment={"GREETING": "hello world"},
                working_dir="/var/tmp",
                user="1234:1234",
                command=["sleep", "infinity"],
                mem_limit="64m",
                cpus=0.5,
                devices=["/dev/null:/dev/diavlos-null:rw"],
                network=network.name,
                extra={"hostname": "diavlos-options", "mem_limit": "32m"},
            ),
        )
        result = await session.exec_cmd(
            'echo "$GREETING"; pwd; id -u; hostname; ls /dev/diavlos-null'
        )
        assert result.stdout.splitlines() == [
            "hello world",
            "/var/tmp",
            "1234",
            "diavlos-options",
            "/dev/diavlos-null",
        ]

        attrs = docker_client.containers.get(session.container_id).attrs
        assert attrs["Config"]["Cmd"] == ["sleep", "infinity"]
        assert attrs["HostConfig"]["Memory"] == 32 * 1024 * 1024
        assert attrs["HostConfig"]["NanoCpus"] == 500_000_000
        assert list(attrs["NetworkSettings"]["Networks"]) == [network.name]

        source, copy = tmp_path / "source", tmp_path / "copy"
        source.write_text("content")
        await session.sync_local_to_remote(source, "/var/tmp/file")
        await session.sync_remote_to_local("/var/tmp/file", copy)
        assert copy.read_text() == "content"
    finally:
        if session is not None:
            await session.terminate()
        network.remove()


@pytest.mark.parametrize(
    ("transport_fixture", "host_fixture"),
    [
        pytest.param("local_transport", None, marks=pytest.mark.local, id="local"),
        pytest.param("ssh_transport", "ssh_host", marks=pytest.mark.ssh, id="ssh"),
    ],
)
async def test_copy_directory(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    host_fixture: str | None,
    docker_client: docker.DockerClient,
    docker_image: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    """It takes a new name, or goes into a directory that exists, as with `docker cp`."""
    host = request.getfixturevalue(host_fixture) if host_fixture is not None else None
    source = tmp_path / "project"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "file").write_text("content")
    session = await DockerSession.create(
        request.getfixturevalue(transport_fixture),
        isolated_registry,
        host=host,
        image=docker_image,
        name=f"diavlos-integration-{uuid.uuid4().hex}",
        stop_timeout=0,
    )
    try:
        await session.sync_local_to_remote(source, "/var/new")
        await session.sync_local_to_remote(source, "/var/tmp")

        found = await session.exec_cmd("cat /var/new/sub/file /var/tmp/project/sub/file")
        assert found.stdout == "contentcontent"
    finally:
        await session.terminate()


@pytest.mark.parametrize(
    ("transport_fixture", "host_fixture"),
    [
        pytest.param("local_transport", None, marks=pytest.mark.local, id="local"),
        pytest.param("ssh_transport", "ssh_host", marks=pytest.mark.ssh, id="ssh"),
    ],
)
async def test_pull_stays_in_the_container(
    request: pytest.FixtureRequest,
    transport_fixture: str,
    host_fixture: str | None,
    docker_client: docker.DockerClient,
    docker_image: str,
    isolated_registry: SessionRegistry,
    tmp_path: Path,
) -> None:
    """A link of the container must not name a file of the Docker host."""
    host = request.getfixturevalue(host_fixture) if host_fixture is not None else None
    session = await DockerSession.create(
        request.getfixturevalue(transport_fixture),
        isolated_registry,
        host=host,
        image=docker_image,
        name=f"diavlos-integration-{uuid.uuid4().hex}",
        stop_timeout=0,
    )
    try:
        made = await session.exec_cmd(
            "mkdir -p /data/good /data/bad/sub && echo content >/data/good/file && "
            "ln -s file /data/good/link && ln -s /etc/hostname /data/report && "
            "ln -s /etc/hostname /data/bad/sub/link && mkdir /data/relative && "
            "ln -s ../../../../../../../../etc/hostname /data/relative/link"
        )
        assert made.ok

        await session.sync_remote_to_local("/data/good", tmp_path / "good")
        assert (tmp_path / "good" / "link").read_text() == "content\n"

        # Some versions of `docker cp` refuse the relative link themselves.
        refused = {"report": "lead out", "bad": "lead out", "relative": "lead out|invalid symlink"}
        for name, message in refused.items():
            with pytest.raises(TransportError, match=message):
                await session.sync_remote_to_local(f"/data/{name}", tmp_path / name)
            assert not (tmp_path / name).exists()
    finally:
        await session.terminate()


@pytest.mark.local
@pytest.mark.parametrize(
    "options",
    [
        ContainerOptions(network="diavlos-integration-no-such-network"),
        ContainerOptions(command="/no/such/program"),
        ContainerOptions(extra={"no_such_argument": 1}),
    ],
    ids=["network", "command", "argument"],
)
async def test_refused_container_cleanup(
    docker_client: docker.DockerClient,
    docker_image: str,
    local_transport: LocalTransport,
    isolated_registry: SessionRegistry,
    options: ContainerOptions,
) -> None:
    """Docker creates the container before it finds some of these errors."""
    name = f"diavlos-integration-{uuid.uuid4().hex}"

    with pytest.raises(SessionSetupError):
        await DockerSession.create(
            local_transport, isolated_registry, image=docker_image, name=name, options=options
        )

    assert docker_client.containers.list(all=True, filters={"name": name}) == []
    assert isolated_registry.list_sessions(include_incomplete=True) == []


@pytest.mark.local
async def test_anonymous_volumes_go_with_the_container(
    docker_client: docker.DockerClient,
    docker_image: str,
    isolated_registry: SessionRegistry,
) -> None:
    """Nothing else names an anonymous volume, but a named one can hold data to keep."""
    named = docker_client.volumes.create(f"diavlos-integration-{uuid.uuid4().hex}")
    try:
        mounts = [
            docker.types.Mount("/anonymous", None),
            docker.types.Mount("/named", named.name),
        ]
        session = await DockerSession.create(
            LocalTransport(),
            isolated_registry,
            image=docker_image,
            options=ContainerOptions(extra={"mounts": mounts}),
        )
        attached = docker_client.containers.get(session.container_id).attrs["Mounts"]
        names = {mount["Destination"]: mount["Name"] for mount in attached}

        await session.terminate()

        with pytest.raises(docker.errors.NotFound):
            docker_client.volumes.get(names["/anonymous"])
        assert docker_client.volumes.get(named.name).name == names["/named"]
    finally:
        named.remove(force=True)


@pytest.mark.ssh
async def test_commands_over_ssh_keep_few_sessions_open(
    ssh_docker_client: docker.DockerClient,
    docker_image: str,
    ssh_transport: SSHTransport,
    isolated_registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit of sshd for one connection is ten sessions by default."""
    opened = []
    open_session = paramiko.Transport.open_session

    def count(transport: paramiko.Transport, *args: object) -> paramiko.Channel:
        opened.append(transport)
        return open_session(transport, *args)

    session = await DockerSession.create(
        ssh_transport, isolated_registry, image=docker_image, host=ssh_transport.host
    )
    try:
        await session.exec_cmd("true", timeout=20)
        monkeypatch.setattr(paramiko.Transport, "open_session", count)
        for _ in range(3):
            await session.exec_cmd("true", timeout=20)
    finally:
        await session.terminate()

    # Only the connection that carries the output of a command can't be used again. The end of the
    # session adds one at most.
    assert len(opened) <= 4
