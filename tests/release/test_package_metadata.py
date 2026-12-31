# SPDX-License-Identifier: Apache-2.0
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_publishable_project_metadata() -> None:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        document = tomllib.load(stream)

    project = document["project"]
    assert project["name"] == "diavlos"
    assert project["version"] == "0.1.0"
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
