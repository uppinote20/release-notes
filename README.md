# release-notes

Two reusable GitHub Actions workflows that keep a repository's release notes:

- **`draft.yml`**: when a PR is merged, Claude writes one release note entry for it, and the entry is added to the
  draft of the next release.
- **`publish.yml`**: when a release tag is pushed, the draft that belongs to that tag is published under it.

## Use

`.github/workflows/release-drafter.yml` needs the secret `CLAUDE_CODE_OAUTH_TOKEN`:

```yaml
name: Release Notes Drafter
on:
  push:
    branches: [main]
jobs:
  notes:
    permissions:
      contents: write
      pull-requests: read
    uses: uppinote20/release-notes/.github/workflows/draft.yml@v1
    with:
      tracks: v0.1.0
    secrets:
      CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
```

A push that is not the merge of a PR, such as a version bump, ends without a note.

`.github/workflows/release.yml`:

```yaml
name: Publish Release
on:
  push:
    tags: ["v*"]
jobs:
  release:
    permissions:
      contents: write
      pull-requests: read
    uses: uppinote20/release-notes/.github/workflows/publish.yml@v1
```

`tracks` is the first tag the repository should get. Its letters are the tag prefix, and its number is the first
version and how many parts versions have: `0.1.0` for tags without a prefix, `v0.1.0.0` for a fork that tracks an
upstream X.Y.Z plus its own build number.

### Pull requests from forks

On `push`, a merged PR gets its note whoever wrote it. A PR from a fork is credited, and an author's first one is added
to GitHub's usual section:

```
- Fix the clock (#12)              a branch of the repository
- Fix the clock by @octocat (#12)  a fork

## New Contributors
* @octocat made their first contribution in https://github.com/o/r/pull/12
```

This is safe because the merge comes first: the run checks out what is on the branch by then, and runs none of it.

`draft.yml` also accepts the older trigger, `pull_request: {types: [closed]}`. It starts no run for a direct push, which
saves minutes in a private repository, but the run for a fork's PR has no secrets: it ends with a warning and no note.
Do not use `pull_request_target`, which GitHub blocks in public repositories.

A run looks at the last commit of its push, so a PR has no note when

- it was merged on your own computer and pushed with commits after it,
- its merge or squash message has `[skip ci]`, with which GitHub starts no run, or
- Dependabot merged it itself, since such a run has no secrets and fails.

### Which runner

The jobs run on `ubuntu-latest`. To run them on a runner of your own, set the variable `LIGHT_RUNNER` in the calling
repository to its labels, as JSON. Delete the variable to go back.

```
gh variable set LIGHT_RUNNER --body '["self-hosted","my-box"]'
```

The runner needs `git`, `gh`, `python3`, `curl` and `openssl`. Only do this in a private repository whose contributors you
trust: a runner that keeps its files between jobs also runs their code, and these jobs hold the Claude token and a token
that can edit releases.

### Files, builds and checks

Keep the repository's own jobs, and call `publish.yml` after them. Files travel as artifacts of the same run, and need
different names, since a release holds one file per name:

```yaml
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: make dist
      - uses: actions/upload-artifact@v7
        with:
          name: dist
          path: dist/*
  release:
    needs: build
    permissions:
      contents: write
      pull-requests: read
    uses: uppinote20/release-notes/.github/workflows/publish.yml@v1
    with:
      artifacts: dist # or a glob, "app-*", when a matrix uploads one artifact per target
```

### Several products in one repository

Give each product its own tag prefix, and tell Claude how to choose:

```yaml
    uses: uppinote20/release-notes/.github/workflows/draft.yml@v1
    with:
      tracks: v0.1.0 mobile-v1.0.0
      track-guide: |
        - Files under mobile/ belong to `mobile-v`, everything else to `v`.
        - A PR that changes both gets one entry in each.
```

#### When the folders decide

If each product has its own folders, list them, and Claude no longer chooses:

```yaml
    uses: uppinote20/release-notes/.github/workflows/draft.yml@v1
    with:
      tracks: shop/v1.0.0 admin/v1.0.0
      track-paths: |
        shop/v: shop/
        admin/v: admin/ store/admin/
        none: core/ docs/ store/ .github/ .gitignore
```

- Each track a changed file belongs to must get an entry, and no other track may. A moved file counts in both places.
- A PR that only changes paths under `none` gets no notes: Claude does not run, and the run says so. An entry that is
  empty or missing is still an error, so a failed Claude job never looks like such a PR.
- A path that is on no line, such as the folder of a new product, is an error when nothing else in the PR has a track,
  and a warning otherwise. A re-run keeps the old list, so add that PR's entry by hand.
- Write files and folders from the top of the repository, without globs; a name with a space in it cannot be written.
  The longest one that fits decides, and `.` is every other file. One that does not exist gives a warning.

`track-guide` is optional then: use it for advice such as "mention a change in core/ only if users of the app notice it".

#### Publishing

Call `publish.yml` from one workflow per prefix. For the product that should not become the repository's "Latest"
release, set `latest: false` (GitHub still shows it as latest while it is the repository's only release); with `generate-notes: false` a tag without a draft fails instead of getting notes
that list the other product's PRs.

## Which draft belongs to a tag

A draft belongs to the lowest tag whose version is the same or higher. A draft above every tag collects notes for the
next release. `+build` metadata does not count, so `v1.6.0+14` publishes the draft `v1.6.0`.

So the draft's name may be a wrong guess: tag `v2.0.0` publishes the draft `v1.7.0`, and a PR merged after the tag
starts a new draft whichever job runs first.

Before anything becomes public, the PRs listed in the draft are looked up: each must be in the tag, and not already in
a lower version that was tagged but never released. Otherwise the job fails and names them. A reference counts when it
is in parentheses, `(#12)`; write "cherry-picked from #12" for a change the tag has under another commit.

If a build fails for good, push the next `+build` of the same version, or delete the abandoned tag before you tag the
next version: its draft then goes to that one.

The job also fails, and prints the command that fixes it, when no draft or more than one fits. The usual case is a tag
*below* the draft's name. Rename the draft right before you push such a tag:
`gh release edit v1.7.0 --tag v1.6.1 --title v1.6.1`.

Only the highest tag of a prefix becomes "Latest", so a fix to an older line does not replace a newer release.

A PR that is already inside the newest tag when its job runs is not added anywhere; the run shows a warning.

## Versions

`feat` PR titles raise the minor version and all others the patch version; with 4 parts only the last part moves.

`v1` moves to each compatible release, and every caller picks it up at once. `v1-rc` is a candidate under test: do not
depend on it. Pin a `v1.x.y` tag or a commit to update by hand.

## Develop

```
python3 -m unittest discover -b -s tests   # needs PyYAML
scripts/release.py --rc                    # point v1-rc at this pushed commit
scripts/release.py v1.2.0                  # tag the tip of main and move v1 to it
scripts/release.py --rollback v1.1.0       # move v1 back
```

Whoever can move `v1` can run code with write access in every repository that calls it, so only repository admins may
create or move `v*` tags.
