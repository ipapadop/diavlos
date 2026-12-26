# SPDX-License-Identifier: Apache-2.0
import json
import os

import pytest

from diavlos.manifest import resolve_manifest


def test_manifest_resolve_relative_paths(tmp_path) -> None:
    manifest_path = tmp_path / "manifest.json"
    data = [{"src": "local.txt", "dest": "/remote/local.txt"}]
    manifest_path.write_text(json.dumps(data))

    resolved = resolve_manifest(manifest_path, None, {})

    assert resolved[0].src == str(tmp_path / "local.txt")
    assert resolved[0].dest == "/remote/local.txt"


def test_manifest_variable_substitution(tmp_path) -> None:
    manifest_path = tmp_path / "manifest.json"
    data = [{"src": "$TEST_VAR/file.txt", "dest": "{home}/file.txt"}]
    manifest_path.write_text(json.dumps(data))

    os.environ["TEST_VAR"] = "/env/path"
    resolved = resolve_manifest(str(manifest_path), None, {"home": "/remote/home"})

    assert resolved[0].src == "/env/path/file.txt"
    assert resolved[0].dest == "/remote/home/file.txt"


def test_manifest_absolute_paths(tmp_path) -> None:
    manifest_path = tmp_path / "manifest.json"
    data = [{"src": "/absolute/path.txt", "dest": "relative/dest.txt"}]
    manifest_path.write_text(json.dumps(data))

    resolved = resolve_manifest(str(manifest_path), None, {})

    assert resolved[0].src == "/absolute/path.txt"
    assert resolved[0].dest == "relative/dest.txt"


def test_base_path(tmp_path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps([{"src": "local.txt", "dest": "/remote/local.txt"}]))

    resolved = resolve_manifest(manifest_path, tmp_path / "base", {})

    assert resolved[0].src == str(tmp_path / "base" / "local.txt")


def test_manifest_malformed_formatting(tmp_path) -> None:
    manifest_path = tmp_path / "manifest.json"
    data = [{"src": "file_{unmatched.txt", "dest": "dest_{missing}.txt"}]
    manifest_path.write_text(json.dumps(data))

    resolved = resolve_manifest(str(manifest_path), None, {})

    # Should pass through unchanged if formatting fails
    assert "file_{unmatched.txt" in resolved[0].src
    assert resolved[0].dest == "dest_{missing}.txt"


def test_positional_placeholder(tmp_path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps([{"src": "/a.txt", "dest": "/dest/{0}.txt"}]))

    resolved = resolve_manifest(str(manifest_path), None, {"home": "/remote/home"})

    assert resolved[0].dest == "/dest/{0}.txt"


@pytest.mark.parametrize(
    "placeholder", ["{home.x}", "{home[x]}", "{home:>40}", "{home!r}", "{a b}"]
)
def test_malformed_placeholder(tmp_path, placeholder: str) -> None:
    """Only `{name}` is a placeholder, so other braces do not stop the ones that are."""
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps([{"src": "/a", "dest": f"{{home}}/{placeholder}"}]))

    resolved = resolve_manifest(manifest_path, None, {"home": "/remote/home"})

    assert resolved[0].dest == f"/remote/home/{placeholder}"


def test_doubled_braces(tmp_path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps([{"src": "/a", "dest": "/d/{{home}}"}]))

    resolved = resolve_manifest(manifest_path, None, {"home": "/remote/home"})

    assert resolved[0].dest == "/d/{home}"


def test_independent_fields(tmp_path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps([{"src": "/{home}/a.txt", "dest": "/dest/{0}.txt"}]))

    resolved = resolve_manifest(str(manifest_path), None, {"home": "remote"})

    assert resolved[0].src == "/remote/a.txt"
    assert resolved[0].dest == "/dest/{0}.txt"


def test_manifest_invalid_json(tmp_path) -> None:
    manifest_path = tmp_path / "invalid.json"
    manifest_path.write_text("not a json")

    with pytest.raises(ValueError, match="Invalid JSON"):
        resolve_manifest(str(manifest_path), None, {})


def test_manifest_missing_file() -> None:
    with pytest.raises(ValueError, match="Could not read manifest file"):
        resolve_manifest("/non/existent/path.json", None, {})


def test_manifest_unreadable_directory(tmp_path) -> None:
    with pytest.raises(ValueError, match="Could not read manifest file"):
        resolve_manifest(tmp_path, None, {})


def test_manifest_invalid_schema(tmp_path) -> None:
    manifest_path = tmp_path / "invalid_schema.json"

    # Not a list
    manifest_path.write_text(json.dumps({"src": "a", "dest": "b"}))
    with pytest.raises(ValueError, match="must contain a list"):
        resolve_manifest(str(manifest_path), None, {})

    # Missing keys
    manifest_path.write_text(json.dumps([{"only_src": "a"}]))
    with pytest.raises(ValueError, match="must be a dictionary with 'src' and 'dest' keys"):
        resolve_manifest(str(manifest_path), None, {})


@pytest.mark.parametrize(
    "mapping",
    [{"src": 1, "dest": "b"}, {"src": "a", "dest": None}, {"src": ["a"], "dest": ["b"]}],
)
def test_manifest_rejects_non_string_paths(tmp_path, mapping) -> None:
    """A non-string path is reported as a manifest error, not an expansion crash."""
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps([mapping]))

    with pytest.raises(ValueError, match="must have string 'src' and 'dest' values"):
        resolve_manifest(manifest_path, None, {})


@pytest.mark.parametrize("src", ["", "$DIAVLOS_TEST_EMPTY", "{empty}"])
def test_manifest_rejects_empty_source(tmp_path, monkeypatch: pytest.MonkeyPatch, src: str) -> None:
    """An empty source would copy the whole directory of the manifest."""
    monkeypatch.setenv("DIAVLOS_TEST_EMPTY", "")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps([{"src": src, "dest": "/x"}]))

    with pytest.raises(ValueError, match="empty 'src'"):
        resolve_manifest(manifest_path, None, {"empty": ""})
