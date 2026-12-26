"""release_notes.py against an in-memory GitHub, plus the real gh command lines against a fake gh."""
from __future__ import annotations

import collections
import contextlib
import io
import itertools
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import release_notes as rn  # noqa: E402

ONE = rn.parse_tracks("v0.1.0")
TWO = rn.parse_tracks("v0.1.0 mobile-v1.0.0")
OLD = "## What's Changed\n\n### Bug Fixes\n- old fix (#1)\n"


class FakeGitHub(rn.GitHub):
    """Tags with the commits they contain, and releases. Same methods as rn.GitHub, without gh."""

    def __init__(self, tags=(), drafts=(), published=()):
        super().__init__("o/r")
        self.commits = {t: set() for t in tags}
        self.merged = {}  # PR number -> merge commit
        self.by = {}  # author -> when their PRs were merged
        self.all = []
        self.log = []
        for tag in published:
            self._add(tag, False, "published")
        for d in drafts:
            tag, body = d if isinstance(d, tuple) else (d, OLD)
            self._add(tag, True, body)

    def _add(self, tag, draft, body):
        r = rn.Release(id=len(self.all) + 1, tag=tag, draft=draft, body=body)
        self.all.append(r)
        return r

    def tags(self):
        return list(self.commits)

    def releases(self):
        return list(self.all)

    def compare(self, base, head):
        return "behind" if head in self.commits[base] else "ahead"

    def merge_commit(self, pr):
        return self.merged.get(pr)

    def merges_of(self, login):
        return self.by.get(login, [])

    def create_draft(self, tag, body):
        self.log.append(("create", tag))
        self._add(tag, True, body)

    def _patch(self, release_id, payload):
        """Like the API: a payload without tag_name takes the tag away from a draft."""
        i = next(i for i, r in enumerate(self.all) if r.id == release_id)
        old = self.all[i]
        self.log.append(("update", old.tag, payload))
        self.all[i] = rn.Release(id=old.id, tag=payload.get("tag_name", f"untagged-{old.id}"),
                                 draft=payload.get("draft", old.draft), body=payload.get("body", old.body))

    def upload(self, release, files):
        self.log.append(("upload", release.tag, [f.name for f in files]))

    def create_generated(self, tag, previous, latest, files):
        self.log.append(("generated", tag, previous, latest, [f.name for f in files]))
        self._add(tag, False, "generated")

    def drafts(self):
        return {r.tag: r.body for r in self.all if r.draft}

    def published(self):
        return {r.tag: r.body for r in self.all if not r.draft}


def entry(pr=7, category="New Features", text="Add thing", track=""):
    head = f"TRACK: {track}\n" if track else ""
    return f"{head}CATEGORY: {category}\n- {text} (#{pr})\n  - detail\n"


def draft(gh, title="fix: y", pr=7, sha="abc123", tracks=ONE, text=None, outsider=""):
    text = entry(pr) if text is None else text
    gh.merged[pr] = sha
    rn.draft(gh, pr, rn.Pull(title, sha, "2026-01-02T00:00:00Z", outsider), tracks, rn.parse_entries(text, tracks, pr))
    return gh


def publish(gh, tag, latest=True, generate=True, files=()):
    rn.publish(gh, tag, latest, generate, list(files))
    return gh


class Tracks(unittest.TestCase):
    def test_a_first_tag_gives_prefix_start_and_parts(self):
        got = [(t.prefix, t.start, t.parts) for t in rn.parse_tracks("v0.1.0  mobile-v1.0.0\n app2-v10.2.3 1.2.3.4")]
        self.assertEqual(got, [("v", "v0.1.0", 3), ("mobile-v", "mobile-v1.0.0", 3), ("app2-v", "app2-v10.2.3", 3), ("", "1.2.3.4", 4)])

    def test_bad_tracks_stop(self):
        for bad in ("", "v1", "v1.2", "v1.2.3.4.5", "v1.2.3 v2.0.0", "v1.2.3-rc1", "$(x)1.2.3"):
            with self.assertRaises(rn.Stop, msg=bad):
                rn.parse_tracks(bad)

    def test_versions_stay_inside_their_track(self):
        ext, mobile = TWO
        self.assertEqual(ext.version("v1.2.3+14"), (1, 2, 3))
        self.assertEqual(mobile.version("mobile-v1.2.3"), (1, 2, 3))
        for tag in ("mobile-v1.2.3", "v1", "v1-rc", "v1.2.3.4", "v1.2.3-rc1", "sync/test/main", "xv1.2.3"):
            self.assertIsNone(ext.version(tag), tag)

    def test_tags_sort_by_version_then_build(self):
        want = ["v1.6.0", "v1.6.0+9", "v1.6.0+14", "v1.6.0+14.1", "v1.10.0"]
        self.assertEqual(ONE[0].sort([*reversed(want), "v1", "mobile-v3.0.0", "v1.2.3.4"]), want)

    def test_owner_is_the_lowest_tag_at_or_above_the_draft(self):
        tags = [(1, 3, 0), (2, 0, 0), (2, 0, 1)]
        self.assertEqual(rn.owner((1, 4, 0), tags), (2, 0, 0))
        self.assertEqual(rn.owner((2, 0, 1), tags), (2, 0, 1))
        self.assertIsNone(rn.owner((2, 0, 2), tags))


APPS = rn.parse_tracks("sun/v1.0.0 lab/v1.0.0")
APP_PATHS = "sun/v: sun/\nlab/v: lab/ store/lab\n\nnone: core/ docs store/ .gitignore\n"


class TrackPaths(unittest.TestCase):
    def tracks_of(self, *files, text=APP_PATHS, tracks=APPS):
        chosen, unlisted = rn.tracks_of(files, rn.parse_track_paths(text, tracks), tracks)
        return [t.prefix for t in chosen], unlisted

    def test_the_files_choose_the_tracks(self):
        for files, want in {
            ("sun/a", "core/b"): (["sun/v"], []),
            ("lab/a", "sun/a", "sun/b"): (["sun/v", "lab/v"], []),
            ("core/a/b", "docs/c", ".gitignore"): ([], []),
            ("door/a", "sunny/a", ".gitignore/x", "README.md"): ([], ["door/a", "sunny/a", "README.md"]),
            ("sun/a", "door/a"): (["sun/v"], ["door/a"]),
        }.items():
            self.assertEqual(self.tracks_of(*files), want, files)

    def test_the_longest_path_decides(self):
        self.assertEqual(self.tracks_of("store/lab/icon.png"), (["lab/v"], []))
        self.assertEqual(self.tracks_of("store/labo.png"), ([], []))

    def test_a_dot_is_every_other_file(self):
        text = "v: .\nmobile-v: mobile/"
        self.assertEqual(self.tracks_of("a", "b/c", text=text, tracks=TWO), (["v"], []))
        self.assertEqual(self.tracks_of("mobile/a", text=text, tracks=TWO), (["mobile-v"], []))

    def test_a_bad_list_stops(self):
        good = "sun/v: sun/\nlab/v: lab/\n"
        for name, text in {
            "a track without a path": "sun/v: sun/", "an unknown track": good + "door/v: door/", "no path": good + "none:",
            "not a line of the list": good + "docs/", "a path twice": good + "none: docs/ docs", "a path in two lines": good + "none: sun/",
            "a glob": good + "none: docs/**", "a path from the root": good + "none: /docs", "a dot path": good + "none: ./docs",
            "two slashes": good + "none: a//b", "a dot inside": good + "none: a/./b", "a dot at the end": good + "none: a/.",
        }.items():
            with self.assertRaises(rn.Stop, msg=name):
                rn.parse_track_paths(text, APPS)


