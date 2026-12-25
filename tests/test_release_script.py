"""scripts/release.py against a local bare repository (no network)."""
from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


class ReleaseScript(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = pathlib.Path(tmp.name)
        self.origin, self.src = base / "origin.git", base / "src"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=base)
        self.git("clone", "-q", str(self.origin), str(self.src), cwd=base)
        for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
            self.git("config", key, value)
        self.git("checkout", "-q", "-B", "main")
        (self.src / "scripts").mkdir()
        (self.src / "tests").mkdir()
        shutil.copy(ROOT / "scripts/release.py", self.src / "scripts/release.py")
        (self.src / "tests/test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test(self): pass\n")
        (self.src / ".gitignore").write_text("__pycache__/\n")
        self.first = self.commit("one")
        self.git("push", "-q", "origin", "main")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.src, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, text):
        (self.src / "file").write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", text)
        return self.git("rev-parse", "HEAD")

    def run_script(self, *args, rc=0):
        p = subprocess.run([sys.executable, "scripts/release.py", *args], cwd=self.src, capture_output=True, text=True)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def tags(self):
        out = self.git("for-each-ref", "--format=%(refname:short) %(objectname)", "refs/tags", cwd=self.origin)
        return dict(line.split() for line in out.splitlines())

    def test_a_release_pins_a_tag_and_moves_v1_and_rollback_moves_it_back(self):
        self.run_script("v1.0.0")
        self.assertEqual(self.tags(), {"v1": self.first, "v1.0.0": self.first})
        second = self.commit("two")
        self.git("push", "-q", "origin", "main")
        self.run_script("v1.1.0")
        self.assertEqual(self.tags(), {"v1": second, "v1.0.0": self.first, "v1.1.0": second})
        self.run_script("--rollback", "v1.0.0")
        self.assertEqual(self.tags()["v1"], self.first)
        self.assertEqual(self.tags()["v1.1.0"], second)

    def test_a_used_version_or_an_unpublished_rollback_is_refused(self):
        self.run_script("v1.0.0")
        before = self.tags()
        self.assertIn("already", self.run_script("v1.0.0", rc=1))
        self.assertIn("v1.9.9", self.run_script("--rollback", "v1.9.9", rc=1))
        self.assertIn("vX.Y.Z", self.run_script("--rollback", "v1-rc", rc=1))
        self.assertEqual(self.tags(), before)

    def test_a_version_someone_else_releases_meanwhile_is_not_overwritten(self):
        other = self.git("commit-tree", "HEAD^{tree}", "-m", "other")
        (self.src / "tests/test_ok.py").write_text(  # the tests run between the first check and the push
            "import subprocess, unittest\nclass T(unittest.TestCase):\n    def test(self):\n"
            f"        subprocess.run(['git', 'push', '-q', 'origin', '{other}:refs/tags/v1.0.0'], check=True)\n")
        self.commit("race")
        self.git("push", "-q", "origin", "main")
        self.assertIn("push --atomic", self.run_script("v1.0.0", rc=1))
        self.assertEqual(self.tags(), {"v1.0.0": other})

    def test_only_the_tested_clean_tip_of_main_is_released(self):
        self.commit("not pushed")
        self.assertIn("origin/main", self.run_script("v1.0.0", rc=1))
        self.git("push", "-q", "origin", "main")
        (self.src / "file").write_text("dirty")
        self.assertIn("uncommitted", self.run_script("v1.0.0", rc=1))
        (self.src / "tests/test_ok.py").write_text("raise SystemExit(1)")
        self.commit("broken")
        self.git("push", "-q", "origin", "main")
        self.assertIn("tests failed", self.run_script("v1.0.0", rc=1))
        self.assertEqual(self.tags(), {})

    def test_a_candidate_moves_only_v1_rc_and_must_be_pushed(self):
        self.run_script("v1.0.0")
        self.git("checkout", "-q", "-b", "try")
        candidate = self.commit("candidate")
        self.assertIn("push", self.run_script("--rc", rc=1))
        self.git("push", "-q", "origin", "try")
        self.run_script("--rc")
        self.assertEqual(self.tags(), {"v1": self.first, "v1.0.0": self.first, "v1-rc": candidate})

    def test_the_major_tag_follows_the_version(self):
        self.run_script("v2.0.0")
        self.assertEqual(self.tags(), {"v2": self.first, "v2.0.0": self.first})
        for bad in ("2.0.0", "v2", "v2.0", "v2.0.0-rc1"):
            self.assertIn("vX.Y.Z", self.run_script(bad, rc=1))

    def test_dry_run_and_no_arguments_change_nothing(self):
        self.assertIn("v1.0.0", self.run_script("v1.0.0", "--dry-run"))
        self.run_script(rc=2)
        self.assertEqual(self.tags(), {})


if __name__ == "__main__":
    unittest.main()
