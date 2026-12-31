# SPDX-License-Identifier: Apache-2.0
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_linux_workflow_contract() -> None:
    workflow = (ROOT / ".github/workflows/linux.yml").read_text()

    for required in (
        "pull_request:",
        "push:",
        "contents: read",
        'python-version: "3.11"',
        'version: "0.12.9"',
        "uv sync --locked",
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run pyright",
        "uv run pytest -q",
        "uv build --no-sources",
        "workflow_call:",
        "uv run codespell",
        "uv run zizmor",
        "--resolution lowest-direct",
        "docker.from_env().ping()",
        "uv run twine check --strict",
        "py.typed",
    ):
        assert required in workflow
    assert "id-token: write" not in workflow
    for version in ("3.11", "3.12", "3.13", "3.14"):
        assert f'"{version}"' in workflow


def test_macos_workflow_contract() -> None:
    workflow = (ROOT / ".github/workflows/macos.yml").read_text()

    for required in (
        "pull_request:",
        "push:",
        "workflow_call:",
        "contents: read",
        'python-version: "3.14"',
        "uv sync --locked",
        "uv run pytest -q",
        '--run-integration -m "integration and not docker and not screen"',
        "if: github.event_name != 'release'",
        "! grep '^SKIPPED'",
    ):
        assert required in workflow
    assert "id-token: write" not in workflow


def test_actions_are_pinned() -> None:
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for action in re.findall(r"uses:\s*(\S+)", path.read_text()):
            if action.startswith("$/"):  # a workflow of this repository, at the same commit
                continue
            assert re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+@[0-9a-f]{40}", action), (path.name, action)
