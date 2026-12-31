<!-- SPDX-License-Identifier: Apache-2.0 -->

# Release a version

These are the steps for an agent that prepares a release. What one release must wait for is in the
issue for that release. If there is none, ask the maintainer which open issues block the release, and
create one with the blockers, the results of the upgrade test, and the open questions.
[#73](https://github.com/ipapadop/diavlos/issues/73) is an example.

**The agent prepares, and the maintainer publishes.** An agent opens the pull request and writes a
draft release. It does not merge, push a tag, or publish the release, and it changes the release
workflow only with approval. Publication starts the upload to PyPI, and a version there cannot be
replaced. Published versions stay on PyPI, so never yank or delete one, and do not suggest it.

## 1. Check that the release can start

- All blockers in the issue for the release are closed, and their fixes are on `main`.
- The linux and macos workflows pass on the last commit of `main`. Do not go on while they run.
- No open pull request changes the shape of a registry record or a public name. If one does, ask
  whether to wait for it.

If one of these is not true, report it and stop.

## 2. Pick the version

Read `Unreleased` in `CHANGELOG.md`. While Diavlos is at 0.x, new features and changed behavior need a
new minor version, and only fixes need a new patch version.

**Ask the maintainer which version to release**, and give your suggestion with the reason. Ask in each
release, even if an issue already names a version, because `main` can have changed since then. Do not
continue before the answer.

## 3. Change the version

```shell
uv run python scripts/prepare_release.py X.Y.Z
```

The script changes the version in `pyproject.toml`, `uv.lock`, the manifests for agents, `README.md`, and
`SECURITY.md`. In `CHANGELOG.md` it closes `Unreleased` with the version and the date, and updates the
links. It changes nothing if one of these files does not look as expected. If a new file has the
version, add it to the script and to `tests/release/test_package_metadata.py`, not to this page.

Then read what `git grep -nF OLD_VERSION` finds. Update what is said about the latest release, for
example in `docs/agent-skill.md` and `skills/diavlos/SKILL.md`. Keep a text that describes how the old
version behaves, such as "Version 0.1.0 has this problem".

## 4. Complete the changelog

- Compare the new section with `git log vOLD..HEAD` and with the diff, not with your memory of the work.
  Each entry must match a change in the code, and each change that a user notices needs an entry.
- The last release is the baseline. An entry for something that was both added and fixed since then is
  not needed.
- Name each security fix, and each step that an upgrade needs.
- Do not change the section of a published version.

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

Report each check with its result and the commit that you tested. If you could not run one, say so. A
later commit makes the results invalid, so run the checks again.

Then say **ready** or **blocked**. A regression, a break without a step for the upgrade, a loss of data,
or a package that does not install blocks the release. Give the evidence and what would unblock it. A
large diff or a doubt without evidence does not block it.

## 6. Open the pull request

Use the title `chore: release X.Y.Z`. The description has the reason for the version, the results of the
tests, and the steps for an upgrade. Then wait for the maintainer to merge it.

## 7. Write the draft release

After the merge, check that the merge commit has the same files as the commit that you tested, and use it
as the target. The command creates no tag, because GitHub makes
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
- Correct each step of this page that was wrong, unclear, or missing in this release.
- Close the issue for the release, if the maintainer agrees.

If the workflow fails before the upload, report the cause. The maintainer can run its failed jobs again
if the cause is outside this repository. Never move or delete a tag. If a published version is broken,
prepare a new patch version, and leave the broken one on PyPI.