class Entries(unittest.TestCase):
    def parse(self, text, tracks=ONE):
        return {t.prefix: (e.category, e.lines) for t, e in rn.parse_entries(text, tracks, 7).items()}

    def test_one_track(self):
        self.assertEqual(self.parse("CATEGORY: Bug Fixes\n- Fix (#7)\n  - why\n"), {"v": ("Bug Fixes", ["- Fix (#7)", "  - why"])})
        self.assertEqual(self.parse("TRACK: v\nCATEGORY: Bug Fixes\n- Fix (#7)")["v"][0], "Bug Fixes")

    def test_the_pr_reference_is_added_when_missing(self):
        self.assertEqual(self.parse("CATEGORY: Bug Fixes\n- No reference")["v"][1], ["- No reference (#7)"])

    def test_one_entry_per_track(self):
        got = self.parse(entry(track="v") + "\n" + entry(track="mobile-v", category="Bug Fixes"), TWO)
        self.assertEqual({k: v[0] for k, v in got.items()}, {"v": "New Features", "mobile-v": "Bug Fixes"})

    def test_off_format_stops(self):
        bad = {
            "empty": "", "category": "CATEGORY: Whatever\n- x", "no bullet": "CATEGORY: Bug Fixes\nx",
            "no line": "CATEGORY: Bug Fixes", "two bullets": "CATEGORY: Bug Fixes\n- a\n- b",
            "too many": "CATEGORY: Bug Fixes\n- a" + "\n  - b" * 5, "too long": "CATEGORY: Bug Fixes\n- " + "a" * 1500,
            "heading": "CATEGORY: Bug Fixes\n- a\n### New Features", "unknown track": entry(track="other-v"),
        }
        for name, text in bad.items():
            with self.assertRaises(rn.Stop, msg=name):
                rn.parse_entries(text, ONE, 7)
        for name, text in {"track missing": entry(), "track twice": entry(track="v") * 2, "text before": "x\n" + entry(track="v")}.items():
            with self.assertRaises(rn.Stop, msg=name):
                rn.parse_entries(text, TWO, 7)


class Body(unittest.TestCase):
    E = rn.Entry("New Features", ["- Add (#7)", "  - detail"])

    def test_new_body(self):
        self.assertEqual(rn.insert_entry("", self.E), "## What's Changed\n\n### New Features\n- Add (#7)\n  - detail\n")

    def test_sections_keep_their_order(self):
        self.assertEqual(rn.insert_entry(OLD, self.E),
                         "## What's Changed\n\n### New Features\n- Add (#7)\n  - detail\n\n### Bug Fixes\n- old fix (#1)\n")
        self.assertEqual(rn.insert_entry(OLD, rn.Entry("Maintenance", ["- Bump (#7)"])),
                         "## What's Changed\n\n### Bug Fixes\n- old fix (#1)\n\n### Maintenance\n- Bump (#7)\n")

    def test_entry_goes_after_the_last_one_of_its_section(self):
        body = "### New Features\n- a (#1)\n  - more\n\n### Bug Fixes\n- b (#2)"
        self.assertEqual(rn.insert_entry(body, self.E),
                         "### New Features\n- a (#1)\n  - more\n- Add (#7)\n  - detail\n\n### Bug Fixes\n- b (#2)\n")

    def test_text_a_person_wrote_is_untouched(self):
        body = "Intro one\r\n\r\nIntro two\r\n\r\n### New Features\r\n* a by @x\r\n\r\n### Notes for users\r\nplain\r\n\r\n**Full Changelog**: url\r\n"
        self.assertEqual(rn.insert_entry(body, self.E),
                         "Intro one\n\nIntro two\n\n### New Features\n* a by @x\n- Add (#7)\n  - detail\n\n### Notes for users\nplain\n\n**Full Changelog**: url\n")

    def test_a_trailing_line_stays_last_in_its_section(self):
        body = "### New Features\n- a (#1)\n\n**Full Changelog**: url\n"
        self.assertEqual(rn.insert_entry(body, self.E),
                         "### New Features\n- a (#1)\n- Add (#7)\n  - detail\n\n**Full Changelog**: url\n")

    def test_a_new_last_section_goes_before_the_closing_line(self):
        self.assertEqual(rn.insert_entry(OLD + "\n**Full Changelog**: url\n", rn.Entry("Maintenance", ["- Bump (#7)"])),
                         OLD + "\n### Maintenance\n- Bump (#7)\n\n**Full Changelog**: url\n")

    def test_code_blocks_are_not_read_as_text(self):
        block = "```diff\n- old\n### Bug Fixes\n+ new\n```"
        self.assertEqual(rn.insert_entry(f"### New Features\n- a (#1)\n\n{block}\n", self.E),
                         f"### New Features\n- a (#1)\n- Add (#7)\n  - detail\n\n{block}\n")
        self.assertEqual(rn.insert_entry(f"### New Features\n- a (#1)\n{block}\n", self.E),
                         f"### New Features\n- a (#1)\n- Add (#7)\n  - detail\n\n{block}\n")
        one_line = "```npm i -g x```\n\n### New Features\n- a (#1)\n"
        self.assertEqual(rn.insert_entry(one_line, self.E), one_line + "- Add (#7)\n  - detail\n")
        nested = "- a (#1)\n  ```\n- not an item\n  ```\n"
        self.assertEqual(rn.insert_entry(f"### New Features\n{nested}", self.E),
                         f"### New Features\n{nested}- Add (#7)\n  - detail\n")

    def test_every_kind_of_list_and_wrapped_items(self):
        for items in ("1. one\n2. two", "* one\n+ two", "- one that a person\nwrapped by hand", "- one\n\n  its second paragraph"):
            self.assertEqual(rn.insert_entry(f"### New Features\n{items}\n\nClosing words.\n", self.E),
                             f"### New Features\n{items}\n- Add (#7)\n  - detail\n\nClosing words.\n")

    def test_a_section_with_text_only(self):
        self.assertEqual(rn.insert_entry("### New Features\nSome words.\n\n### Bug Fixes\n- b (#2)", self.E),
                         "### New Features\nSome words.\n\n- Add (#7)\n  - detail\n\n### Bug Fixes\n- b (#2)\n")

    def test_only_top_headings_end_a_section(self):
        body = "### New Features\n- a (#1)\n\n#### Details\n- b (#2)\n\n## Thanks\n- everyone\n"
        self.assertEqual(rn.insert_entry(body, self.E),
                         "### New Features\n- a (#1)\n\n#### Details\n- b (#2)\n- Add (#7)\n  - detail\n\n## Thanks\n- everyone\n")

    def test_an_empty_section(self):
        self.assertEqual(rn.insert_entry("### New Features\n\n### Bug Fixes\n- b (#2)", self.E),
                         "### New Features\n- Add (#7)\n  - detail\n\n### Bug Fixes\n- b (#2)\n")


    def test_references_are_found_past_odd_line_breaks(self):
        body = "- a\u2028b (#5)\r\n- c\x85d (#6, #7)\r\n"
        self.assertEqual((rn.noted_prs(body), rn.referenced_prs(body)), ([5], [5, 6, 7]))


