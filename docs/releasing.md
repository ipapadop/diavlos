<!-- SPDX-License-Identifier: Apache-2.0 -->

# Release a version

These are the steps for an agent that prepares a release. What one release must wait for is in the
issue for that release.

**The agent prepares, and the maintainer publishes.** An agent opens the pull request and writes a
draft release. It does not merge, push a tag, publish the release, or yank a version. Publication
starts the upload to PyPI, and a version there cannot be replaced.

## 1. Check that the release can start

- All blockers in the issue for the release are closed, and their fixes are on `main`.
- The linux and macos workflows pass on the last commit of `main`.
- No open pull request changes the shape of a registry record or a public name. If one does, ask
  whether to wait for it.

If one of these is not true, report it and stop.

## 2. Pick the version

Read `Unreleased` in `CHANGELOG.md`. While Diavlos is at 0.x, new features and changed behavior need a
new minor version, and only fixes need a new patch version. Name the version and the reason in the
pull request.

## 3. Change the version

Run `uv version X.Y.Z`, which changes `pyproject.toml` and `uv.lock`. Then change the rest by hand:

| File | Change |
|---|---|
| `plugin.json`, `gemini-extension.json`, `.cursor-plugin/plugin.json`, `.kimi-plugin/plugin.json` | `version` |
| `README.md` | The version under **Status** |
| `SECURITY.md` | The version under **Supported versions** |
| `CHANGELOG.md` | See [the changelog](#4-complete-the-changelog) |
| `docs/agent-skill.md`, `skills/diavlos/SKILL.md` | What they say about the latest release, and how to install it |

The tests fail if a version in this table differs from that of the package, except in the last row.
Find the rest with `git grep -nF OLD_VERSION`. Keep a text that describes how the old version behaves,
such as "Version 0.1.0 has this problem".

## 4. Complete the changelog

- Rename `Unreleased` to `[X.Y.Z] - YYYY-MM-DD`, and put an empty `Unreleased` above it.
- At the end of the file, add the link of the new version, and let `Unreleased` compare with its tag.
- Compare the section with `git log vOLD..main`. Each change that a user notices has one entry. An entry
  for something that was both added and fixed since the last release is not needed.
- Name each security fix, and each step that an upgrade needs.

## 5. Test the release

1. Run each check under [Verification](../AGENTS.md#verification), and `uv build --no-sources`.
2. Run `uv run twine check --strict dist/*`.
3. Run the [integration tests](integration-testing.md), or link to a run of them on `main`.
4. Test an upgrade. In an environment of its own, install the last release from PyPI. With a new
   `DIAVLOS_REGISTRY`, create a session of each type and start a job in it. Then use the new version on
   the same registry: `list`, `exec`, `wait`, and `terminate`. Each failure needs an entry in the
   changelog that says what to do.
5. Install the new wheel in an empty environment, and run the [common
   path](../skills/diavlos/SKILL.md#the-common-path) of the skill with it.

Report each check with its result. If you could not run one, say so.

## 6. Open the pull request

Use the title `chore: release X.Y.Z`. The description has the reason for the version, the results of the
tests, and the steps for an upgrade. Then wait for the maintainer to merge it.

## 7. Write the draft release

After the merge, use the merge commit as the target. The command creates no tag, because GitHub makes
the tag when the maintainer publishes:

```shell
gh api repos/ipapadop/diavlos/releases -f tag_name=vX.Y.Z -f name=vX.Y.Z \
  -f target_commitish=COMMIT -F draft=true -F body=@notes.md
```

The notes start with the command to install, then the security fixes, then the steps for an upgrade, and
then the changelog section. Links to pages use the tag, as in `blob/vX.Y.Z/docs/cli.md`.

Give the maintainer the link of the draft and what they must decide, and stop.

## 8. Check what was published

After the maintainer publishes, the [release workflow](../.github/workflows/release.yml) runs the tests
again and uploads the files. Then:

- Install the version from PyPI in an empty environment, and run `diavlos-cli --help`.
- Install the skill with one command from [Agent skill](agent-skill.md#install-it).
- Close the issue for the release, if the maintainer agrees.

If the workflow fails before the upload, report the cause. If a published version is broken, prepare a
new patch version. Only the maintainer decides whether to yank one.
