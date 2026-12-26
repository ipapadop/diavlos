# SPDX-License-Identifier: MIT
"""How Diavlos behaves as a library in the logging of its host application."""

import ast
import subprocess
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "diavlos"
CONFIGURATION = {"basicConfig", "addHandler", "setLevel", "disable", "dictConfig", "fileConfig"}
APPLICATION = SRC_ROOT / "cli.py"
UNSAFE_KEYWORDS = {"exc_info", "stack_info", "extra"}
ROOT_LOGGING = {"debug", "info", "warning", "error", "exception", "critical", "log"}


def _python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)


def test_an_application_without_logging_sees_nothing() -> None:
    result = _python(
        "import logging, diavlos; logging.getLogger('diavlos.session').warning('unwanted')"
    )

    assert (result.stdout, result.stderr) == ("", "")


def test_an_application_receives_records_through_its_own_configuration() -> None:
    result = _python(
        "import logging, diavlos; logging.basicConfig(format='%(name)s|%(message)s'); "
        "logging.getLogger('diavlos.session').warning('wanted')"
    )

    assert result.stderr == "diavlos.session|wanted\n"


def test_importing_diavlos_configures_only_a_null_handler() -> None:
    result = _python(
        "import logging, diavlos; package = logging.getLogger('diavlos'); "
        "print([type(h).__name__ for h in package.handlers], package.level, package.propagate, "
        "logging.getLogger().handlers)"
    )

    assert result.stdout == "['NullHandler'] 0 True []\n"


def _violations(path: Path) -> list[str]:
    """Return each use of logging that configures it, or that could expose a command.

    The traceback of a failed command, or of an error the caller is handling, shows the command.
    """
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        name = node.func.attr
        owner = node.func.value.id if isinstance(node.func.value, ast.Name) else None
        on_module, on_logger = owner == "logging", owner == "logger"
        keywords = {keyword.arg for keyword in node.keywords}
        named_for_module = [ast.unparse(argument) for argument in node.args] == ["__name__"]
        if (
            (name in CONFIGURATION and path not in {SRC_ROOT / "__init__.py", APPLICATION})
            or (on_module and name in ROOT_LOGGING)
            or (on_module and name == "getLogger" and not named_for_module and path != APPLICATION)
            or (on_logger and (name == "exception" or keywords & UNSAFE_KEYWORDS))
        ):
            found.append(f"{path.relative_to(SRC_ROOT)}:{node.lineno} {ast.unparse(node)}")
    return found


def test_modules_log_without_configuration_or_tracebacks() -> None:
    assert [found for path in sorted(SRC_ROOT.rglob("*.py")) for found in _violations(path)] == []
