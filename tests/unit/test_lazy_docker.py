# SPDX-License-Identifier: Apache-2.0
import subprocess
import sys
import threading

import pytest

from diavlos import Session, SessionFactory, SessionType


def _run(code: str) -> str:
    """Run code in a fresh interpreter, so no earlier test has imported the Docker SDK."""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_import_does_not_load_the_docker_sdk() -> None:
    """Users of tmux and dtach do not pay for importing the Docker SDK."""
    code = (
        "import sys\n"
        "import diavlos, diavlos.session, diavlos.runtime\n"
        "from diavlos.registry.schema import registered_schemas\n"
        "from diavlos import SessionType\n"
        "assert SessionType.DOCKER in registered_schemas()\n"
        "print('docker' in sys.modules)"
    )

    assert _run(code) == "False"


def test_automatic_classes_skip_docker() -> None:
    """Without isolation, an automatic session does not pay for importing the Docker SDK."""
    code = (
        "import asyncio, sys\n"
        "from diavlos import SessionFactory\n"
        "classes = asyncio.run(SessionFactory.automatic_classes(docker=False))\n"
        "print(*(cls.__name__ for cls in classes), 'docker' in sys.modules)"
    )

    assert _run(code) == "TmuxSession ScreenSession DtachSession False"


def test_automatic_classes_load_docker() -> None:
    code = (
        "import asyncio\n"
        "from diavlos import SessionFactory\n"
        "classes = asyncio.run(SessionFactory.automatic_classes(docker=True))\n"
        "print(*(cls.__name__ for cls in classes))"
    )

    assert _run(code) == "TmuxSession ScreenSession DtachSession DockerSession"


def test_factory_loads_docker() -> None:
    """Looking up the Docker type imports and registers its session class."""
    code = (
        "import asyncio\n"
        "from diavlos import SessionFactory, SessionType\n"
        "from diavlos.session.docker_session import DockerSession\n"
        "cls = asyncio.run(SessionFactory._get_session_class(SessionType.DOCKER))\n"
        "assert cls is DockerSession\n"
        "print('ok')"
    )
    lookup_first = (
        "import asyncio\n"
        "from diavlos import SessionFactory, SessionType\n"
        "cls = asyncio.run(SessionFactory._get_session_class('docker'))\n"
        "print(cls.__module__)"
    )

    assert _run(code) == "ok"
    assert _run(lookup_first) == "diavlos.session.docker_session"


async def test_factory_loads_docker_in_a_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """The import takes long enough to hold up the other sessions of the event loop."""
    importing: list[threading.Thread] = []
    monkeypatch.setattr(SessionFactory, "_session_classes", {})

    def import_module(_name: str) -> None:
        importing.append(threading.current_thread())
        SessionFactory._session_classes[SessionType.DOCKER] = Session

    monkeypatch.setattr("importlib.import_module", import_module)

    assert await SessionFactory._get_session_class(SessionType.DOCKER) is Session
    assert importing != [threading.main_thread()]


@pytest.mark.parametrize(
    ("statement", "name"),
    [
        ("from diavlos import DockerSession as X", "DockerSession"),
        ("from diavlos.session import DockerSession as X", "DockerSession"),
        ("from diavlos.session import DockerSessionData as X", "DockerSessionData"),
        ("from diavlos.runtime import DockerRuntime as X", "DockerRuntime"),
    ],
)
def test_docker_names_still_import(statement: str, name: str) -> None:
    """The Docker classes stay importable from the packages that exported them."""
    assert _run(f"{statement}\nprint(X.__name__)") == name


def test_unknown_attribute() -> None:
    """A lazy export does not hide a misspelled name."""
    code = (
        "import diavlos\n"
        "try:\n"
        "    diavlos.DockerSesion\n"
        "except AttributeError as exc:\n"
        "    print(exc)\n"
    )

    assert "DockerSesion" in _run(code)
