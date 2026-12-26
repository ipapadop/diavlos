# SPDX-License-Identifier: MIT
import subprocess
import sys

import pytest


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


def test_factory_loads_the_docker_backend_when_asked_for_it() -> None:
    """Looking up the Docker type imports and registers its session class."""
    code = (
        "from diavlos import SessionFactory, SessionType\n"
        "from diavlos.session.docker_session import DockerSession\n"
        "assert SessionFactory._get_session_class(SessionType.DOCKER) is DockerSession\n"
        "print('ok')"
    )
    lookup_first = (
        "from diavlos import SessionFactory, SessionType\n"
        "cls = SessionFactory._get_session_class('docker')\n"
        "print(cls.__module__)"
    )

    assert _run(code) == "ok"
    assert _run(lookup_first) == "diavlos.session.docker_session"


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


def test_unknown_package_attribute_still_raises() -> None:
    """A lazy export does not hide a misspelled name."""
    code = (
        "import diavlos\n"
        "try:\n"
        "    diavlos.DockerSesion\n"
        "except AttributeError as exc:\n"
        "    print(exc)\n"
    )

    assert "DockerSesion" in _run(code)
