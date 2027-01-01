# SPDX-License-Identifier: Apache-2.0
"""Change the version everywhere, and close the `Unreleased` section of the changelog.

It changes only files, and doesn't commit, tag, or publish. See `docs/releasing.md`.
"""

import argparse
import datetime as dt
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = (
    "plugin.json",
    "gemini-extension.json",
    ".cursor-plugin/plugin.json",
    ".kimi-plugin/plugin.json",
)
RELEASES = "https://github.com/ipapadop/diavlos"


def prepare(root: Path, new: str, date: dt.date) -> str:
    """Change the version in each file that has it.

    Args:
        root: The checkout.
        new: The new version.
        date: The date of the release.

    Returns:
        The old version.

    Raises:
        ValueError: If the version isn't newer, or a file doesn't have the expected text. No file is
            changed then.
    """
    old = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", new) or _key(new) <= _key(old):
        msg = f"{new} is not a version after {old}"
        raise ValueError(msg)
    if not re.search(
        r"^## \[Unreleased\]\n+### ", (root / "CHANGELOG.md").read_text(), re.MULTILINE
    ):
        msg = "The changelog has nothing under Unreleased"
        raise ValueError(msg)
    changes = [
        ("pyproject.toml", f'\nversion = "{old}"\n', f'\nversion = "{new}"\n'),
        ("uv.lock", f'name = "diavlos"\nversion = "{old}"', f'name = "diavlos"\nversion = "{new}"'),
        *((path, f'"version": "{old}"', f'"version": "{new}"') for path in MANIFESTS),
        ("README.md", f"**Status:** version {old}.", f"**Status:** version {new}."),
        ("SECURITY.md", f"The current version is {old}.", f"The current version is {new}."),
        ("CHANGELOG.md", "## [Unreleased]\n", f"## [Unreleased]\n\n## [{new}] - {date}\n"),
        (
            "CHANGELOG.md",
            f"[Unreleased]: {RELEASES}/compare/v{old}...HEAD\n",
            (
                f"[Unreleased]: {RELEASES}/compare/v{new}...HEAD\n"
                f"[{new}]: {RELEASES}/releases/tag/v{new}\n"
            ),
        ),
    ]
    texts: dict[str, str] = {}
    for path, before, after in changes:
        text = texts.get(path) or (root / path).read_text()
        if text.count(before) != 1:
            msg = f"{path} does not have {before.strip()!r} exactly once"
            raise ValueError(msg)
        texts[path] = text.replace(before, after)
    for path, text in texts.items():
        (root / path).write_text(text)
    return old


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def main() -> None:
    """Run the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="the new version, such as 0.2.0")
    new = parser.parse_args().version
    try:
        old = prepare(ROOT, new, dt.datetime.now(tz=dt.UTC).date())
    except ValueError as error:
        sys.exit(f"prepare_release: {error}")
    print(f"Changed {old} to {new}. Now read what still names the old version:")
    print(f"  git grep -nF {old} -- ':!uv.lock' ':!CHANGELOG.md'")


if __name__ == "__main__":
    main()
