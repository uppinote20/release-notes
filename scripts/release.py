#!/usr/bin/env python3
"""Move the tags that callers use. Run by a repository admin; the tag ruleset stops everyone else.

  release.py v1.2.0          tag the tip of origin/main as v1.2.0 and move v1 to it, in one push
  release.py --rc            point v1-rc at this commit (any clean, pushed commit) to try it in one repository
  release.py --rollback v1.1.0   move v1 back to an earlier release

--dry-run stops before the push. v1 runs with write access in every repository that calls it, so nothing is tagged
unless the tests pass.
"""
from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def git(*args: str) -> str:
    p = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    if p.returncode:
        sys.exit(f"git {' '.join(args)} failed:\n{p.stderr.strip()}")
    return p.stdout.strip()


def remote_tag(tag: str) -> str:
    """The commit a tag on origin points at, or an empty string."""
    refs = dict(reversed(line.split("\t")) for line in git("ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}").splitlines())
    return refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}", "")


def major_tag(version: str) -> str:
    if not re.fullmatch(r"v\d+\.\d+\.\d+", version):
        sys.exit(f"{version}: a release is named vX.Y.Z")
    return version.partition(".")[0]


def tested_head(rc: bool) -> str:
    if git("status", "--porcelain"):
        sys.exit("the working tree has uncommitted changes")
    git("fetch", "-q", "origin")
    head = git("rev-parse", "HEAD")
    if rc and not git("branch", "-r", "--contains", head):
        sys.exit("push this commit first")
    if not rc and head != git("rev-parse", "origin/main"):
        sys.exit("a release is the tip of origin/main only (use --rc to try a branch)")
    if subprocess.run([sys.executable, "-m", "unittest", "discover", "-b", "-s", "tests"], cwd=ROOT).returncode:
        sys.exit("tests failed; nothing tagged")
    return head


def push(sha: str, moving: str, dry: bool, new: str = "") -> None:
    """Point the moving tag, and a new pinned one, at sha in one atomic push: if one is refused, both stay as they were."""
    old = {new: ""} if new else {}  # never read again: a version that appeared meanwhile must refuse the push
    old[moving] = git("ls-remote", "origin", f"refs/tags/{moving}").partition("\t")[0]
    for tag, sha_before in old.items():
        print(f"{tag}: {sha_before[:7] or 'new'} -> {sha[:7]}")
    if dry:
        print("dry run: nothing pushed")
        return
    # The lease refuses the push if someone moved a tag since it was read; an empty value means "must not exist".
    leases = [f"--force-with-lease=refs/tags/{t}:{o}" for t, o in old.items()]
    git("push", "--atomic", *leases, "origin", *(f"{sha}:refs/tags/{t}" for t in old))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    what = p.add_mutually_exclusive_group(required=True)
    what.add_argument("version", nargs="?", metavar="vX.Y.Z")
    what.add_argument("--rc", action="store_true")
    what.add_argument("--rollback", metavar="vX.Y.Z")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    if a.rollback:
        moving, sha = major_tag(a.rollback), remote_tag(a.rollback)
        if not sha:
            sys.exit(f"{a.rollback} was never released")
        git("fetch", "-q", "origin", f"refs/tags/{a.rollback}")
        push(sha, moving, a.dry_run)
    elif a.rc:
        push(tested_head(rc=True), "v1-rc", a.dry_run)
    else:
        moving = major_tag(a.version)
        if remote_tag(a.version):
            sys.exit(f"{a.version} is already released; pick the next version")
        push(tested_head(rc=False), moving, a.dry_run, new=a.version)


if __name__ == "__main__":
    main()