class Draft(unittest.TestCase):
    def test_next_version(self):
        cases = [
            ("feat: x", [], "v0.1.0", ONE), ("fix: y", ["v1.2.3", "sync/test/main", "v1"], "v1.2.4", ONE),
            ("feat(ui): z", ["v1.2.3"], "v1.3.0", ONE), ("feat!: z", ["v1.2.3"], "v1.3.0", ONE),
            ("feature: z", ["v1.2.3"], "v1.2.4", ONE),
            ("fix: y", ["v1.6.0+14", "v1.6.0+9", "v1.5.0+11"], "v1.6.1", ONE),
            ("fix: y", ["v1.9.0", "v1.10.0"], "v1.10.1", ONE),
            ("feat: y", ["v2.11.3.4", "v2.11.3.10", "v1.2.3"], "v2.11.3.11", rn.parse_tracks("v0.1.0.0")),
            ("fix: y", ["1.4.0", "v9.9.9"], "1.4.1", rn.parse_tracks("0.1.0")),
            ("fix: y", ["v9.0.0", "mobile-v1.6.0"], "mobile-v1.6.1", rn.parse_tracks("mobile-v1.0.0")),
        ]
        for title, tags, want, tracks in cases:
            self.assertEqual(list(draft(FakeGitHub(tags), title, tracks=tracks).drafts()), [want], (title, tags))

    def test_a_higher_need_renames_the_draft_and_keeps_its_entries(self):
        gh = draft(FakeGitHub(["v1.2.3"], ["v1.2.4"]), "feat: z")
        self.assertEqual(list(gh.drafts()), ["v1.3.0"])
        self.assertEqual(gh.log[0][2]["name"], "v1.3.0")
        for want in ("- old fix (#1)", "- Add thing (#7)"):
            self.assertIn(want, gh.drafts()["v1.3.0"])

    def test_a_lower_need_keeps_the_draft_name(self):
        gh = draft(FakeGitHub(["v1.2.3"], ["v1.3.0"]))
        self.assertEqual(list(gh.drafts()), ["v1.3.0"])
        self.assertEqual(gh.log[0][2].keys() - {"body"}, {"tag_name"})

    def test_a_pr_already_in_the_last_tag_is_not_added(self):
        gh = FakeGitHub(["v1.2.3"], ["v1.2.4"])
        gh.commits["v1.2.3"].add("abc123")
        self.assertEqual(draft(gh).log, [])

    def test_the_newest_build_of_a_version_decides(self):
        gh = FakeGitHub(["v1.6.0", "v1.6.0+14", "v1.6.0+9"])
        gh.commits["v1.6.0+14"].add("abc123")
        self.assertEqual(draft(gh).log, [])

    def test_a_re_run_leaves_the_entry_alone(self):
        gh = FakeGitHub(["v1.2.3"], [("v1.2.4", "### Bug Fixes\n- edited by hand (#7) \r\n")])
        self.assertEqual(draft(gh, "feat: x").log, [])

    def test_other_prs_references_do_not_count(self):
        gh = FakeGitHub(["v1.2.3"], [("v1.2.4", "### Bug Fixes\n- keep (#77)\n  - see (#7)")])
        self.assertIn("- Add thing (#7)", draft(gh).drafts()["v1.2.4"])

    def test_a_pending_draft_is_not_touched(self):
        for tag, pending in (("v1.2.4", "v1.2.4"), ("v1.2.4+9", "v1.2.4"), ("v2.0.0", "v1.3.0")):
            gh = FakeGitHub(["v1.2.3", tag], [pending])
            draft(gh)
            self.assertEqual(gh.drafts()[pending], OLD, tag)
            self.assertEqual(len(gh.drafts()), 2, tag)
            new = max(gh.drafts())
            self.assertNotIn("old fix", gh.drafts()[new])
            draft(gh, pr=8, sha="def", text=entry(8))
            self.assertEqual(len(gh.drafts()), 2, "later PRs collect in the new draft")

    def test_tracks_do_not_mix(self):
        gh = FakeGitHub(["v0.15.0", "mobile-v1.6.0"], ["mobile-v1.6.1", "v0.15.1"])
        draft(gh, tracks=TWO, text=entry(track="mobile-v"))
        self.assertEqual(gh.drafts()["v0.15.1"], OLD)
        self.assertIn("(#7)", gh.drafts()["mobile-v1.6.1"])

    def test_a_re_run_after_half_of_the_tracks_adds_the_rest(self):
        gh = FakeGitHub(["v0.15.0", "mobile-v1.6.0"], [("v0.15.1", OLD + "- mine, reworded (#7)\n"), "mobile-v1.6.1"])
        draft(gh, tracks=TWO, text=entry(track="v") + entry(track="mobile-v"))
        self.assertEqual([x[1] for x in gh.log], ["mobile-v1.6.1"])

    def test_two_collecting_drafts_use_the_highest(self):
        gh = draft(FakeGitHub(["v1.2.3"], ["v1.10.0", "v1.9.0"]))
        self.assertIn("(#7)", gh.drafts()["v1.10.0"])
        self.assertEqual(gh.drafts()["v1.9.0"], OLD)


class Forks(unittest.TestCase):
    FIRST = "* @octo-cat made their first contribution in https://github.com/o/r/pull/7"

    def test_the_author_of_a_fork_is_named_before_the_reference(self):
        gh = FakeGitHub(["v1.0.0"], published=["v1.0.0"])
        gh.by["octo-cat"] = ["2026-01-02T00:00:00Z", "2026-01-01T23:59:59Z"]
        body = draft(gh, outsider="octo-cat").drafts()["v1.0.1"]
        self.assertIn("- Add thing by @octo-cat (#7)\n  - detail\n", body)
        self.assertNotIn("New Contributors", body)
        self.assertEqual(rn.noted_prs(body), [7])  # a re-run and publish() find it by the reference
        self.assertNotIn(" by @", draft(FakeGitHub(["v1.0.0"])).drafts()["v1.0.1"])

    def test_a_first_contribution_gets_githubs_own_section(self):
        # GitHub may not list the PR yet, and a second one may be merged before this job runs.
        for by in ([], ["2026-01-02T00:00:00Z"], ["2026-01-02T00:00:00Z", "2026-01-02T00:00:09Z"]):
            gh = FakeGitHub(["v1.0.0"], ["v1.0.1"])
            gh.by["octo-cat"] = by
            body = draft(gh, outsider="octo-cat").drafts()["v1.0.1"]
            self.assertTrue(body.endswith(f"\n\n## New Contributors\n{self.FIRST}\n"), body)
            self.assertEqual(rn.referenced_prs(body), [1, 7])
            draft(gh, outsider="octo-cat")  # again
            self.assertEqual(gh.drafts()["v1.0.1"], body)
            old = gh.all.pop()  # a person deleted the entry to have it written again
            gh._add("v1.0.1", True, old.body.replace("- Add thing by @octo-cat (#7)\n  - detail\n", ""))
            self.assertEqual(draft(gh, outsider="octo-cat").drafts()["v1.0.1"].count(self.FIRST), 1)

    def test_the_section_grows_and_stays_below_the_categories(self):
        for heading in ("## New Contributors", "### New Contributors"):
            old = f"{OLD}\n{heading}\n* @a made their first contribution in URL\n\n**Full Changelog**: x\n"
            body = draft(FakeGitHub(["v1.0.0"], [("v1.0.1", old)]), outsider="octo-cat",
                         text=entry(category="Maintenance")).drafts()["v1.0.1"]
            self.assertEqual(body, "## What's Changed\n\n### Bug Fixes\n- old fix (#1)\n\n### Maintenance\n"
                                   f"- Add thing by @octo-cat (#7)\n  - detail\n\n{heading}\n* @a made their first contribution in URL\n"
                                   f"{self.FIRST}\n\n**Full Changelog**: x\n")

    def test_only_a_plain_login_is_written(self):
        for login in ("", "x[bot]", "a b", "a)(#9"):
            body = draft(FakeGitHub(["v1.0.0"]), outsider=login).drafts()["v1.0.1"]
            self.assertIn("- Add thing (#7)\n", body)
            self.assertNotIn("New Contributors", body)

    def test_a_reference_without_a_space_before_it(self):
        text = "CATEGORY: Bug Fixes\n- Fix the clock(#7) "
        self.assertIn("- Fix the clock by @octo-cat (#7)\n", draft(FakeGitHub(), outsider="octo-cat", text=text).drafts()["v0.1.0"])

    def test_every_track_names_the_author(self):
        text = entry(track="v") + entry(track="mobile-v")
        for body in draft(FakeGitHub(), tracks=TWO, text=text, outsider="octo-cat").drafts().values():
            self.assertIn("by @octo-cat (#7)", body)
            self.assertIn(self.FIRST, body)


