"""`radar --check`: clean merges that break, against real git repos."""
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from gitfixture import ENV, HAS_MERGE_TREE, add_detached, add_worktree, commit_all, edit_line, git, lines, make_repo, norm_lines, run_cli, write

UNITTEST = f"{shlex.quote(sys.executable)} -m unittest"
BOTH = "[ -f a.txt ] && [ -f b.txt ]"  # true only in the merged tree of plain_repo()


def billing_test(args: str) -> str:
    return ("import unittest\nfrom billing import charge\n\n\nclass T(unittest.TestCase):\n"
            f"    def test_charge(self):\n        self.assertEqual(charge({args}), 5)\n")


REFUND_TEST = ("import unittest\nfrom refund import refund\n\n\nclass T(unittest.TestCase):\n"
               "    def test_refund(self):\n        self.assertEqual(refund(5), -5)\n")


@unittest.skipUnless(HAS_MERGE_TREE, "needs git >= 2.38")
class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = os.path.realpath(td.name)
        env = mock.patch.dict(os.environ, ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.log = Path(self.tmp, "log")  # outside every tree: what the command itself saw
        self.to_log = f">> {shlex.quote(str(self.log))}"

    def logged(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def check(self, repo, command, *extra):
        """(exit code, the `check` part of the JSON report or None)"""
        code, out, err = run_cli("--repo", repo, "--json", "--check", command, *extra)
        self.assertTrue(out, err)
        return code, json.loads(out).get("check")

    def billing_repo(self, commit=True):
        """agent-a makes a parameter required; agent-b adds a caller that does not pass it."""
        repo = make_repo(self.tmp, {"billing.py": "def charge(amount, currency='EUR'):\n    return amount\n",
                                    "test_billing.py": billing_test("5")})
        a, b = add_worktree(repo, "agent-a"), add_worktree(repo, "agent-b")
        write(a, "billing.py", "def charge(amount, currency):\n    return amount\n")
        write(a, "test_billing.py", billing_test("5, 'EUR'"))
        write(b, "refund.py", "from billing import charge\n\n\ndef refund(amount):\n    return -charge(amount)\n")
        write(b, "test_refund.py", REFUND_TEST)
        if commit:
            commit_all(a, "currency is required")
            commit_all(b, "refund")
        return repo, a, b

    def plain_repo(self, files=None):
        """agent-a adds a.txt, agent-b adds b.txt."""
        repo = make_repo(self.tmp, files or {"top.txt": "top\n"})
        a, b = add_worktree(repo, "agent-a"), add_worktree(repo, "agent-b")
        for path, name in ((a, "a.txt"), (b, "b.txt")):
            write(path, name, "x\n")
            commit_all(path, name)
        return repo, a, b

    def assert_dead(self, pid: int):
        for _ in range(40):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        self.fail(f"process {pid} was still running after the check")


class Verdict(Base):
    def test_broken_pair_table(self):
        repo, _, _ = self.billing_repo()
        code, out, _ = run_cli("--repo", repo, "--check", UNITTEST)
        self.assertEqual(code, 1, "radar calls the broken pair safe")
        got = norm_lines(out)
        for expected in [
            f"CHECK {UNITTEST}",
            "passed agent-a",
            "passed agent-b",
            "broken agent-a <> agent-b both pass alone; merged tree failed twice (exit 1)",
            "TypeError: charge() missing 1 required positional argument: 'currency'",
            "FAILED (errors=1)",
            "0 conflict · 0 risk · 4 safe · 0 unknown · 1 broken (exit 1)",
        ]:
            self.assertIn(expected, got)

    def test_broken_pair_json(self):
        repo, _, _ = self.billing_repo()
        code, check = self.check(repo, UNITTEST)
        self.assertEqual(code, 1, "radar calls the broken pair safe")
        self.assertEqual((check["command"], check["timeout"]), (UNITTEST, 300))
        ok = {"status": "passed", "exit_code": 0, "reason": None, "untracked": 0, "output": None}
        self.assertEqual(check["worktrees"], [{"name": "agent-a", **ok}, {"name": "agent-b", **ok}])
        [pair] = check["pairs"]
        self.assertIn("TypeError: charge() missing 1 required", pair.pop("output"))
        self.assertEqual(pair, {"a": "agent-a", "b": "agent-b", "status": "broken", "exit_code": 1,
                                "reason": "both pass alone; merged tree failed twice"})

    def test_uncommitted_tracked_work_counts(self):
        repo, _, b = self.billing_repo(commit=False)  # a: unstaged edits; b: staged new files
        git(b, "add", "-A")
        code, _ = self.check(repo, UNITTEST)
        self.assertEqual(code, 1, "the uncommitted break was missed")

    def test_side_that_fails_alone_is_not_blamed_on_the_pair(self):
        repo, _, _ = self.plain_repo()
        code, check = self.check(repo, f"echo run {self.to_log}; [ ! -f b.txt ]")
        self.assertEqual(code, 2)
        self.assertEqual([(w["name"], w["status"]) for w in check["worktrees"]], [("agent-a", "passed"), ("agent-b", "failed")])
        self.assertEqual([(p["status"], p["reason"]) for p in check["pairs"]], [("unknown", "agent-b fails alone")])
        self.assertEqual(len(self.logged()), 2)  # the merged tree could not prove anything

    def test_fail_then_pass_is_unknown(self):
        repo, _, _ = self.plain_repo()
        flag = shlex.quote(os.path.join(self.tmp, "flag"))
        code, check = self.check(repo, f"if {BOTH} && [ ! -e {flag} ]; then touch {flag}; exit 1; fi")
        self.assertEqual(code, 2)
        self.assertEqual(check["pairs"][0]["status"], "unknown")

    def test_command_not_found_is_unknown(self):
        repo, _, _ = self.plain_repo()
        code, check = self.check(repo, "no-such-command-radar")
        self.assertEqual(code, 2)
        self.assertEqual({x["status"] for x in check["worktrees"] + check["pairs"]}, {"unknown"})

    def test_conflicting_pairs_are_not_run(self):
        repo = make_repo(self.tmp, {"f.txt": lines(5)})
        for name in ("agent-a", "agent-b"):
            path = add_worktree(repo, name)
            edit_line(path, "f.txt", 3, name)
            commit_all(path, name)
        c = add_worktree(repo, "agent-c")
        write(c, "c.txt", "x\n")
        commit_all(c, "c")
        code, check = self.check(repo, f"echo run {self.to_log}")
        self.assertEqual(len(self.logged()), 5)  # three sides, two clean pairs
        self.assertEqual([(p["a"], p["b"]) for p in check["pairs"]], [("agent-a", "agent-c"), ("agent-b", "agent-c")])
        self.assertEqual(code, 1)

    def test_conflict_in_ignored_path_is_unknown(self):
        repo, a, b = self.plain_repo()
        for path in (a, b):
            write(path, ".swarm/state", path)
            commit_all(path, "state")
        code, check = self.check(repo, f"echo run {self.to_log}")
        self.assertEqual(code, 2)
        self.assertEqual([p["status"] for p in check["pairs"]], ["unknown"])
        self.assertEqual(self.logged(), [])

    def test_broken_wins_over_unknown(self):
        repo, _, _ = self.billing_repo()
        c = add_worktree(repo, "agent-c")
        write(c, "test_c.py", "raise RuntimeError\n")
        commit_all(c, "c")
        code, check = self.check(repo, UNITTEST)
        self.assertEqual(code, 1)
        self.assertEqual([p["status"] for p in check["pairs"]], ["broken", "unknown", "unknown"])

    def test_untracked_files_are_mentioned(self):
        repo, _, b = self.plain_repo()
        write(b, "new1.txt", "x\n")
        write(b, "new2.txt", "x\n")
        _, out, _ = run_cli("--repo", repo, "--check", "true")
        self.assertIn("passed agent-b 2 untracked files not included", norm_lines(out))

    def test_output_is_escaped(self):
        repo, _, _ = self.plain_repo()
        code, out, _ = run_cli("--repo", repo, "--check", f"if {BOTH}; then printf 'bad \\033[2J\\n'; exit 1; fi")
        self.assertEqual(code, 1)
        self.assertIn("bad \\x1b[2J", out)
        self.assertNotIn("\x1b", out)


class Trees(Base):
    def test_export_ignored_files_are_there(self):
        repo, _, _ = self.plain_repo({".gitattributes": "hidden.txt export-ignore\n", "hidden.txt": "x\n"})
        self.check(repo, f"ls {self.to_log}")
        self.assertEqual(self.logged().count("hidden.txt"), 3)

    def test_repo_option_may_point_to_a_subfolder(self):
        repo, _, _ = self.plain_repo({"top.txt": "x\n", "sub/x.txt": "x\n"})
        self.check(os.path.join(repo, "sub"), f"ls {self.to_log}")
        self.assertEqual(self.logged().count("top.txt"), 3)

    def test_bare_repo_with_worktrees(self):
        repo, _, _ = self.plain_repo()
        bare = os.path.join(self.tmp, "bare.git")
        git(self.tmp, "clone", "-q", "--bare", repo, bare)
        for name in ("agent-a", "agent-b"):
            git(bare, "worktree", "add", "-q", os.path.join(self.tmp, name), name)
        self.check(bare, f"ls {self.to_log}")
        self.assertEqual(self.logged().count("top.txt"), 3)

    def test_line_endings_follow_the_tree_itself(self):
        repo, a, _ = self.plain_repo({".gitattributes": "*.crlf eol=crlf\n", "x.crlf": "1\n2\n"})
        write(a, ".gitattributes", "*.crlf eol=lf\n")
        commit_all(a, "lf")
        self.check(repo, f"tr -cd '\\r' < x.crlf | wc -c {self.to_log}")
        self.assertEqual([int(n) for n in self.logged()], [0, 2, 0])  # a, b, merged

    def test_same_tree_runs_once(self):
        repo, a, b = self.plain_repo()
        git(b, "reset", "-q", "--hard", "agent-a")
        write(a, "more.txt", "x\n")
        commit_all(a, "more")  # b is contained in a: the merged tree is a's tree
        self.check(repo, f"echo run {self.to_log}")
        self.assertEqual(len(self.logged()), 2)

    def test_one_retry_in_a_fresh_folder(self):
        repo, _, _ = self.plain_repo()
        self.check(repo, f"[ -e dirt ] && echo dirty {self.to_log} || echo fresh {self.to_log}; touch dirt; ! {{ {BOTH}; }}")
        self.assertEqual(self.logged(), ["fresh"] * 4)  # a, b, merged, merged again

    def test_git_variables_are_not_inherited(self):
        repo, _, _ = self.plain_repo()
        self.check(repo, f"env | grep '^GIT_' {self.to_log}; echo ran {self.to_log}")
        self.assertEqual(self.logged(), ["ran"] * 3)

    def test_repo_is_untouched(self):
        repo, a, _ = self.plain_repo()
        write(a, "top.txt", "edited\n")
        run_cli("--repo", repo)

        def state():
            gitdir = Path(repo, ".git")
            meta = {str(p): p.read_bytes() for p in gitdir.rglob("*") if p.is_file() and gitdir / "objects" not in p.parents}
            files = {str(p): p.read_bytes() for p in Path(repo).rglob("*") if p.is_file() and gitdir not in p.parents}
            return meta, files

        before = state()
        self.check(repo, f"echo changed > top.txt; echo run {self.to_log}")
        self.assertEqual(state(), before)
        self.assertEqual(len(self.logged()), 3)


class Processes(Base):
    def setUp(self):
        super().setUp()
        self.scratch = os.path.join(self.tmp, "scratch")
        os.mkdir(self.scratch)
        os.environ["TMPDIR"] = self.scratch

    def radar(self, repo, *args):
        # Default SIGINT, as in a terminal: a test run started with `&` would pass on "ignore Ctrl-C".
        return subprocess.Popen([sys.executable, "-m", "radar", "--repo", repo, *args],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))

    def test_timeout_kills_the_whole_group(self):
        repo, _, _ = self.plain_repo()
        p = self.radar(repo, "--json", "--check-timeout", "1", "--check", f"sleep 60 & echo $! {self.to_log}; wait")
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 2, err)
        check = json.loads(out)["check"]
        self.assertEqual({x["status"] for x in check["worktrees"] + check["pairs"]}, {"unknown"})
        self.assertIn("timed out after 1 s", check["worktrees"][0]["reason"])
        for pid in self.logged():
            self.assert_dead(int(pid))

    def test_background_process_is_killed_after_a_normal_run(self):
        repo, _, _ = self.plain_repo()
        self.radar(repo, "--check", f"sleep 60 & echo $! {self.to_log}").communicate(timeout=30)
        self.assertEqual(len(self.logged()), 3)
        for pid in self.logged():
            self.assert_dead(int(pid))

    def test_temp_folder_is_deleted(self):
        repo, _, _ = self.plain_repo()
        self.radar(repo, "--check", f"pwd -P {self.to_log}; mkdir ro; touch ro/f; chmod 500 ro").communicate(timeout=30)
        self.assertEqual([p.startswith(self.scratch + os.sep) for p in self.logged()], [True] * 3)
        self.assertEqual(os.listdir(self.scratch), [])

    def test_ctrl_c_kills_and_cleans_up(self):
        repo, _, _ = self.plain_repo()
        p = self.radar(repo, "--check", f"echo $$ {self.to_log}; sleep 60")
        self.addCleanup(p.communicate)
        end = time.monotonic() + 15
        while not self.logged() and p.poll() is None and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(len(self.logged()), 1, "the command never started")
        p.send_signal(signal.SIGINT)
        code = p.wait(timeout=15)
        self.assertNotEqual(code, 0)
        self.assertEqual(os.listdir(self.scratch), [])
        self.assert_dead(int(self.logged()[0]))
        self.assertEqual(code, 130)
        self.assertEqual(p.stderr.read().splitlines(), ["radar: check 1/3 agent-a", "radar: interrupted"])


