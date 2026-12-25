"""release_notes.py against an in-memory GitHub, plus the real gh command lines against a fake gh."""
from __future__ import annotations

import collections
import itertools
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import release_notes as rn  # noqa: E402

ONE = rn.parse_tracks("v0.1.0")
TWO = rn.parse_tracks("v0.1.0 mobile-v1.0.0")
OLD = "## What's Changed\n\n### Bug Fixes\n- old fix (#1)\n"


class FakeGitHub:
    """Tags with the commits they contain, and releases. Same methods as rn.GitHub."""

    def __init__(self, tags=(), drafts=(), published=()):
        self.commits = {t: set() for t in tags}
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

    def create_draft(self, tag, body):
        self.log.append(("create", tag))
        self._add(tag, True, body)

    def update(self, release, **fields):
        self.log.append(("update", release.tag, fields))
        i = next(i for i, r in enumerate(self.all) if r.id == release.id)
        names = {"tag_name": "tag", "draft": "draft", "body": "body"}
        old = self.all[i]
        self.all[i] = rn.Release(**{**old.__dict__, **{names[k]: v for k, v in fields.items() if k in names}})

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


def draft(gh, title="fix: y", pr=7, sha="abc123", tracks=ONE, text=None):
    text = entry(pr) if text is None else text
    rn.draft(gh, pr, title, sha, tracks, rn.parse_entries(text, tracks, pr))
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

    def test_owner_is_the_lowest_tag_at_or_above_the_draft(self):
        tags = [(1, 3, 0), (2, 0, 0), (2, 0, 1)]
        self.assertEqual(rn.owner((1, 4, 0), tags), (2, 0, 0))
        self.assertEqual(rn.owner((2, 0, 1), tags), (2, 0, 1))
        self.assertIsNone(rn.owner((2, 0, 2), tags))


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

    def test_an_empty_section(self):
        self.assertEqual(rn.insert_entry("### New Features\n\n### Bug Fixes\n- b (#2)", self.E),
                         "### New Features\n- Add (#7)\n  - detail\n\n### Bug Fixes\n- b (#2)\n")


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
        self.assertEqual(set(gh.log[0][2]), {"body"})

    def test_a_pr_already_in_the_last_tag_is_not_added(self):
        gh = FakeGitHub(["v1.2.3"], ["v1.2.4"])
        gh.commits["v1.2.3"].add("abc123")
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
        self.assertEqual([x[0] for x in gh.log], ["upload", "update"])
        self.assertEqual(gh.log[1][2]["make_latest"], "false")

    def test_a_tag_that_is_not_a_release_stops(self):
        for tag in ("v1", "v1-rc", "v1.2.0-rc1", "sync/test/main", ""):
            gh = FakeGitHub(["v1.1.0"], ["v1.2.0"])
            with self.assertRaises(rn.Stop, msg=tag):
                publish(gh, tag)
            self.assertEqual(gh.log, [])


class EveryOrder(unittest.TestCase):
    """A tag is pushed while PRs merge; the publish job and the PRs' jobs then run in any order, one at a time.

    No order may put a note in the wrong release without a failed job saying so."""

    def outcomes(self, tag, before, after):
        for order in itertools.permutations([None, *range(len(after))]):
            gh = FakeGitHub(["v1.3.0"], published=["v1.3.0"])
            for n, kind in enumerate(before, 1):
                draft(gh, f"{kind}: x", n, f"b{n}", text=entry(n))
            had_draft = bool(gh.drafts())
            gh.commits[tag] = {f"b{n}" for n in range(1, len(before) + 1)}
            stopped = False
            for job in order:
                if job is None:
                    try:
                        publish(gh, tag)
                    except rn.Stop:
                        stopped = True
                else:
                    draft(gh, f"{after[job]}: x", 50 + job, f"a{job}", text=entry(50 + job))
            yield had_draft, stopped, gh

    def test_no_order_is_silently_wrong(self):
        seen = collections.Counter()
        kinds = ("fix", "feat")
        for tag in ("v1.3.1", "v1.4.0", "v2.0.0", "v2.0.0+7"):
            for before in itertools.chain.from_iterable(itertools.product(kinds, repeat=n) for n in range(3)):
                for after in itertools.chain.from_iterable(itertools.product(kinds, repeat=n) for n in range(4)):
                    for had_draft, stopped, gh in self.outcomes(tag, before, after):
                        seen[tag, had_draft, stopped] += 1
                        drafted = "".join(gh.drafts().values())
                        for job in range(len(after)):  # a later PR is noted exactly once, and not in this release
                            self.assertEqual(drafted.count(f"(#{50 + job})"), 1)
                        if stopped:
                            continue
                        body = gh.published()[tag]
                        self.assertNotIn("(#5", body)
                        if had_draft:
                            for n in range(1, len(before) + 1):
                                self.assertIn(f"(#{n})", body)
        for tag in ("v2.0.0", "v2.0.0+7"):  # a tag above the draft's guess never needs a person
            self.assertEqual(seen[tag, True, True], 0)
        self.assertGreater(seen["v1.3.1", True, True], 0)  # a tag below the guess does: /release renames the draft first