class Publish(unittest.TestCase):
    F = [pathlib.Path("assets/main.js")]

    def test_the_tags_own_draft(self):
        for tag, drafts, picked in (("v1.2.4", ["v1.2.5", "v1.2.4"], "v1.2.4"), ("v1.2.4+7", ["v1.2.5", "v1.2.4"], "v1.2.4"),
                                    ("v2.0.0", ["v1.3.0"], "v1.3.0"), ("v2.0.0", ["v2.0.1", "v1.3.0"], "v1.3.0")):
            gh = publish(FakeGitHub(["v1.2.3", tag], drafts), tag)
            self.assertEqual(gh.log, [("update", picked, {"tag_name": tag, "name": tag, "draft": False, "make_latest": "true"})])

    def test_two_tags_in_a_row(self):
        tags = ["v1.3.0", "v2.0.0", "v2.0.1"]
        gh = publish(FakeGitHub(tags, ["v1.4.0", "v2.0.1"]), "v2.0.1")
        self.assertEqual(list(gh.published()), ["v2.0.1"])
        self.assertEqual(list(publish(gh, "v2.0.0").published()), ["v2.0.0", "v2.0.1"])
        with self.assertRaises(rn.Stop):  # v1.4.0 belongs to v2.0.0, so v2.0.1 must not take it
            publish(FakeGitHub(tags, ["v1.4.0"]), "v2.0.1")

    def test_no_draft_of_its_own_stops_with_the_fix(self):
        for tag, drafts in (("v1.3.1", ["v1.4.0"]), ("v2.0.0", ["v1.4.0", "v1.5.0"])):
            gh = FakeGitHub(["v1.3.0", tag], drafts)
            with self.assertRaises(rn.Stop) as e:
                publish(gh, tag)
            self.assertEqual(gh.log, [])
            self.assertIn(f"gh release edit {drafts[0]} --tag {tag} --title {tag}", str(e.exception))

    def test_the_fix_never_names_another_tags_draft(self):
        gh = FakeGitHub(["v1.3.0", "v1.3.1", "v2.0.0"], ["v1.3.1"])
        with self.assertRaises(rn.Stop) as e:
            publish(gh, "v2.0.0")
        self.assertNotIn("gh release edit", str(e.exception))
        self.assertIn("abandoned: v1.3.1.", str(e.exception))

    def test_notes_of_a_pr_outside_the_tag_stop_it(self):
        gh = FakeGitHub(["v1.3.0"])
        draft(gh, "feat: x", 1, "in")
        draft(gh, "fix: y", 50, "late", text=entry(50))
        gh.commits["v1.4.0"] = {"in"}
        before = list(gh.log)
        with self.assertRaises(rn.Stop) as e:
            publish(gh, "v1.4.0", files=self.F)
        self.assertIn("#50", str(e.exception))
        self.assertNotIn("#1 ", str(e.exception))
        self.assertEqual(gh.log, before)
        gh.commits["v1.4.0"].add("late")
        self.assertIn("v1.4.0", publish(gh, "v1.4.0").published())

    def test_notes_of_a_lower_unreleased_tag_stop_it(self):
        gh = draft(FakeGitHub(["v1.3.0"], published=["v1.3.0"]), "feat: x", 1, "one", text=entry(1))
        gh.commits |= {"v1.3.1": {"one"}, "v1.4.1": {"one"}}
        with self.assertRaises(rn.Stop) as e:
            publish(gh, "v1.4.1")
        self.assertIn("already in v1.3.1", str(e.exception))
        gh._add("v1.3.1", False, "by hand")
        self.assertIn("v1.4.1", publish(gh, "v1.4.1").published())

    def stop(self, gh, tag, **kw):
        with self.assertRaises(rn.Stop) as e:
            publish(gh, tag, **kw)
        return str(e.exception)

    def test_a_retried_build_takes_the_draft(self):
        gh = draft(FakeGitHub(["v1.5.0"], published=["v1.5.0"]), "feat: x", 1, "one", text=entry(1))
        gh.commits |= {"v1.6.0+13": {"one"}, "v1.6.0+14": {"one"}}  # the build of +13 failed, so its job never ran
        self.assertIn("(#1)", publish(gh, "v1.6.0+14").published()["v1.6.0+14"])

    def test_the_way_out_of_an_abandoned_tag(self):
        gh = draft(FakeGitHub(["v1.5.0"], published=["v1.5.0"]), "feat: x", 1, "one", text=entry(1))
        gh.commits |= {"v1.6.0": {"one"}, "v1.6.1": {"one"}}  # v1.6.0 was given up for v1.6.1
        self.assertIn("delete the tag if it was abandoned: v1.6.0", self.stop(gh, "v1.6.1"))
        gh.update(gh.releases()[-1], tag_name="v1.6.1")  # renaming is not the way out, and the message says what is
        self.assertIn("or delete that tag if it was abandoned", self.stop(gh, "v1.6.1"))
        del gh.commits["v1.6.0"]
        self.assertIn("(#1)", publish(gh, "v1.6.1").published()["v1.6.1"])

    def test_abandoned_builds_are_named_in_full(self):
        def abandoned():
            gh = draft(FakeGitHub(["v1.5.0"], published=["v1.5.0"]), "feat: x", 1, "one", text=entry(1))
            gh.commits |= {"v1.6.0+13": {"one"}, "v1.6.0+14": {"one"}, "v1.6.1": {"one", "two"}}
            return gh

        self.assertIn("abandoned: v1.6.0+13, v1.6.0+14.", self.stop(abandoned(), "v1.6.1"))
        gh = abandoned()
        gh._add("v1.6.1", True, entry(2))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            publish(gh, "v1.6.1")
        self.assertIn("tag v1.6.0+13, v1.6.0+14.", out.getvalue())

    def test_notes_left_behind_by_an_abandoned_tag_are_pointed_out(self):
        gh = draft(FakeGitHub(["v1.5.0"], published=["v1.5.0"]), "feat: x", 1, "one", text=entry(1))
        gh.commits["v1.6.0"] = {"one"}
        draft(gh, "fix: y", 2, "two", text=entry(2))
        gh.commits["v1.6.1"] = {"one", "two"}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            publish(gh, "v1.6.1")
        self.assertRegex(out.getvalue(), r"::warning::.*v1\.6\.0")

    def test_a_draft_of_an_already_published_tag_can_be_renamed(self):
        gh = FakeGitHub(["v1.3.0", "v1.4.1", "v2.0.0"], ["v1.4.0"], ["v1.3.0", "v1.4.1"])  # v1.4.1 was released by hand
        self.assertIn("gh release edit v1.4.0 --tag v2.0.0 --title v2.0.0", self.stop(gh, "v2.0.0"))

    def test_files_never_go_to_another_release_of_the_same_name(self):
        gh = publish(FakeGitHub(["v1.6.0", "v1.6.0+14"], ["v1.6.0"], ["v1.6.0"]), "v1.6.0+14", files=self.F)
        self.assertEqual([x[:2] for x in gh.log], [("update", "v1.6.0"), ("upload", "v1.6.0+14"), ("update", "v1.6.0+14")])
        self.assertNotIn("draft", gh.log[0][2])

    def test_references_a_person_edited_are_checked_too(self):
        for line in ("- Faster start (#1, #50)", "* late (#50)", "- late (#50).", "- late (thanks @x, #50)"):
            gh = FakeGitHub(["v1.3.0", "v1.4.0"], [("v1.4.0", f"### Bug Fixes\n{line}\n  - nested (#60)\n")])
            gh.merged |= {50: "late", 60: "late"}
            message = self.stop(gh, "v1.4.0")
            self.assertIn("#50", message, line)
            self.assertNotIn("#60", message, line)
            self.assertIn("cherry-picked from #50", message)
        gh = FakeGitHub(["v1.3.0", "v1.4.0"], [("v1.4.0", "### Bug Fixes\n- Fix crash, cherry-picked from #50\n")])
        gh.merged[50] = "late"
        self.assertIn("v1.4.0", publish(gh, "v1.4.0").published())

    def test_a_tag_unlike_every_release_so_far_gets_no_generated_release(self):
        gh = FakeGitHub(["v2.11.3.4", "v2.12.0"], published=["v2.11.3.4"])  # an upstream tag pushed to a fork
        self.stop(gh, "v2.12.0")
        self.assertEqual(gh.log, [])
        gh = FakeGitHub(["v2.11.0", "v2.11.3.4", "v2.11.3.5"], published=["v2.11.0", "v2.11.3.4"])
        self.assertIn("v2.11.3.5", publish(gh, "v2.11.3.5").published())

    def test_a_tag_that_is_gone_stops(self):
        gh = FakeGitHub(["v1.3.0"], ["v1.4.0"])
        with self.assertRaises(rn.Stop):
            publish(gh, "v1.4.0")
        self.assertEqual(gh.log, [])

    def test_only_the_highest_tag_becomes_latest(self):
        tags = ["v1.9.0", "v1.9.1", "v2.0.0", "v2.0.0+2", "mobile-v3.0.0"]
        for tag, want in (("v1.9.1", "false"), ("v2.0.0", "false"), ("v2.0.0+2", "true")):
            gh = publish(FakeGitHub(tags, [tag.partition("+")[0]]), tag)
            self.assertEqual(gh.log[0][2]["make_latest"], want, tag)
        self.assertIs(publish(FakeGitHub(tags), "v1.9.1").log[0][3], False)

    def test_a_draft_of_the_same_version_wins(self):
        gh = publish(FakeGitHub(["v1.3.0", "v2.0.0"], ["v1.4.0", "v2.0.0"]), "v2.0.0")
        self.assertEqual(gh.log[0][1], "v2.0.0")

    def test_a_tag_of_another_shape_stops_while_a_draft_waits(self):
        for tags, tag, waiting in ((["v2.11.3.4", "v2.12.0"], "v2.12.0", "v2.11.3.5"), (["v1.4.0", "v1.4.0.1"], "v1.4.0.1", "v1.4.1")):
            gh = FakeGitHub(tags, [waiting])
            with self.assertRaises(rn.Stop, msg=tag):
                publish(gh, tag)
            self.assertEqual(gh.log, [])

    def test_a_rebuild_without_a_draft_lists_only_what_is_new(self):
        gh = publish(FakeGitHub(["v1.5.0", "v1.6.0+13", "v1.6.0+14"], published=["v1.6.0+13"]), "v1.6.0+14")
        self.assertEqual(gh.log[0][:3], ("generated", "v1.6.0+14", "v1.6.0+13"))

    def test_no_draft_at_all(self):
        gh = publish(FakeGitHub(["v1.3.0", "v1.10.0", "mobile-v9.0.0", "v2.0.0"], ["mobile-v9.0.1"]), "v2.0.0", files=self.F)
        self.assertEqual(gh.log, [("generated", "v2.0.0", "v1.10.0", True, ["main.js"])])
        self.assertEqual(publish(FakeGitHub(["v1.0.0"]), "v1.0.0").log[0][2], None)
        with self.assertRaises(rn.Stop):
            publish(FakeGitHub(["mobile-v1.0.0"], ["v0.2.0"]), "mobile-v1.0.0", generate=False)

    def test_a_re_run_does_not_take_the_next_draft(self):
        gh = FakeGitHub(["v1.2.4"], ["v1.2.5"], ["v1.2.4"])
        self.assertEqual(publish(gh, "v1.2.4").log, [])
        self.assertEqual(publish(gh, "v1.2.4", files=self.F).log, [("upload", "v1.2.4", ["main.js"])])

    def test_files_go_up_before_the_release_is_public(self):
        gh = publish(FakeGitHub(["v1.2.4"], ["v1.2.4"]), "v1.2.4", latest=False, files=self.F)
        self.assertEqual([x[0] for x in gh.log], ["update", "upload", "update"])
        self.assertNotIn("draft", gh.log[0][2])
        self.assertEqual(gh.log[2][2]["make_latest"], "false")

    def test_a_tag_that_is_not_a_release_stops(self):
        for tag in ("v1", "v1-rc", "v1.2.0-rc1", "sync/test/main", ""):
            gh = FakeGitHub(["v1.1.0"], ["v1.2.0"])
            with self.assertRaises(rn.Stop, msg=tag):
                publish(gh, tag)
            self.assertEqual(gh.log, [])


