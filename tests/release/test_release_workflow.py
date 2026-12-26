# SPDX-License-Identifier: MIT
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_release_workflow_build_and_publish_contract() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text()

    for required in (
        "release:",
        "types: [published]",
        "startsWith(github.event.release.tag_name, 'v')",
        "ref: ${{ github.event.release.tag_name }}",
        'version: "0.12.9"',
        "uv sync --locked",
        "uses: $/.github/workflows/quality.yml",
        "needs: quality",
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
