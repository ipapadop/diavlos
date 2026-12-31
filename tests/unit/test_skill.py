# SPDX-License-Identifier: Apache-2.0
"""The skill and the quick reference must match the command line, the library, and each other."""

import argparse
import ast
import contextlib
import importlib
import inspect
import io
import itertools
import json
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

import pytest

import diavlos
from diavlos import Feature, SessionStatus, cli

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "diavlos"
MAIN = SKILL / "SKILL.md"
PAGES = [*sorted(SKILL.rglob("*.md")), ROOT / "docs" / "agent-quick-reference.md"]
LARGEST_MAIN = 8_500
"""Bytes that an agent loads with the skill. Raise it only if each task needs the new text."""
MANIFESTS = [
    path.relative_to(ROOT).as_posix()
    for pattern in ("*.json", ".*-plugin/*.json", ".agents/plugins/*.json")
    for path in sorted(ROOT.glob(pattern))
]
LOADED_BY_AGENTS = (
    *("agents", "commands", "hooks", "rules", "bin"),
    *("mcp.json", ".mcp.json", "GEMINI.md", "QWEN.md"),
)
VALUES = {"SECONDS": "1", "N": "1", "$port": "1"} | dict.fromkeys(
    ("PORT", "LOCAL_PORT", "REMOTE_PORT"), "1"
)
"""Values for the placeholders that stand for a number."""