class EveryOrder(unittest.TestCase):
    """Tags are pushed while PRs merge, and the jobs they start run in any order, one at a time.

    No order may put a note in the wrong release without a failed job saying so, not even after a person ran the
    command that job printed. Tags on the default branch go up; a lower one comes from a maintenance branch."""

    @staticmethod
    def orders(n):
        """Every order of n events and their n jobs: events keep their order, and a job follows its event."""

        def walk(events, waiting):
            if events == n and not waiting:
                yield ()
            if events < n:
                for rest in walk(events + 1, waiting | {events}):
                    yield (("event", events), *rest)
            for job in waiting:
                for rest in walk(events, waiting - {job}):
                    yield (("job", job), *rest)

        return list(walk(0, frozenset()))

    def play(self, before, events, order):
        """events: ("pr", kind) | ("tag", name) on main | ("hotfix", name) on a branch cut from the release below it."""
        gh = FakeGitHub(["v1.3.0"], published=["v1.3.0"])
        main, stops = set(), {}
        for n, kind in enumerate(before, 1):
            main.add(f"s{n}")
            draft(gh, f"{kind}: x", n, f"s{n}", text=entry(n))
        for step, i in order:
            what, arg = events[i]
            if step == "event" and what == "pr":
                main.add(f"s{50 + i}")
            elif step == "event":
                below = ONE[0].sort([*gh.commits, arg])
                gh.commits[arg] = set(main if what == "tag" else gh.commits[below[below.index(arg) - 1]])
            elif what == "pr":
                draft(gh, f"{arg}: x", 50 + i, f"s{50 + i}", text=entry(50 + i))
            else:
                self.publish(gh, arg, stops)
        return gh, stops

    @staticmethod
    def publish(gh, tag, stops):
        try:
            publish(gh, tag)
            stops.pop(tag, None)
        except rn.Stop as e:
            stops[tag] = str(e)

    def check(self, gh, context):
        noted = collections.Counter()
        for tag, body in gh.published().items():
            numbers = [int(n) for n in re.findall(r"^- .*\(#(\d+)\)$", body, re.M)]
            noted.update(numbers)
            for n in numbers:
                self.assertIn(gh.merged[n], gh.commits[tag], f"#{n} is not in {tag}: {context}")
            if body == "generated":  # then no note of a PR that this tag brought may be waiting elsewhere
                older = set().union(*(c for t, c in gh.commits.items() if ONE[0].sort([t, tag])[0] == t and t != tag))
                for n, sha in gh.merged.items():
                    if sha in gh.commits[tag] - older:
                        self.assertFalse(any(rn.has_entry(b, n) for b in [*gh.drafts().values(), *gh.published().values()]), (n, tag, context))
        for body in gh.drafts().values():
            noted.update(int(n) for n in re.findall(r"^- .*\(#(\d+)\)$", body, re.M))
        self.assertLessEqual(max(noted.values(), default=0), 1, context)

    def test_no_order_is_silently_wrong(self):
        seen = collections.Counter()
        tags = ("v1.3.1", "v1.4.0", "v2.0.0+7")
        plans = [(("pr", a), ("tag", t), ("pr", b)) for t in tags for a in ("fix", "feat") for b in ("fix", "feat")]
        plans += [(("tag", t), ("pr", "fix"), (kind, u), ("pr", "feat")) for t in tags for kind in ("tag", "hotfix")
                  for u in ("v1.3.2", "v1.4.1", "v2.0.1") if kind == "hotfix" or ONE[0].sort([t, u]) == [t, u]]
        for events in plans:
            whole = self.orders(len(events))
            failed_builds = [[s for s in order if s != ("job", i)] for i, e in enumerate(events) if e[0] != "pr"
                             for order in whole if order[-1] == ("job", i)]  # a tag whose publish job never runs
            for order in whole + failed_builds:
                for before in ((), ("fix",), ("feat",), ("fix", "feat")):
                    gh, stops = self.play(before, events, order)
                    context = (before, events, order)
                    self.check(gh, context)
                    seen["stopped" if stops else "published"] += 1
                    for tag in list(stops):  # a person re-runs the job, runs the first command it prints, and re-runs it
                        self.publish(gh, tag, stops)
                        self.check(gh, context)
                        message = stops.get(tag, "")
                        if m := re.search(r"gh release edit (\S+) --tag (\S+)", message):
                            seen["followed the fix"] += 1
                            draft_ = next(r for r in gh.releases() if r.draft and r.tag == m[1])
                            gh.update(draft_, tag_name=m[2])
                            self.publish(gh, tag, stops)
                            self.check(gh, (context, message))
        self.assertGreater(min(seen["stopped"], seen["published"], seen["followed the fix"]), 100, seen)

    def test_a_tag_at_or_above_the_draft_never_needs_a_person(self):
        for tag in ("v1.4.0", "v2.0.0", "v2.0.0+7"):
            for after in itertools.product(("fix", "feat"), repeat=2):
                events = (("tag", tag), ("pr", after[0]), ("pr", after[1]))
                for order in self.orders(3):
                    for before in (("feat",), ("fix", "feat")):
                        gh, stops = self.play(before, events, order)
                        self.assertEqual(stops, {})
                        self.assertIn("(#1)", gh.published()[tag])


