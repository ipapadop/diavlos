# SPDX-License-Identifier: Apache-2.0
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_release_workflow_contract() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text()

    for required in (
        "release:",
        "types: [published]",
        "startsWith(github.event.release.tag_name, 'v')",
        "ref: ${{ github.event.release.tag_name }}",
        'version: "0.12.9"',
        "uv sync --locked",
        "uses: $/.github/workflows/linux.yml",
        "uses: $/.github/workflows/macos.yml",
        "needs: [linux, macos]",
        "enable-cache: false",
        "uv build --no-sources",
        "uv run twine check --strict",
        "py.typed",
        "from diavlos import Diavlos",
        "python-package-distributions",
        "dist/*.whl",
        "dist/*.tar.gz",
        "environment:",
        "name: pypi",
        "id-token: write",
        "pypa/gh-action-pypi-publish@",
    ):
        assert required in workflow
    assert "PYPI_API_TOKEN" not in workflow
    assert "secrets." not in workflow
    upload_step = workflow.split("- name: Store validated distributions", maxsplit=1)[1].split(
        "- name:", maxsplit=1
    )[0]
    assert "path: dist/" not in upload_step
    assert "dist/*.whl" in upload_step
    assert "dist/*.tar.gz" in upload_step


def test_unlocked_code_cannot_reach_published_files() -> None:
    """The smoke test installs unlocked dependencies, so it must not run in the build job."""
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    build, rest = workflow.split("  smoke-test:\n", maxsplit=1)
    smoke, publish = rest.split("  publish-to-pypi:\n", maxsplit=1)

    assert "uv pip install" not in build
    assert "uv pip install" in smoke
    assert "upload-artifact" not in smoke
    assert "needs: [build-and-verify, smoke-test]" in publish
