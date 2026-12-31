# SPDX-License-Identifier: Apache-2.0
import datetime as dt
import json
import re
import shutil
import tomllib
from pathlib import Path

import pytest

from scripts.prepare_release import MANIFESTS, prepare

ROOT = Path(__file__).resolve().parents[2]
UNRELEASED = "## [Unreleased]\n\n### Added\n\n- A change.\n"


def test_publishable_project_metadata() -> None:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        document = tomllib.load(stream)

    project = document["project"]
    assert project["name"] == "diavlos"
    assert project["requires-python"] == ">=3.11"
    assert project["readme"] == "README.md"
    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE"]
    assert project["authors"] == [{"name": "Yiannis Papadopoulos"}]
    assert project["maintainers"] == project["authors"]
    assert project["scripts"] == {"diavlos-cli": "diavlos.cli:main"}
    assert project["optional-dependencies"] == {"docker-ssh": ["docker[ssh]>=7.1.0"]}
    assert "ruff>=0.15.0" in document["dependency-groups"]["dev"]
    assert project["urls"] == {
        "Homepage": "https://github.com/ipapadop/diavlos",
        "Repository": "https://github.com/ipapadop/diavlos.git",
        "Issues": "https://github.com/ipapadop/diavlos/issues",
        "Guide for agents": "https://github.com/ipapadop/diavlos/blob/main/skills/diavlos/SKILL.md",
    }
    for version in ("3.11", "3.12", "3.13", "3.14"):
        assert f"Programming Language :: Python :: {version}" in project["classifiers"]
    for system in ("MacOS", "POSIX", "POSIX :: Linux"):
        assert f"Operating System :: {system}" in project["classifiers"]
    build_system = document["build-system"]
    assert build_system["build-backend"] == "uv_build"
    # Dependabot changes the versions, but an upper limit must remain.
    (requirement,) = build_system["requires"]
    assert re.fullmatch(r"uv_build>=[\d.]+,<[\d.]+", requirement)


def test_metadata_files_exist() -> None:
    assert (ROOT / "README.md").stat().st_size > 0
    assert (ROOT / "LICENSE").stat().st_size > 0


def _check_version(root: Path) -> str:
    """Compare the version in each file, and return it."""
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    packages = tomllib.loads((root / "uv.lock").read_text())["package"]

    assert [each["version"] for each in packages if each["name"] == "diavlos"] == [version]
    for manifest in MANIFESTS:
        assert json.loads((root / manifest).read_text())["version"] == version
    assert f"**Status:** version {version}." in (root / "README.md").read_text()
    assert f"The current version is {version}." in (root / "SECURITY.md").read_text()
    changelog = (root / "CHANGELOG.md").read_text()
    assert re.findall(r"^## \[(\d.*?)\]", changelog, re.MULTILINE)[0] == version
    assert f"/compare/v{version}...HEAD" in changelog
    assert f"/releases/tag/v{version}" in changelog
    return version


def test_version_is_the_same_everywhere() -> None:
    _check_version(ROOT)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    names = ("pyproject.toml", "uv.lock", "README.md", "SECURITY.md", "CHANGELOG.md", *MANIFESTS)
    for name in names:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / name, tmp_path / name)
    changelog = tmp_path / "CHANGELOG.md"  # It has no changes right after a release.
    text = re.sub(r"## \[Unreleased\]\n+(### Added\n)?", UNRELEASED, changelog.read_text())
    changelog.write_text(text)
    return tmp_path


def test_a_release_changes_the_version_everywhere(checkout: Path) -> None:
    prepare(checkout, "99.0.0", dt.date(2030, 1, 2))

    assert _check_version(checkout) == "99.0.0"
    changelog = (checkout / "CHANGELOG.md").read_text()
    assert "## [Unreleased]\n\n## [99.0.0] - 2030-01-02\n\n### Added\n\n- A change.\n" in changelog


@pytest.mark.parametrize("version", ["0.0.1", "v99.0.0", "99.0"])
def test_a_release_needs_a_later_version(checkout: Path, version: str) -> None:
    with pytest.raises(ValueError, match="is not a version after"):
        prepare(checkout, version, dt.date(2030, 1, 2))


def test_a_failed_release_changes_no_file(checkout: Path) -> None:
    (checkout / "SECURITY.md").write_text("No version\n")
    before = (checkout / "pyproject.toml").read_text()

    with pytest.raises(ValueError, match=r"SECURITY\.md does not have"):
        prepare(checkout, "99.0.0", dt.date(2030, 1, 2))

    assert (checkout / "pyproject.toml").read_text() == before