class Prompt(unittest.TestCase):
    def test_one_track_has_no_track_line(self):
        text = rn.prompt(12, ONE, "")
        self.assertIn(".release-notes/pr.diff", text)
        self.assertIn("(#12)", text)
        self.assertNotIn("TRACK", text)

    def test_several_tracks(self):
        text = rn.prompt(12, TWO, "Only mobile paths go to mobile-v.")
        for want in ("TRACK: ", "`v`", "`mobile-v`", "Only mobile paths go to mobile-v."):
            self.assertIn(want, text)
        with self.assertRaises(rn.Stop):
            rn.prompt(12, TWO, " ")

    def test_tracks_chosen_by_path_are_not_claudes_choice(self):
        paths = rn.parse_track_paths(APP_PATHS, APPS)
        text = rn.prompt(12, APPS[1:], "Name the screen.", paths)
        for want in ("TRACK: <one of: lab/v>", "- `lab/v`: lab, store/lab\n", "Name the screen."):
            self.assertIn(want, text)
        self.assertNotIn("sun/v", text)
        self.assertNotIn("How to choose", text)
        self.assertIn("- `sun/v`: sun\n- `lab/v`: lab, store/lab\n", rn.prompt(12, APPS, "", paths))
        self.assertIn("- `v`: all other files\n", rn.prompt(12, TWO, "", rn.parse_track_paths("v: .\nmobile-v: mobile/", TWO)))

    def test_an_entry_written_as_told_is_accepted(self):
        for c in rn.CATEGORIES:
            self.assertIn(c, rn.prompt(12, ONE, ""))


GH = r"""#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
stdin = sys.stdin.read() if "--input" in a else ""
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps([a, json.loads(stdin) if stdin else None]) + "\n")
path = next((x for x in a if x.startswith("repos/")), "")
if os.environ.get("FAKE_FAIL") and os.environ["FAKE_FAIL"] in " ".join(a):
    print("gh: Server Error (HTTP 500)", file=sys.stderr); sys.exit(1)
if "/tags" in path: print("v1.2.3\nv1.2.4\n" + os.environ.get("FAKE_TAG", ""))
elif "/compare/" in path: print(os.environ.get("FAKE_COMPARE", "ahead"))
elif "/commits/" in path: print(os.environ.get("FAKE_MERGED", ""))
elif "/pulls?" in path: print(os.environ.get("FAKE_BY", ""))
elif "/pulls/" in path and "tojson" in a[-1] and "/files" not in path:
    print(json.dumps({"title": os.environ.get("FAKE_TITLE", "fix: x"), "sha": "abc", "merged": "2026-01-02", "author": os.environ.get("FAKE_AUTHOR", "me"),
                      "home": os.environ.get("FAKE_HOME", "o/r") or None}))
elif "/files?" in path: sys.stdout.write(os.environ.get("FAKE_FILES", ""))
elif "/pulls/" in path:
    if path.endswith("/404"): print("gh: Not Found (HTTP 404)", file=sys.stderr); sys.exit(1)
    print("" if path.endswith("/9") else "sha" + path.rpartition("/")[2])
elif "releases?" in path:
    if not os.environ.get("FAKE_NO_DRAFT"): print(json.dumps({"id": 5, "tag": os.environ.get("FAKE_DRAFT_TAG", "v1.2.4"), "draft": True, "body": os.environ.get("FAKE_BODY")}, ensure_ascii=not os.environ.get("FAKE_RAW")))
    print(json.dumps({"id": 4, "tag": "v1.2.3", "draft": False, "body": "x"}))
"""


