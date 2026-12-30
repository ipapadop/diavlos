# SPDX-License-Identifier: Apache-2.0
import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "diavlos"

LAZY_EXPORTERS = {
    Path("src/diavlos/__init__.py"),
    Path("src/diavlos/runtime/__init__.py"),
    Path("src/diavlos/session/__init__.py"),
}
"""Packages that type a lazily imported Docker class for checkers, and only there."""


def _uses_type_checking(node: ast.AST) -> bool:
    """Return whether a node names `typing.TYPE_CHECKING`, imported either way."""
    if (
        isinstance(node, ast.ImportFrom)
        and node.module == "typing"
        and any(alias.name == "TYPE_CHECKING" for alias in node.names)
    ):
        return True
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "TYPE_CHECKING"
        and isinstance(node.value, ast.Name)
        and node.value.id == "typing"
    )


def test_no_type_checking_blocks() -> None:
    violations = []

    for path in sorted(SRC_ROOT.rglob("*.py")):
        if path.relative_to(SRC_ROOT.parents[1]) in LAZY_EXPORTERS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        violations.extend(
            f"{path.relative_to(SRC_ROOT.parents[1])}:{node.lineno}"
            for node in ast.walk(tree)
            if _uses_type_checking(node)
        )

    assert violations == []


def test_lazy_exports_are_hidden_from_checkers() -> None:
    """A module `__getattr__` that a checker sees makes every misspelled name exist."""
    for path in LAZY_EXPORTERS:
        tree = ast.parse((SRC_ROOT.parents[1] / path).read_text(encoding="utf-8"))
        guarded = [
            node.name
            for block in tree.body
            if isinstance(block, ast.If) and ast.unparse(block.test) == "not TYPE_CHECKING"
            for node in block.body
            if isinstance(node, ast.FunctionDef)
        ]

        assert guarded == ["__getattr__"], path


def test_type_checking_detection(tmp_path) -> None:
    """The check sees `typing.TYPE_CHECKING` as well as a direct import of it."""
    sources = [
        "from typing import TYPE_CHECKING",
        "import typing\nif typing.TYPE_CHECKING:\n    pass\n",
    ]

    for source in sources:
        tree = ast.parse(source)
        assert any(_uses_type_checking(node) for node in ast.walk(tree))

    assert not any(_uses_type_checking(node) for node in ast.walk(ast.parse("import typing")))


BLOCKING_CALLS = {
    ("subprocess", "run"),
    ("subprocess", "call"),
    ("subprocess", "check_call"),
    ("subprocess", "check_output"),
    ("subprocess", "Popen"),
    ("time", "sleep"),
}
"""Calls that stop every session of the event loop while one of them waits."""

BLOCKING_USERS = {Path("src/diavlos/registry/file.py")}
"""A change of the registry is synchronous, so it cannot await the lock of the file."""

THREAD_MODULES = {"threading", "concurrent.futures"}
THREAD_USERS = {Path("src/diavlos/concurrency.py")}
"""The Docker SDK cannot give up an `exec` it waits for, so one module runs it in a thread."""


def _blocks_the_event_loop(node: ast.AST) -> bool:
    """Return whether a node names a blocking call, as an attribute or a direct import."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return (node.value.id, node.attr) in BLOCKING_CALLS
    return isinstance(node, ast.ImportFrom) and any(
        (node.module, alias.name) in BLOCKING_CALLS for alias in node.names
    )


def _imports_threads(node: ast.AST) -> bool:
    """Return whether a node imports a module that starts threads."""
    if isinstance(node, ast.Import):
        return any(alias.name in THREAD_MODULES for alias in node.names)
    return isinstance(node, ast.ImportFrom) and node.module in THREAD_MODULES


def test_source_waits_only_on_the_event_loop() -> None:
    """Work that waits is awaited, or handed to `concurrency.call_in_thread` when it blocks."""
    violations = []

    for path in sorted(SRC_ROOT.rglob("*.py")):
        relative = path.relative_to(SRC_ROOT.parents[1])
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        violations.extend(
            f"{relative}:{node.lineno}"
            for node in ast.walk(tree)
            if (relative not in BLOCKING_USERS and _blocks_the_event_loop(node))
            or (relative not in THREAD_USERS and _imports_threads(node))
        )

    assert violations == []


def test_blocking_detection() -> None:
    blocking = [
        "import subprocess\nsubprocess.run(['true'])",
        "import time\ntime.sleep(1)",
        "from time import sleep",
        "from subprocess import Popen",
    ]
    threads = ["import threading", "from concurrent.futures import ThreadPoolExecutor"]
    allowed = "import subprocess\nimport time\nsubprocess.DEVNULL\ntime.monotonic()"

    for source in blocking:
        assert any(_blocks_the_event_loop(node) for node in ast.walk(ast.parse(source)))
    for source in threads:
        assert any(_imports_threads(node) for node in ast.walk(ast.parse(source)))
    assert not any(
        _blocks_the_event_loop(node) or _imports_threads(node)
        for node in ast.walk(ast.parse(allowed))
    )
