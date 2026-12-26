"""Properties of the workflow files that a run would only show after the fact."""
from __future__ import annotations

import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import release_notes as rn  # noqa: E402

# claude.yml and claude-code-review.yml are installed from a template of their own.
FILES = {name: (ROOT / f".github/workflows/{name}.yml").read_text() for name in ("draft", "publish", "release-drafter", "release", "ci")}
FLOWS = {name: yaml.safe_load(text) for name, text in FILES.items()}
QUEUE = {"group": "release-drafter-publish", "queue": "max"}
SHARED = ("draft", "publish")


def on(flow):
    return flow[True]  # YAML 1.1 reads the key `on` as true


class Shared(unittest.TestCase):
    def test_permissions_are_the_least_each_job_needs(self):
        self.assertEqual({name: FLOWS[name]["permissions"] for name in SHARED}, {"draft": {}, "publish": {}})
        self.assertEqual({k: j["permissions"] for k, j in FLOWS["draft"]["jobs"].items()},
                         {"notes": {"contents": "read", "pull-requests": "read"}, "publish": {"contents": "write"}})
        self.assertEqual({k: j["permissions"] for k, j in FLOWS["publish"]["jobs"].items()},
                         {"publish": {"contents": "write", "pull-requests": "read"}})

    def test_the_caller_chooses_the_runner_and_the_default_is_hosted(self):
        for name in SHARED:
            for job, spec in FLOWS[name]["jobs"].items():
                self.assertEqual(spec["runs-on"], "${{ fromJSON(vars.LIGHT_RUNNER || '\"ubuntu-latest\"') }}", (name, job))

    def test_only_the_jobs_that_write_wait_in_the_queue(self):
        for name in SHARED:
            self.assertNotIn("concurrency", FLOWS[name])
            for job, spec in FLOWS[name]["jobs"].items():
                self.assertEqual(spec.get("concurrency"), QUEUE if job == "publish" else None, (name, job))

    def test_claude_runs_only_for_merged_prs_of_the_repository_itself(self):
        cond = FLOWS["draft"]["jobs"]["notes"]["if"]
        self.assertIn("pull_request.merged == true && ", cond)
        self.assertIn("head.repo.full_name == github.repository", cond)

    def test_only_a_stated_no_track_ends_the_run_early(self):
        jobs = FLOWS["draft"]["jobs"]
        steps = jobs["notes"]["steps"]
        after = steps[[s.get("id") for s in steps].index("prompt") + 1:]
        self.assertEqual([s.get("if") for s in after], ["steps.prompt.outputs.tracks != 'none'"] * 3)
        # Compared with the word, so an output that got lost still reaches the script, which stops on it.
        self.assertEqual(jobs["publish"]["if"], "needs.notes.outputs.tracks != 'none'")
        self.assertEqual(jobs["notes"]["outputs"]["tracks"], "${{ steps.prompt.outputs.tracks }}")

    def test_what_the_steps_tell_the_script(self):
        def env(job, command):
            return next(s["env"] for s in FLOWS["draft"]["jobs"][job]["steps"] if command in s.get("run", ""))
        given = {"TRACKS": "${{ inputs.tracks }}", "TRACK_PATHS": "${{ inputs.track-paths }}"}
        self.assertLessEqual({**given, "TRACK_GUIDE": "${{ inputs.track-guide }}"}.items(), env("notes", "release_notes.py prompt").items())
        self.assertLessEqual({**given, "PR_TRACKS": "${{ needs.notes.outputs.tracks }}", "ENTRY": "${{ needs.notes.outputs.entry }}"}.items(),
                             env("publish", "release_notes.py draft").items())

    def test_claude_gets_the_whole_file_list(self):
        run = next(s["run"] for s in FLOWS["draft"]["jobs"]["notes"]["steps"] if "pr.md" in s.get("run", ""))
        gh = """#!/bin/sh
        case "$*" in
          "pr view 7 --json title,body -q "*) echo TITLE AND BODY ;;
          "api --paginate repos/o/r/pulls/7/files?per_page=100 -q "*) [ -z "$FAIL" ] && echo EVERY FILE ;;
          "pr diff 7") echo DIFF ;;
          *) exit 9 ;;
        esac"""  # gh pr view knows the files too, but stops at 100
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "gh").write_text(gh)
            (tmp / "gh").chmod(0o755)
            (tmp / "step.sh").write_text(run)
            for fail in ("", "1"):
                env = {"PATH": f"{tmp}:{os.environ['PATH']}", "GH_REPO": "o/r", "PR_NUMBER": "7", "FAIL": fail}
                done = subprocess.run(["bash", "-e", "step.sh"], cwd=tmp, env=env)
                self.assertEqual(done.returncode != 0, bool(fail))
                if not fail:
                    self.assertEqual((tmp / ".release-notes/pr.md").read_text(), "TITLE AND BODY\nEVERY FILE\n")

    def test_the_claude_token_reaches_the_claude_step_only(self):
        self.assertEqual(FILES["draft"].count("secrets.CLAUDE_CODE_OAUTH_TOKEN"), 1)
        self.assertNotIn("CLAUDE", FILES["publish"])
        self.assertTrue(on(FLOWS["draft"])["workflow_call"]["secrets"]["CLAUDE_CODE_OAUTH_TOKEN"]["required"])

    def test_claude_can_only_read_and_write_the_entry(self):
        step = next(s for s in FLOWS["draft"]["jobs"]["notes"]["steps"] if "claude-code-action" in s.get("uses", ""))
        args = shlex.split(step["with"]["claude_args"])
        got = dict(zip(args[::2], args[1::2]))
        self.assertEqual({k: got[k] for k in ("--permission-mode", "--setting-sources", "--tools", "--allowedTools", "--disallowedTools")}, {
            "--permission-mode": "dontAsk", "--setting-sources": "user", "--tools": "Read,Grep,Glob,Write",
            "--allowedTools": "Read(./**),Edit(./release-entry.md)", "--disallowedTools": "Read(./.git/**)"})
        self.assertEqual(step["with"]["github_token"], "${{ secrets.GITHUB_TOKEN }}")  # not the app's write token

    def test_no_file_from_another_job_can_replace_the_scripts(self):
        self.assertNotIn("artifact@", FILES["draft"])
        steps = FLOWS["publish"]["jobs"]["publish"]["steps"]
        self.assertEqual(steps[0]["run"], "rm -rf assets")  # a runner that keeps its files would attach old ones
        self.assertEqual(steps[0]["if"], steps[1]["if"])
        self.assertIn("download-artifact@", steps[1]["uses"])
        self.assertEqual(steps[1]["with"]["path"], "assets")
        # One folder per artifact: merged, files of the same name would replace each other before the script can tell.
        self.assertNotIn("merge-multiple", steps[1]["with"])
        self.assertEqual(steps[2]["with"]["path"], ".release-notes")

    def test_scripts_come_from_the_workflows_own_commit(self):
        for name in SHARED:
            for job, spec in FLOWS[name]["jobs"].items():
                own = [s["with"] for s in spec["steps"] if s.get("with", {}).get("path") == ".release-notes"]
                self.assertEqual([(w["repository"], w["ref"]) for w in own],
                                 [("${{ job.workflow_repository }}", "${{ job.workflow_sha }}")], (name, job))


