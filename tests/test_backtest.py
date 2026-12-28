"""scripts/backtest.py --check: which clean merges in the history broke the command?"""
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from gitfixture import ENV, HAS_MERGE_TREE, commit_all, git, make_repo, norm_lines, write

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backtest.py"


@unittest.skipUnless(HAS_MERGE_TREE, "needs git >= 2.38")
class Check(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = os.path.realpath(td.name)
        self.repo = make_repo(self.tmp, {"top.txt": "x\n"})
        self.log = Path(self.tmp, "log")

    def merge(self, name):
        """A branch that adds <name>.txt, merged into main after main moved on: always a clean parallel merge."""
        git(self.repo, "switch", "-q", "-c", name)
        write(self.repo, f"{name}.txt", "x\n")
        commit_all(self.repo, name)
        git(self.repo, "switch", "-q", "main")
        write(self.repo, f"main-{name}.txt", "x\n")
        commit_all(self.repo, f"main before {name}")
        git(self.repo, "merge", "-q", "--no-ff", "-m", f"merge {name}", name)

    def run_it(self, *args):
        p = subprocess.run([sys.executable, str(SCRIPT), *args], env=ENV, capture_output=True, text=True)
        return p.returncode, norm_lines(p.stdout), p.stderr

    def test_counts_broken_passed_and_unknown(self):
        for name in ("good", "bad", "red"):
            self.merge(name)
        # `bad` breaks only together with main-bad; everything that contains red.txt but not main-red fails alone
        command = "[ ! -f red.txt ] || [ -f main-red.txt ] || exit 1; [ -f red.txt ] || ! { [ -f bad.txt ] && [ -f main-bad.txt ] && echo boom; }"
        code, out, err = self.run_it("--check", command, self.repo)
        self.assertEqual(code, 0, err)
        text = "\n".join(out)
        self.assertIn("clean merges checked: 3 of 3", text)
        self.assertRegex(text, r"(?m)^1 33% broken: ")
        self.assertRegex(text, r"(?m)^1 33% passed$")
        self.assertRegex(text, r"(?m)^1 33% unknown: ")
        self.assertRegex(text, r"(?m)^broken [0-9a-f]{9} \d{4}-\d\d-\d\d merge bad$")
        self.assertIn("boom", out)

    def test_last_limits_the_merges_newest_first(self):
        for name in ("one", "two"):
            self.merge(name)
        code, out, err = self.run_it("--check", f"echo run >> {shlex.quote(str(self.log))}", "--last", "1", self.repo)
        self.assertEqual(code, 0, err)
        self.assertIn("clean merges checked: 1 of 2", "\n".join(out))
        self.assertEqual(len(self.log.read_text().splitlines()), 3)

    def test_merges_of_other_branches_are_counted_but_never_run(self):
        self.merge("mine")
        git(self.repo, "switch", "-q", "-c", "fetched")  # e.g. somebody else's branch
        git(self.repo, "switch", "-q", "-c", "theirs")
        write(self.repo, "theirs.txt", "x\n")
        commit_all(self.repo, "theirs")
        git(self.repo, "switch", "-q", "fetched")
        write(self.repo, "other.txt", "x\n")
        commit_all(self.repo, "other")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "merge theirs", "theirs")
        git(self.repo, "switch", "-q", "main")
        code, out, err = self.run_it("--check", f"ls >> {shlex.quote(str(self.log))}", self.repo)
        self.assertEqual(code, 0, err)
        self.assertNotIn("theirs.txt", self.log.read_text())
        self.assertIn("parallel merges: 2", out)
        self.assertIn("clean merges checked: 1 of 1", "\n".join(out))

    def test_without_check_nothing_runs(self):  # a guard
        self.merge("one")
        code, out, _ = self.run_it(self.repo)
        self.assertEqual(code, 0)
        self.assertIn("1 100% no shared file", out)
        self.assertNotIn("checked", "\n".join(out))


if __name__ == "__main__":
    unittest.main()
