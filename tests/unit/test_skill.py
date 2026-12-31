# SPDX-License-Identifier: Apache-2.0
"""The skill and the quick reference must match the command line, the library, and each other."""

import argparse
import ast
import importlib
import json
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

import pytest

from diavlos import cli

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "diavlos"
MAIN = SKILL / "SKILL.md"
PAGES = [*sorted(SKILL.rglob("*.md")), ROOT / "docs" / "agent-quick-reference.md"]
LARGEST_MAIN = 8_500
"""Bytes that an agent loads with the skill. Raise it only if each task needs the new text."""
MANIFESTS = [
    "plugin.json",
    "gemini-extension.json",
    ".cursor-plugin/plugin.json",
    ".kimi-plugin/plugin.json",
]
MARKETPLACES = [".claude-plugin/marketplace.json", ".cursor-plugin/marketplace.json"]


def _load(path: str) -> dict[str, Any]:
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    """Return the commands of a parser, or nothing if it has none."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _commands(text: str) -> list[list[str]]:
    """Return the words of each command of `diavlos-cli` in the code of a page."""
    code = re.findall(r"```\w*\n(.*?)```|`([^`]+)`", text, flags=re.DOTALL)
    commands = []
    for block, inline in code:
        source = re.sub(r"\\\n", " ", block or inline)
        names = _subcommands(cli.build_parser())
        # A table names a command without the program, as in `status [HANDLE]`.
        if inline and inline.split()[0] in names and re.search(r"[A-Z]{2}", inline):
            source = f"diavlos-cli {source}"
        for found in re.finditer(r"diavlos-cli ((?:'[^']*'|\"[^\"]*\"|[^'\"`;|)])*)", source):
            line = found[1] if inline else found[1].split("\n")[0]
            commands.append(shlex.split(line.replace("[", " ").replace("]", " ")))
    return [words for words in commands if words and words[0] != "..."]


def _problem(words: list[str]) -> str | None:
    """Say what `diavlos-cli` would not know in a command, if anything."""
    parser = cli.build_parser()
    while words and (choices := _subcommands(parser)):
        if words[0] not in choices:
            return f"unknown command {words[0]}"
        parser = choices[words[0]]
        words = words[1:]
    options = [word for word in words if word.startswith("--")]
    unknown = [option for option in options if option not in parser._option_string_actions]
    return f"unknown options {unknown}" if unknown else None


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
def test_commands_exist(page: Path) -> None:
    commands = _commands(page.read_text(encoding="utf-8"))

    assert commands
    assert {shlex.join(words): _problem(words) for words in commands if _problem(words)} == {}


def test_finds_a_wrong_command() -> None:
    """Without this, a mistake in the search would let every page pass."""
    commands = _commands("`diavlos-cli create auto /x --bind y` and `diavlos-cli launch HANDLE`")

    assert [_problem(words) for words in commands] == [
        "unknown options ['--bind']",
        "unknown command launch",
    ]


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


def test_python_uses_what_the_package_exports() -> None:
    text = (SKILL / "references" / "python.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.DOTALL)
    flags = ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    imports = [
        node
        for block in blocks
        for node in ast.walk(compile(block, "python.md", "exec", flags))
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("diavlos")
    ]

    assert imports
    for node in imports:
        module = importlib.import_module(str(node.module))
        assert [name.name for name in node.names if not hasattr(module, name.name)] == []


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
    manifests = [_load(path) for path in MANIFESTS]
    entries = [_load(path)["plugins"] for path in MARKETPLACES]

    for manifest in manifests:
        assert (manifest["name"], manifest["version"]) == ("diavlos", project["version"])
    for entry in entries:
        assert entry == [
            {"name": "diavlos", "source": "./", "description": manifests[0]["description"]}
        ]
    (codex,) = _load(".agents/plugins/marketplace.json")["plugins"]
    assert (codex["name"], codex["source"]) == ("diavlos", {"source": "local", "path": "./"})
    assert {manifest["description"] for manifest in manifests} == {manifests[0]["description"]}