class SameName(Base):
    def test_detached_worktrees_at_one_commit(self):
        repo = make_repo(self.tmp, {"top.txt": "x\n"})
        names = []
        for n in "123":
            path = add_detached(repo, f"d{n}")
            write(path, f"{n}.txt", "x\n")
            git(path, "add", "-A")
            names.append(f"detached@{git(repo, 'rev-parse', 'main')[:7]} (d{n})")
        code, check = self.check(repo, "! { [ -f 1.txt ] && [ -f 2.txt ]; }")
        self.assertEqual(code, 1, "d1 <> d2 was lost")
        d1, d2, d3 = names
        self.assertEqual([(p["a"], p["b"], p["status"]) for p in check["pairs"]],
                         [(d1, d2, "broken"), (d1, d3, "passed"), (d2, d3, "passed")])
        self.assertEqual([w["name"] for w in check["worktrees"]], names)


class BehindTheBase(Base):
    def main_moves(self, repo, files):
        for name, text in files.items():
            write(repo, name, text)
        commit_all(repo, "main moves on")

    def verdicts(self, check):
        return [(p["a"], p["b"], p["status"]) for p in check["pairs"]]

    def old_caller(self):
        """agent-a calls charge() the old way; main has made the parameter required since."""
        repo = make_repo(self.tmp, {"billing.py": "def charge(amount, currency='EUR'):\n    return amount\n",
                                    "test_billing.py": billing_test("5"), "README": "x\n"})
        a = add_worktree(repo, "agent-a")
        write(a, "refund.py", "from billing import charge\n\n\ndef refund(amount):\n    return -charge(amount)\n")
        write(a, "test_refund.py", REFUND_TEST)
        commit_all(a, "refund")
        self.main_moves(repo, {"billing.py": "def charge(amount, currency):\n    return amount\n", "test_billing.py": billing_test("5, 'EUR'")})
        return repo

    def test_the_base_is_blamed_not_the_other_worktree(self):
        repo = self.old_caller()
        b = add_worktree(repo, "agent-b")
        write(b, "README", "y\n")
        commit_all(b, "readme")
        code, check = self.check(repo, UNITTEST)
        self.assertEqual(self.verdicts(check), [("agent-a", "main", "broken"), ("agent-a", "agent-b", "unknown")])
        self.assertIn("agent-a breaks with main", check["pairs"][1]["reason"])
        self.assertEqual(code, 1)

    def test_the_only_worktree(self):
        repo = self.old_caller()
        code, out, _ = run_cli("--repo", repo, "--check", UNITTEST)
        self.assertEqual(code, 1)
        self.assertIn("broken agent-a <> main both pass alone; merged tree failed twice (exit 1)", norm_lines(out))

    def test_a_failing_base_blames_nobody(self):
        repo = make_repo(self.tmp, {"top.txt": "x\n"})
        a = add_worktree(repo, "agent-a")
        self.main_moves(repo, {"bad.txt": "x\n"})
        b = add_worktree(repo, "agent-b")
        for path, name in ((a, "a.txt"), (b, "fix.txt")):
            write(path, name, "x\n")
            commit_all(path, name)
        # main fails, a and b pass, a + b fails: main's fault as far as anyone can tell
        code, check = self.check(repo, "[ ! -f bad.txt ] || { [ -f fix.txt ] && [ ! -f a.txt ]; }")
        self.assertEqual(self.verdicts(check), [("agent-a", "main", "unknown"), ("agent-a", "agent-b", "unknown")])
        self.assertEqual(check["pairs"][0]["reason"], "main fails alone")
        self.assertIn("main", check["pairs"][1]["reason"])
        self.assertEqual({w["name"]: w["status"] for w in check["worktrees"]}, {"main": "failed", "agent-a": "passed", "agent-b": "passed"})
        self.assertEqual(code, 2)

    def test_a_git_conflict_with_the_base_is_no_reason_to_blame_a_pair(self):
        repo = make_repo(self.tmp, {"f.txt": lines(5)})
        a = add_worktree(repo, "agent-a")
        edit_line(a, "f.txt", 3, "a")
        write(a, "a.txt", "x\n")
        commit_all(a, "a")
        self.main_moves(repo, {"m.txt": "x\n"})
        b = add_worktree(repo, "agent-b")  # has m.txt, but not main's later edit of f.txt
        write(b, "b.txt", "x\n")
        commit_all(b, "b")
        edit_line(repo, "f.txt", 3, "main")
        commit_all(repo, "main edits the same line")
        code, check = self.check(repo, "! { [ -f a.txt ] && [ -f m.txt ]; }")
        self.assertEqual(self.verdicts(check), [("agent-b", "main", "passed"), ("agent-a", "agent-b", "unknown")])
        self.assertEqual(code, 1)  # the git conflict

    def test_a_pair_that_carries_nothing_newer_keeps_its_verdict(self):
        repo, _, _ = self.plain_repo()
        self.main_moves(repo, {"m.txt": "x\n"})
        _, check = self.check(repo, f"! {{ {BOTH}; }} && ! {{ [ -f a.txt ] && [ -f m.txt ]; }}")
        self.assertEqual(self.verdicts(check), [("agent-a", "main", "broken"), ("agent-b", "main", "passed"), ("agent-a", "agent-b", "broken")])

    def test_uncommitted_work_on_the_base_branch_is_told_apart(self):
        repo, _, b = self.plain_repo()
        git(repo, "worktree", "remove", b)
        self.main_moves(repo, {"m.txt": "x\n"})
        write(repo, "top.txt", "edited\n")
        _, check = self.check(repo, "true")
        self.assertEqual(self.verdicts(check), [("agent-a", "main (base)", "passed"), ("main", "agent-a", "passed")])


    def test_conflict_with_uncommitted_work_on_main_does_not_skip_the_base(self):
        repo = make_repo(self.tmp, {"f.txt": lines(5)})
        git(repo, "switch", "-q", "-c", "agent-a")
        edit_line(repo, "f.txt", 3, "a")
        commit_all(repo, "a")
        linked = os.path.join(self.tmp, "linked")  # not the first worktree: the pair is (agent-a, main) for both mains
        git(repo, "worktree", "add", "-q", linked, "main")
        self.main_moves(linked, {"m.txt": "x\n"})
        edit_line(linked, "f.txt", 3, "uncommitted")
        code, check = self.check(repo, "true")
        self.assertEqual(code, 1)
        self.assertEqual(self.verdicts(check), [("agent-a", "main (base)", "passed")])