class Everywhere(unittest.TestCase):
    def steps(self):
        for name, flow in FLOWS.items():
            for job in flow["jobs"].values():
                for step in job.get("steps", []):
                    yield name, step

    def test_actions_are_pinned_and_leave_no_token_behind(self):
        for name, step in self.steps():
            if "uses" in step:
                self.assertRegex(step["uses"], r"@[0-9a-f]{40}$", name)
                if "checkout@" in step["uses"]:
                    self.assertIs(step["with"]["persist-credentials"], False, name)

    def test_no_failure_is_passed_over(self):
        for name in FILES:
            self.assertNotIn("continue-on-error", FILES[name], name)
            self.assertNotIn("|| true", FILES[name], name)

    def test_no_expression_is_pasted_into_a_script(self):
        for name, step in self.steps():
            self.assertNotIn("${{", step.get("run", ""), name)

    def test_every_variable_the_script_reads_is_set(self):
        reads = {"prompt": {"GH_TOKEN", "GH_REPO", "PR_NUMBER", "TRACKS", "TRACK_PATHS", "TRACK_GUIDE"},
                 "draft": {"GH_TOKEN", "GH_REPO", "PR_NUMBER", "PR_TITLE", "MERGE_SHA", "TRACKS", "TRACK_PATHS", "PR_TRACKS", "ENTRY"},
                 "publish": {"GH_TOKEN", "GH_REPO", "TAG", "LATEST", "GENERATE_NOTES", "ASSETS"}}
        found = {}
        for _, step in self.steps():
            if m := re.search(r"release_notes\.py (\w+)", step.get("run", "")):
                found[m[1]] = set(step["env"])
        self.assertEqual(found, reads)


class Callers(unittest.TestCase):
    """This repository's own callers and the README's examples must fit the shared workflows."""

    def callers(self):
        for name in ("release-drafter", "release"):
            for job in FLOWS[name]["jobs"].values():
                yield name, job
        for block in re.findall(r"```yaml\n(.*?)```", (ROOT / "README.md").read_text(), re.S):
            if block.startswith(" "):
                block = "jobs:\n  notes:\n    permissions: {contents: write, pull-requests: read}\n" + block + \
                        "    secrets: {CLAUDE_CODE_OAUTH_TOKEN: x}\n"
            for job in yaml.safe_load(block)["jobs"].values():
                if "uses" in job:
                    yield "README", job

    def test_inputs_secrets_and_permissions(self):
        seen = set()
        for where, job in self.callers():
            called = re.search(r"/\.github/workflows/(\w+)\.yml(@v1)?$", job["uses"])[1]
            call = on(FLOWS[called])["workflow_call"]
            seen.add((where, called))
            self.assertLessEqual(set(job.get("with", {})), set(call["inputs"]), where)
            self.assertEqual(set(job.get("secrets", {})), set(call.get("secrets", {})), where)
            if "track-paths" in job.get("with", {}):
                rn.parse_track_paths(job["with"]["track-paths"], rn.parse_tracks(job["with"]["tracks"]))
            need = {}
            for inner in FLOWS[called]["jobs"].values():
                for scope, level in inner["permissions"].items():
                    need[scope] = max(level, need.get(scope, ""))  # "write" > "read"
            self.assertEqual(job["permissions"], need, where)
            self.assertNotIn("concurrency", job, "a caller in the queue would wait for its own inner job")
        self.assertEqual(seen, {("release-drafter", "draft"), ("release", "publish"), ("README", "draft"), ("README", "publish")})


if __name__ == "__main__":
    unittest.main()