def _load(path: str) -> dict[str, Any]:
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    """Return the commands of a parser, or nothing if it has none."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


PARSER = cli.build_parser()
NAMES = _subcommands(PARSER)


def _commands(text: str) -> list[list[str]]:
    """Return the words of each command of `diavlos-cli` in the code of a page."""
    code = re.findall(r"```\w*\n(.*?)```|`([^`]+)`", text, flags=re.DOTALL)
    commands = []
    for block, inline in code:
        source = re.sub(r"\\\n", " ", block or inline)
        # A table names a command without the program, as in `status [HANDLE]`.
        if inline and inline.split()[0] in NAMES and re.search(r"[A-Z]{2}", inline):
            source = f"diavlos-cli {source}"
        for found in re.finditer(r"diavlos-cli ((?:'[^']*'|\"[^\"]*\"|[^'\"`;|)])*)", source):
            line = found[1] if inline else found[1].split("\n")[0]
            words = shlex.split(line.replace("[", " ").replace("]", " "))
            # A redirection is for the shell, not for diavlos-cli.
            commands.append(
                list(itertools.takewhile(lambda word: not re.match(r"\d?>", word), words))
            )
    return [words for words in commands if words and words[0] != "..."]


def _problem(words: list[str]) -> str | None:
    """Say why `diavlos-cli` would refuse a command, if it would."""
    parser, rest = PARSER, words
    while rest and rest[0] in (choices := _subcommands(parser)):
        parser, rest = choices[rest[0]], rest[1:]
    if not rest and parser is not PARSER:
        return None  # The text only names the command.
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors):
            parsed = PARSER.parse_args([VALUES.get(word, word) for word in words])
    except SystemExit:
        return errors.getvalue().splitlines()[-1]
    line = getattr(parsed, "command", None)
    return "an option after the handle" if line and line[0].startswith("--") else None


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
def test_commands_exist(page: Path) -> None:
    commands = _commands(page.read_text(encoding="utf-8"))

    assert commands
    assert {shlex.join(words): problem for words in commands if (problem := _problem(words))} == {}


def test_finds_a_wrong_command() -> None:
    """Without this, a mistake in the search would let every page pass."""
    text = """
    `diavlos-cli create auto /x --bind y`, `diavlos-cli launch HANDLE`,
    `diavlos-cli create auto /x --need speed`, and `diavlos-cli exec HANDLE --timeout 3 make`
    """
    problems = [_problem(words) or "" for words in _commands(text)]

    parts = ["arguments: --bind y", "invalid choice: 'launch'", "invalid choice: 'speed'"]
    parts.append("an option after the handle")
    assert len(problems) == len(parts)
    assert all(part in problem for part, problem in zip(parts, problems, strict=True)), problems


def test_errors_exist() -> None:
    """The table of errors is useful only if it quotes what Diavlos prints."""
    source = "".join(
        node.value
        for path in sorted((ROOT / "src" / "diavlos").rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    )
    text = (SKILL / "references" / "recovery.md").read_text(encoding="utf-8")
    messages = re.findall(r"`diavlos-cli: ([^`]+)`", text)

    assert len(messages) > 5
    parts = [part.strip() for message in messages for part in message.split("...")]
    assert [part for part in parts if part not in source] == []


def _first_column(page: str, title: str) -> set[str]:
    text = (SKILL / "references" / page).read_text(encoding="utf-8")
    table = text.split(f"| {title} |", 1)[1].split("\n\n", 1)[0]
    return set(re.findall(r"^\| `([\w-]+)` \|", table, re.MULTILINE))


def test_tables_name_every_status_and_feature() -> None:
    # `unknown` means that no record exists, and only the command line knows `unreachable`.
    statuses = {status.value for status in SessionStatus} - {"unknown"} | {"unreachable"}

    assert _first_column("recovery.md", "Status") == statuses
    assert _first_column("session-types.md", "`--need`") == {need.value for need in Feature}


def test_python_uses_what_the_package_exports() -> None:
    text = (SKILL / "references" / "python.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.DOTALL)
    flags = ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    nodes = [
        node for block in blocks for node in ast.walk(compile(block, "python.md", "exec", flags))
    ]
    imports = [
        node
        for node in nodes
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("diavlos")
    ]

    assert imports
    for node in imports:
        module = importlib.import_module(str(node.module))
        assert [name.name for name in node.names if not hasattr(module, name.name)] == []

    classes = [
        value for name in diavlos.__all__ if inspect.isclass(value := getattr(diavlos, name))
    ]
    for call in nodes:
        if not isinstance(call, ast.Await) or not isinstance(call.value, ast.Call):
            continue
        assert isinstance(call.value.func, ast.Attribute)  # Each await in the page is a method.
        name = call.value.func.attr
        methods = [getattr(each, name) for each in classes if hasattr(each, name)]
        used = {keyword.arg for keyword in call.value.keywords}
        assert any(used <= set(inspect.signature(method).parameters) for method in methods), name


def test_main_file_is_small_and_complete() -> None:
    text = MAIN.read_text(encoding="utf-8")
    header = text.split("---\n")[1]
    fields = dict(line.split(": ", 1) for line in header.splitlines())

    assert fields["name"] == SKILL.name
    assert len(fields["description"]) <= 1024  # The limit of the Agent Skills format.
    assert MAIN.stat().st_size <= LARGEST_MAIN
    references = {f"references/{path.name}" for path in (SKILL / "references").iterdir()}
    assert references == set(re.findall(r"\]\((references/[\w-]+\.md)\)", text))


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
def test_links_reach_a_page(page: Path) -> None:
    """The skill is installed without the repository, so it links to the rest by full address."""
    for link in re.findall(r"\]\s*\(([^)]+)\)", page.read_text(encoding="utf-8")):
        address, _, anchor = link.partition("#")
        local = re.sub(r"https://github\.com/ipapadop/diavlos/(?:blob|tree)/main/", "", address)
        target = ROOT / local if local != address else page.parent / address if address else page
        assert target.exists(), link
        if page.is_relative_to(SKILL) and local == address:
            assert target.is_relative_to(SKILL), link
        if anchor:
            titles = re.findall(r"^#+ (.+)$", target.read_text(encoding="utf-8"), re.MULTILINE)
            anchors = {re.sub(r"[^\w -]", "", title).lower().replace(" ", "-") for title in titles}
            assert anchor in anchors, link


def test_manifests_agree() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    page = (ROOT / "docs" / "agent-skill.md").read_text(encoding="utf-8")
    description = _load("plugin.json")["description"]

    assert len(MANIFESTS) > 5
    for path in MANIFESTS:
        assert f"`{path}`" in page, path
        manifest = _load(path)
        assert manifest["name"] == "diavlos", path
        if "plugins" not in manifest:
            assert manifest["version"] == project["version"], path
            assert manifest["description"] == description, path
            continue
        (plugin,) = manifest["plugins"]
        assert plugin["name"] == "diavlos", path
        assert plugin["source"] in ("./", {"source": "local", "path": "./"}), path
        assert plugin.get("description", description) == description, path


def test_the_root_has_nothing_else_that_agents_load() -> None:
    """The root of the repository is the root of the plugin."""
    assert [name for name in LOADED_BY_AGENTS if (ROOT / name).exists()] == []