class Prompt(unittest.TestCase):
    def test_one_track_has_no_track_line(self):
        text = rn.prompt(12, ONE, "")
        self.assertIn("gh pr diff 12", text)
        self.assertIn("(#12)", text)
        self.assertNotIn("TRACK", text)

    def test_several_tracks(self):
        text = rn.prompt(12, TWO, "Only mobile paths go to mobile-v.")
        for want in ("TRACK: ", "`v`", "`mobile-v`", "Only mobile paths go to mobile-v."):
            self.assertIn(want, text)
        with self.assertRaises(rn.Stop):
            rn.prompt(12, TWO, " ")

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
if "/tags" in path: print("v1.2.3\nv1.2.4")
elif "/compare/" in path: print("ahead")
elif "releases?" in path:
    print(json.dumps({"id": 5, "tag": "v1.2.4", "draft": True, "body": None}))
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

    PR = {"PR_NUMBER": "7", "PR_TITLE": "fix: $(touch pwned)", "MERGE_SHA": "abc", "TRACKS": "v0.1.0"}

    def test_draft(self):
        (self.dir / "release-entry.md").write_text(entry())
        _, log = self.run_cli("draft", **self.PR)
        self.assertFalse((self.dir / "pwned").exists())
        args, payload = log[-1]
        self.assertEqual(args, ["api", "-X", "POST", "repos/o/r/releases", "--input", "-"])
        self.assertEqual((payload["tag_name"], payload["name"], payload["draft"]), ("v1.2.5", "v1.2.5", True))
        self.assertIn("- Add thing (#7)", payload["body"])
        for a, _ in log[:-1]:  # every list is read to the end: gh stops at 30 releases by default
            if "compare" not in a[-1] and any("tags" in x or "releases" in x for x in a):
                self.assertIn("--paginate", a)

    def test_draft_stops_on_a_bad_or_missing_entry_before_any_write(self):
        out, log = self.run_cli("draft", rc=1, **self.PR)
        self.assertIn("release-entry.md", out)
        (self.dir / "release-entry.md").write_text("CATEGORY: Bug Fixes\n::error::x")
        out, log = self.run_cli("draft", rc=1, **self.PR)
        self.assertEqual(log, [])
        self.assertTrue(out.startswith("::error::"))

    def test_publish(self):
        (self.dir / "assets" / "sub").mkdir(parents=True)
        (self.dir / "assets" / "sub" / "a.zip").write_text("x")
        _, log = self.run_cli("publish", TAG="v1.2.4", LATEST="false", GENERATE_NOTES="true", ASSETS="assets")
        self.assertEqual(log[-2][0], ["release", "upload", "v1.2.4", "assets/sub/a.zip", "--clobber", "-R", "o/r"])
        self.assertEqual(log[-1], [["api", "-X", "PATCH", "repos/o/r/releases/5", "--input", "-"],
                                   {"tag_name": "v1.2.4", "name": "v1.2.4", "draft": False, "make_latest": "false"}])

    def test_publish_stops_when_the_named_files_are_missing(self):
        out, log = self.run_cli("publish", rc=1, TAG="v1.2.4", LATEST="true", GENERATE_NOTES="true", ASSETS="assets")
        self.assertIn("assets", out)
        self.assertEqual(log, [])

    def test_a_failed_read_is_not_an_empty_list(self):
        (self.dir / "release-entry.md").write_text(entry())
        for what in ("/tags", "releases?", "/compare/"):
            out, _ = self.run_cli("draft", rc=1, FAKE_FAIL=what, **self.PR)
            self.assertIn("HTTP 500", out)
        self.assertNotIn("POST", (self.dir / "log").read_text())

    def test_prompt_goes_to_the_step_output(self):
        out = self.dir / "out"
        self.run_cli("prompt", PR_NUMBER="7", TRACKS="v0.1.0", TRACK_GUIDE="", GITHUB_OUTPUT=str(out))
        first, *body, last = out.read_text().splitlines()
        self.assertEqual(first, f"text<<{last}")
        self.assertIn("gh pr diff 7", "\n".join(body))


if __name__ == "__main__":
    unittest.main()