class CommandLine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.bin = pathlib.Path(tmp.name)
        gh = cls.bin / "gh"
        gh.write_text(GH)
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)

    def run_cli(self, command, rc=0, **env):
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_LOG": str(self.dir / "log"), "GH_REPO": "o/r", **env}
        p = subprocess.run([sys.executable, str(ROOT / "release_notes.py"), command], cwd=self.dir, env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        log = self.dir / "log"
        return p.stdout + p.stderr, [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    PR = {"PR_NUMBER": "7", "TRACKS": "v0.1.0", "TRACK_PATHS": "", "PR_TRACKS": ""}

    def test_draft(self):
        _, log = self.run_cli("draft", ENTRY=entry(), FAKE_TITLE="feat: $(touch pwned)", **self.PR)
        self.assertFalse((self.dir / "pwned").exists())
        args, payload = log[-1]
        self.assertEqual(args, ["api", "-X", "POST", "repos/o/r/releases", "--input", "-"])
        self.assertEqual((payload["tag_name"], payload["name"], payload["draft"]), ("v1.3.0", "v1.3.0", True))
        self.assertIn("- Add thing (#7)", payload["body"])
        for a, _ in log[:-1]:  # every list is read to the end: gh stops at 30 releases by default
            if "compare" not in a[-1] and any("tags" in x or "releases" in x for x in a):
                self.assertIn("--paginate", a)

    def test_an_update_names_the_drafts_tag(self):
        _, log = self.run_cli("draft", ENTRY=entry(), FAKE_DRAFT_TAG="v1.2.5", **self.PR)
        args, payload = log[-1]
        self.assertEqual(args[:4], ["api", "-X", "PATCH", "repos/o/r/releases/5"])
        self.assertEqual((payload.keys(), payload["tag_name"]), ({"body", "tag_name"}, "v1.2.5"))

    def test_claude_may_leave_out_a_track_when_it_chooses(self):
        _, log = self.run_cli("draft", ENTRY=entry(track="mobile-v"), **{**self.PR, "TRACKS": "v0.1.0 mobile-v1.0.0"})
        self.assertEqual([p["tag_name"] for _, p in log if p], ["mobile-v1.0.0"])

    def test_a_body_with_odd_line_breaks_is_read(self):
        _, log = self.run_cli("draft", ENTRY=entry(), FAKE_DRAFT_TAG="v1.2.5", FAKE_BODY="- a\u2028b (#5)", FAKE_RAW="1", **self.PR)
        self.assertIn("- a\u2028b (#5)", log[-1][1]["body"])

    def test_draft_stops_on_a_bad_or_empty_entry_before_any_call(self):
        for text in ("", "CATEGORY: Bug Fixes\n::error::x"):  # GitHub empties an output that holds a secret
            out, log = self.run_cli("draft", rc=1, ENTRY=text, **self.PR)
            self.assertIn("release-entry.md", out)
            self.assertEqual(log, [])
            self.assertTrue(out.startswith("::error::"))

    def test_draft_asks_whether_the_last_tag_has_the_pr(self):
        for status, writes in (("behind", 0), ("identical", 0), ("ahead", 1), ("diverged", 1)):
            (self.dir / "log").unlink(missing_ok=True)
            _, log = self.run_cli("draft", ENTRY=entry(), FAKE_COMPARE=status, **self.PR)
            self.assertIn(["api", "repos/o/r/compare/v1.2.4...abc", "-q", ".status"], [a for a, _ in log])
            self.assertEqual(sum("-X" in a for a, _ in log), writes, status)
        _, log = self.run_cli("draft", ENTRY=entry(), FAKE_TAG="v1.2.4+14", **self.PR)
        self.assertIn("repos/o/r/compare/v1.2.4%2B14...abc", [a[1] for a, _ in log])

    def test_who_is_an_outside_contributor(self):
        for home, who, by, credit, first in (("o/r", "cat", "", False, False), ("cat/r", "cat", "cat 2026-01-01\ncat 2026-01-02", True, False),
                                             ("cat/r", "cat", "dog 2026-01-01\ncat 2026-01-02", True, True),
                                             ("", "cat", "cat 2026-01-02", True, True),  # the fork is deleted by now
                                             ("", "ghost", "", False, False)):  # the account is
            (self.dir / "log").unlink(missing_ok=True)
            _, log = self.run_cli("draft", ENTRY=entry(), FAKE_HOME=home, FAKE_AUTHOR=who, FAKE_BY=by, **self.PR)
            body = log[-1][1]["body"]
            self.assertEqual(("by @cat (#7)" in body, "https://github.com/o/r/pull/7" in body), (credit, first), (home, by))
            self.assertNotIn("@ghost", body)
            self.assertEqual([a[:3] for a, _ in log if "/pulls?" in " ".join(a)],  # pull-requests: read covers this list
                             [["api", "--paginate", "repos/o/r/pulls?state=closed&per_page=100"]] if credit else [])

    PUBLISH = {"TAG": "v1.2.4", "LATEST": "true", "GENERATE_NOTES": "true", "ASSETS": ""}

    def test_publish_asks_whether_the_tag_has_each_noted_pr(self):
        body = "- a (#5)\n- an issue (#404)\n- never merged (#9)\n  - see (#6)"
        _, log = self.run_cli("publish", FAKE_BODY=body, FAKE_COMPARE="behind", **self.PUBLISH)
        self.assertEqual([a[1] for a, _ in log if "/compare/" in a[1]], ["repos/o/r/compare/v1.2.4...sha5"])
        self.assertEqual([a[1:] for a, _ in log if "/pulls/" in a[1]],  # an open PR has a merge_commit_sha too
                         [[f"repos/o/r/pulls/{n}", "-q", "select(.merged_at) | .merge_commit_sha"] for n in (5, 9, 404)])
        (self.dir / "log").unlink()
        out, log = self.run_cli("publish", rc=1, FAKE_BODY=body, FAKE_COMPARE="ahead", **self.PUBLISH)
        self.assertIn("#5", out)
        self.assertFalse([a for a, _ in log if "-X" in a])
        out, _ = self.run_cli("publish", rc=1, FAKE_BODY=body, FAKE_FAIL="/pulls/5", **self.PUBLISH)
        self.assertIn("HTTP 500", out)

    def test_generated_notes(self):
        (self.dir / "assets").mkdir()
        (self.dir / "assets" / "a.zip").write_text("x")
        _, log = self.run_cli("publish", **{**self.PUBLISH, "TAG": "v1.3.0+1", "ASSETS": "assets"}, FAKE_TAG="v1.3.0+1", FAKE_NO_DRAFT="1")
        self.assertEqual(log[-1][0], ["release", "create", "v1.3.0+1", "assets/a.zip", "--title", "v1.3.0+1", "--generate-notes",
                                      "--notes-start-tag", "v1.2.4", "--latest=true", "--verify-tag", "-R", "o/r"])
        _, log = self.run_cli("publish", **{**self.PUBLISH, "TAG": "v1.3.0+1", "LATEST": "false"}, FAKE_TAG="v1.3.0+1", FAKE_NO_DRAFT="1")
        self.assertIn("--latest=false", log[-1][0])

    def test_files_that_would_overwrite_each_other_stop(self):
        for names in (("a/x.zip", "b/x.zip"), ("a#b.zip",)):
            folder = self.dir / f"assets{len(names)}"
            for name in names:
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_text("x")
            _, log = self.run_cli("publish", rc=1, **{**self.PUBLISH, "ASSETS": folder.name})
            self.assertEqual(log, [])

    def test_publish(self):
        (self.dir / "assets" / "sub").mkdir(parents=True)
        (self.dir / "assets" / "sub" / "a.zip").write_text("x")
        _, log = self.run_cli("publish", TAG="v1.2.4", LATEST="false", GENERATE_NOTES="true", ASSETS="assets")
        self.assertEqual(log[-3][1], {"tag_name": "v1.2.4", "name": "v1.2.4"})
        self.assertEqual(log[-2][0], ["release", "upload", "v1.2.4", "assets/sub/a.zip", "--clobber", "-R", "o/r"])
        self.assertEqual(log[-1], [["api", "-X", "PATCH", "repos/o/r/releases/5", "--input", "-"],
                                   {"tag_name": "v1.2.4", "name": "v1.2.4", "draft": False, "make_latest": "false"}])

    def test_publish_stops_when_the_named_files_are_missing(self):
        out, log = self.run_cli("publish", rc=1, TAG="v1.2.4", LATEST="true", GENERATE_NOTES="true", ASSETS="assets")
        self.assertIn("assets", out)
        self.assertEqual(log, [])

    def test_a_failed_read_is_not_an_empty_list(self):
        for what in ("/tags", "releases?", "/compare/"):
            out, _ = self.run_cli("draft", rc=1, FAKE_FAIL=what, ENTRY=entry(), **self.PR)
            self.assertIn("HTTP 500", out)
        self.assertNotIn("POST", (self.dir / "log").read_text())

    def test_prompt_goes_to_the_step_output(self):
        out = self.dir / "out"
        _, log = self.run_cli("prompt", SHA="abc", **self.BY_EVENT, GITHUB_OUTPUT=str(out))
        self.assertEqual(log, [])  # the event names the PR
        number, first, *body, last = out.read_text().splitlines()
        self.assertEqual((number, first), ("pr=7", f"text<<{last}"))
        self.assertIn("(#7)", "\n".join(body))

    BY_EVENT = {"PR_NUMBER": "7", "TRACKS": "v0.1.0", "TRACK_PATHS": "", "TRACK_GUIDE": ""}

    def test_a_push_is_looked_up(self):
        out = self.dir / "out"
        _, log = self.run_cli("prompt", SHA="abc", FAKE_MERGED="5 0ld o/r\n9 abc up/r\n8 abc o/r", GITHUB_OUTPUT=str(out),
                              **{**self.BY_EVENT, "PR_NUMBER": ""})  # 9 is a PR of the repository this one is a fork of
        self.assertTrue(out.read_text().startswith("pr=8\ntext<<"))
        self.assertEqual([a[:3] for a, _ in log], [["api", "--paginate", "repos/o/r/commits/abc/pulls?per_page=100"]])
        self.assertIn("select(.merged_at)", log[0][0][-1])
        out.unlink()
        printed, _ = self.run_cli("prompt", rc=1, SHA="abc", FAKE_FAIL="/commits/", GITHUB_OUTPUT=str(out), **{**self.BY_EVENT, "PR_NUMBER": ""})
        self.assertIn("HTTP 500", printed)
        self.assertFalse(out.exists())  # not read as "no PR"

    def test_a_push_without_a_pr_is_believed_only_after_a_while(self):
        out, waited = self.dir / "out", []
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_LOG": str(self.dir / "log"), "GH_REPO": "o/r", "SHA": "abc",
               "GITHUB_OUTPUT": str(out), **self.BY_EVENT, "PR_NUMBER": ""}
        for appears_after, said in ((None, "tracks=none\n"), (2, "pr=8\ntext<<")):  # a version bump; a slow answer
            def sleep(seconds):
                waited.append(seconds)
                if len(waited) == appears_after:
                    os.environ["FAKE_MERGED"] = "8 abc o/r"
            waited.clear()
            out.unlink(missing_ok=True)
            with mock.patch.dict(os.environ, env), mock.patch.object(rn.time, "sleep", sleep), contextlib.redirect_stdout(io.StringIO()) as printed:
                rn.main(["prompt"])
            self.assertTrue(out.read_text().startswith(said), out.read_text())
            self.assertEqual("::notice::abc is not the merge" in printed.getvalue(), appears_after is None)
            self.assertEqual(sum(waited) >= 20, appears_after is None)

    BY_PATH = {"PR_NUMBER": "7", "TRACKS": "sun/v1.0.0 lab/v1.0.0", "TRACK_PATHS": APP_PATHS, "TRACK_GUIDE": ""}

    def choose(self, *files, rc=0, **env):
        """What the prompt command prints, and the step outputs it leaves."""
        out = self.dir / "out"
        out.write_text("")
        for folder in ("sun", "lab", "store/lab", "core", "docs", ".gitignore"):  # the checkout: all that APP_PATHS lists
            (self.dir / folder).mkdir(parents=True, exist_ok=True)
        rows = "\n".join(json.dumps([f] if isinstance(f, str) else f, ensure_ascii=False) for f in files)
        printed, log = self.run_cli("prompt", rc=rc, SHA="abc", FAKE_FILES=rows, GITHUB_OUTPUT=str(out), **{**self.BY_PATH, **env})
        text = out.read_text()
        self.assertEqual(text.startswith("pr=7\n"), rc == 0)
        return printed, text.removeprefix("pr=7\n"), log

    def test_the_paths_choose_the_tracks(self):
        printed, out, log = self.choose("lab/a", "core/b")
        self.assertEqual(printed, "")
        self.assertTrue(out.startswith("tracks=lab/v1.0.0\ntext<<"))
        self.assertNotIn("sun/v", out)
        self.assertEqual([a for a, _ in log], [["api", "--paginate", "repos/o/r/pulls/7/files?per_page=100", "-q",
                                                ".[] | [.filename, (select(.status == \"renamed\") | .previous_filename)] | tojson"]])
        self.assertTrue(self.choose("lab/a", "sun/b")[1].startswith("tracks=sun/v1.0.0 lab/v1.0.0\n"))
        self.assertTrue(self.choose(["core/a", "sun/a"])[1].startswith("tracks=sun/v1.0.0\n"), "a file moved out of sun/")

    def test_no_track_is_stated_and_never_assumed(self):
        printed, out, _ = self.choose("core/a", "docs/b")
        self.assertEqual(out, "tracks=none\n")
        self.assertRegex(printed, "^::notice::.*#7")
        for files, env, said in (((), {}, "no changed files"), (("door/a",), {}, "door/a"), (("core/a", "door/a"), {}, "door/a"),
                                 (("core/a",), {"FAKE_FAIL": "/files"}, "HTTP 500")):
            printed, out, _ = self.choose(*files, rc=1, **env)
            self.assertIn(said, printed)
            self.assertEqual(out, "", files)

    def test_a_path_nobody_listed_is_pointed_out(self):
        printed, out, _ = self.choose("sun/a", *(f"door/{n}" for n in range(9)))
        self.assertRegex(printed, r"^::warning::.*door/0.*door/4 and 4 more")
        self.assertTrue(out.startswith("tracks=sun/v1.0.0\n"))

    def test_a_pr_with_more_files_than_github_lists_is_pointed_out(self):
        printed, _, _ = self.choose(*(f"sun/{n}" for n in range(3000)))
        self.assertRegex(printed, "^::warning::.*3000")
        printed, out, _ = self.choose(*(f"docs/{n}" for n in range(3000)), rc=1)  # the rest may belong to a track
        self.assertRegex(printed, "^::error::.*3000")
        self.assertEqual(out, "")

    def test_a_listed_path_that_does_not_exist_is_pointed_out(self):
        typo = APP_PATHS.replace("store/lab", "store/lba")
        printed, out, _ = self.choose("store/lab/a", "sun/a", TRACK_PATHS=typo)
        self.assertRegex(printed, r"^::warning::.*\['store/lba'\]")
        self.assertTrue(out.startswith("tracks=sun/v1.0.0\n"))
        printed, _, _ = self.choose("store/lba/a", TRACK_PATHS=typo)  # gone from the checkout: this PR deleted it
        self.assertEqual(printed, "")

    def test_odd_file_names(self):
        printed, _, _ = self.choose("sun/a", "x\n::error::y%0A")
        self.assertEqual(len(printed.splitlines()), 1)
        self.assertIn("x%0A::error::y%250A", printed)
        self.assertTrue(self.choose("lab/a\u2028sun\x85b")[1].startswith("tracks=lab/v1.0.0\n"))

    def test_without_paths_nothing_is_asked_or_chosen(self):
        _, out, log = self.choose(TRACK_PATHS=" \n", TRACK_GUIDE="By folder.")
        self.assertEqual(log, [])
        self.assertTrue(out.startswith("text<<"))

    def test_an_entry_for_each_chosen_track_and_no_other(self):
        pr = {**self.PR, **self.BY_PATH}
        both = {**pr, "PR_TRACKS": "sun/v1.0.0 lab/v1.0.0"}
        sun, log_ = entry(track="sun/v"), entry(track="lab/v")
        _, log = self.run_cli("draft", ENTRY=sun + log_, **both)
        self.assertEqual([p["tag_name"] for _, p in log if p], ["sun/v1.0.0", "lab/v1.0.0"])
        for name, text, env in (("one is missing", sun, both), ("not chosen", sun + log_, {**pr, "PR_TRACKS": "sun/v1.0.0"}),
                                ("Claude wrote nothing", "", both), ("no choice arrived", sun, {**pr, "PR_TRACKS": ""}),
                                ("nothing was chosen", sun, {**pr, "PR_TRACKS": "none"})):
            (self.dir / "log").unlink(missing_ok=True)
            _, log = self.run_cli("draft", rc=1, ENTRY=text, **env)
            self.assertEqual(log, [], name)


if __name__ == "__main__":
    unittest.main()
