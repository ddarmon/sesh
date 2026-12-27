---
name: release
description: Cut a sesh release — derive the version bump from commit prefixes since the last tag, bump pyproject.toml + src/sesh/__init__.py in sync, run the tests, tag, and draft the GitHub release. Use when the user wants to cut/ship/publish a release or bump the version.
---

# Cut a sesh release

Releases use an **aggregate-per-release** version bump (see the Versioning
section of `CLAUDE.md`): individual PRs don't bump the version; the bump
happens once here, covering everything merged to `main` since the last
`vX.Y.Z` tag.

Follow these steps. Stop and report if any precheck fails.

## 1. Prechecks

```bash
git rev-parse --abbrev-ref HEAD      # must be: main
git status --porcelain               # must be empty (clean tree)
git fetch origin --tags
git pull --ff-only origin main       # main must fast-forward cleanly
```

If not on `main`, the tree is dirty, or the pull isn't a clean
fast-forward, stop and tell the user.

## 2. Determine the bump from commit prefixes

```bash
LAST=$(git tag --sort=-v:refname | head -1)   # e.g. v0.17.0
git log --oneline "$LAST"..HEAD
```

Read the prefixes of the commits in that range and decide:

- any `[FEATURE]` in the range → **minor** bump (X.**Y+1**.0)
- else any `[BUGFIX]` → **patch** bump (X.Y.**Z+1**)
- else (only `[CHORE]`/`[DOCS]`) → there's nothing release-worthy; ask the
  user whether to release at all (default: don't).

Compute the new version from the current version in `pyproject.toml`.

## 3. Confirm with the user

Show: last tag, the new version, the bump type + why (e.g. "minor — range
contains [FEATURE]"), and the commit list grouped by prefix. **Wait for the
user to confirm** before changing anything.

Say that the confirmation also covers what a release needs afterwards: if
pi-pulse has to accept the new version, a pull request there and its merge
(steps 6 and 9), and installing the release on this machine and the others
that have a checkout (step 9).

## 4. Bump version files and refresh the lock (keep in sync)

Edit the `version = "X.Y.Z"` line in `pyproject.toml` and the
`__version__ = "X.Y.Z"` line in `src/sesh/__init__.py` to the new version,
then run:

```bash
uv lock
```

Verify the editable `sesh` package entry in `uv.lock` has the same version.
All three files must agree; do not hand-edit the generated lockfile.

## 5. Test

```bash
uv run pytest -q tests
```

Abort the release (revert the version edits) if anything fails.

## 6. Check the programs that use sesh

pi-pulse calls sesh's private functions and accepts one exact version;
sesh-panel runs its commands. Try both with the new code, before tagging:

```bash
.claude/skills/release/check_downstream.sh
```

It installs the last tag and this checkout in a temporary folder, runs
pi-pulse's collector tests and sesh-panel's lookups with the new one, and
compares what pi-pulse reads from the real session archive with each. It
prints one line per check and takes about half a minute. A missing sibling
checkout is reported and skipped; that is fine.

- **`BROKEN`**: find the cause and stop the release until it is fixed. Fix
  sesh if it broke something by accident. If the change was intended, fix
  the other project in a pull request there and run the check again.
- **`explain each difference`**: compare `old.md` with `new.md` in the folder
  it names, and match every kind of difference to a change in this release.
  If one is unexplained, or sessions are missing, stop and ask the user. Do
  not update the version in pi-pulse to get past it. The folder holds
  private session text: quote none of it in a commit or pull request, and
  delete it when done.
- **`change BATCH_VERSION`**: once nothing is broken and the differences are
  explained, change it in a separate worktree of pi-pulse, along with the
  version in its `README.md` and in the collector's docstring. Open a
  `[CHORE]` pull request there and leave it unmerged until step 9: merged
  early, it would refuse the sesh that is still installed.

## 7. Commit, push, tag

```bash
git add pyproject.toml src/sesh/__init__.py uv.lock
git commit -m "[CHORE] Release vX.Y.Z"
git push origin main
git tag vX.Y.Z
git push origin vX.Y.Z
```

The `check_release_version` PreToolUse hook runs on the `git tag` /
`gh release create` step and will block if the source version files disagree
or the version wasn't bumped past the last tag — that's the safety net, not
a problem to work around. Before tagging, also verify `uv.lock` contains the
same editable-package version.

## 8. Draft the GitHub release

Build notes from the commit range, grouped by prefix (Features /
Bug fixes / Chores), then:

```bash
gh release create vX.Y.Z --title vX.Y.Z --notes "<grouped changelog>"
```

## 9. Update pi-pulse and every machine

Do these together, so that pi-pulse does not run with a version it refuses.
If its `pulse.sh` is running (`pgrep -f pulse.sh`), wait for it to finish.

1. Merge the pi-pulse pull request from step 6, if there is one, and
   fast-forward its checkout.
2. Install the release here and over ssh on the machines in `~/.ssh/config`
   that have a checkout. Add `--dry-run` to see what it would do.

    ```bash
    .claude/skills/release/update_machines.sh X.Y.Z
    ```

    `NOT UPDATED` means that a machine was left as it was. Report it; do not
    discard changes or switch branches there without asking.
3. In the pi-pulse checkout, run its collector tests with the installed sesh.
   They fail if the versions disagree.

    ```bash
    uv run python -m unittest tests.test_collect_sesh
    ```

## 10. Report

Tell the user the new version, the tag, the release URL, the result for each
program in step 6, and the version on each machine.

---

**Notes**

- If `main` is branch-protected and the direct `git push origin main` in
  step 7 is rejected, instead create a `chore/release-vX.Y.Z` branch with
  the bump commit, open a `[CHORE]` PR, and (after it merges) do the tag +
  `gh release create` on `main`.
- Prefix convention: `[FEATURE]` (minor), `[BUGFIX]` (patch),
  `[CHORE]`/`[DOCS]` (no bump). Use `[BUGFIX]`, not `[FIX]`.