class Progress(Base):
    def test_one_line_per_run_on_stderr(self):
        repo, _, _ = self.plain_repo()
        for extra in ([], ["--json"]):
            with self.subTest(extra):
                _, out, err = run_cli("--repo", repo, "--check", f"! {{ {BOTH}; }}", *extra)
                self.assertEqual(err.splitlines(), ["radar: check 1/3 agent-a", "radar: check 2/3 agent-b",
                                                    "radar: check 3/3 agent-a <> agent-b", "radar: check 3/3 agent-a <> agent-b (retry)"])
                self.assertNotIn("radar: check", out)


class Usage(Base):
    def test_bad_arguments(self):
        repo, _, _ = self.plain_repo()
        for args in (["--check", " "], ["--check", "true", "--check-timeout", "0"], ["--check-timeout", "5"]):
            with self.subTest(args):
                self.assertEqual(run_cli("--repo", repo, *args)[0], 64)

    def test_temp_folder_inside_the_repo_is_refused(self):
        repo, _, b = self.plain_repo()
        for inside in (repo, b):
            with self.subTest(inside), mock.patch.object(tempfile, "tempdir", inside):
                self.assertEqual(run_cli("--repo", repo, "--check", "true")[0], 64)

    def test_without_check_nothing_changes(self):  # a guard: green before the feature too
        repo, _, _ = self.billing_repo()
        code, out, _ = run_cli("--repo", repo)
        self.assertEqual((code, norm_lines(out)[-1]), (0, "0 conflict · 0 risk · 4 safe · 0 unknown (exit 0)"))
        self.assertNotIn("CHECK", out)
        self.assertNotIn("check", json.loads(run_cli("--repo", repo, "--json")[1]))


if __name__ == "__main__":
    unittest.main()
