"""`radar --check`: run the user's command on each side and on the merged tree of every clean pair.

A worktree that is behind the base is also paired with the base, so that what the base broke is not blamed on others.
Trees are unpacked in a temp folder outside the repo. This executes code from every worktree,
so only the CLI may call it, never `radar hook` or the GitHub Action.
"""
import dataclasses
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from itertools import combinations

from radar import git
from radar.merge import trial_merge
from radar.model import CheckedPair, CheckedWorktree, CheckResult, CheckRun, Report, WorktreeChanges
from radar.report import _safe
from radar.scan import ScanError

OUTPUT_LINES = 20
OUTPUT_BYTES = 64 << 10


def _unknown(reason: str) -> CheckRun:
    return CheckRun("unknown", reason=reason)


def _delete(folder: str) -> None:
    for parent, dirs, _ in os.walk(folder):
        for d in dirs:  # a folder the command made read-only cannot be emptied
            path = os.path.join(parent, d)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
    shutil.rmtree(folder, ignore_errors=True)
    if os.path.exists(folder):
        print(f"radar: could not delete {folder}", file=sys.stderr)


def _unpack(git_dir: str, tree: str, folder: str) -> str | None:
    """Write the tree into the folder; returns an error or None. Not `git archive`: it drops export-ignore paths."""
    # GIT_WORK_TREE = the folder: works for bare repos and from a subfolder, and .gitattributes come from the tree.
    env = {"GIT_DIR": git_dir, "GIT_WORK_TREE": folder, "GIT_INDEX_FILE": folder + ".index"}
    for args in (["read-tree", tree], ["checkout-index", "-a", f"--prefix={folder}/"]):
        r = git.run(["-c", f"core.hooksPath={os.devnull}", *args], folder, env=env)
        if not r.ok:
            return f"cannot unpack the tree: {r.err_line}"
    return None


def _execute(command: str, folder: str, timeout: int) -> CheckRun:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}  # git in the command must not find the repo
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(command, shell=True, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = p.wait(timeout)
        except subprocess.TimeoutExpired:
            code = None
        finally:  # also on Ctrl-C, and after a normal end: a leftover server would block the next run
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):  # nothing left (macOS says EPERM for zombies)
                pass
            p.wait()
        if code == 0:
            return CheckRun("passed", 0)
        out.seek(max(0, out.seek(0, os.SEEK_END) - OUTPUT_BYTES))
        output = "\n".join(out.read().decode("utf-8", "replace").splitlines()[-OUTPUT_LINES:])
    if code is None:
        return CheckRun("unknown", None, f"timed out after {timeout} s", output)
    if code in (126, 127):  # the shell could not run it
        return CheckRun("unknown", code, f"command could not run (exit {code})", output)
    return CheckRun("failed", code, None, output)


def _merged(first: CheckRun, again) -> CheckRun:
    """Both sides pass alone; `again` runs the merged tree a second time."""
    if first.status != "failed":
        return first
    second = again()
    if second.status == "failed":
        return dataclasses.replace(second, status="broken", reason="both pass alone; merged tree failed twice")
    then = "passed" if second.status == "passed" else second.reason
    return CheckRun("unknown", first.exit_code, f"merged tree failed once, then {then}", first.output)


def _blame(sides: list[tuple[str, CheckRun]]) -> str | None:
    """Why the merged tree would prove nothing, or None when both sides pass alone."""
    why = [f"{name} fails alone" if r.status == "failed" else f"{name}: {r.reason}" for name, r in sides if r.status != "passed"]
    return "; ".join(why) or None


def _lacks(repo: str, older: WorktreeChanges, newer: WorktreeChanges) -> bool:
    """Does `newer` carry commits of the base that `older` has not seen?"""
    return not git.run(["merge-base", "--is-ancestor", newer.merge_base, older.merge_base], repo).ok


def check(report: Report, command: str, timeout: int) -> CheckResult:
    tmp = os.path.realpath(tempfile.gettempdir())
    for path in [report.repo, *(w.path for w in report.worktrees)]:
        if os.path.commonpath([tmp, path]) == path:
            raise ScanError(f"--check needs a temp folder outside the repo, found {tmp} (set TMPDIR)")
    found = git.run(["rev-parse", "--path-format=absolute", "--git-common-dir"], report.repo)
    if not found.ok:
        raise ScanError(f"cannot find the git folder: {found.err_line}")
    git_dir = found.out.rstrip("\n")

    reported = {(p.a, p.b) for p in report.pairs if p.merge == "conflict"}
    worktrees = [w for w in report.worktrees if w.status == "ok" and w.files and not w.finished]
    name = report.base_ref
    if name in {w.name for w in worktrees}:  # the base branch is checked out and has uncommitted work
        name += " (base)"
    base = WorktreeChanges(name=name, path=report.repo, branch=report.base_ref, head=report.base_commit, rev=report.base_commit)
    couples = [(w, base) for w in worktrees if w.merge_base != report.base_commit] + list(combinations(worktrees, 2))
    merges = {(a.name, b.name): trial_merge(report.repo, a.rev, b.rev) for a, b in couples}
    # `reported` alone is not enough: the base and a worktree on the base branch have the same name there.
    known = [(a, b) for a, b in couples if merges[a.name, b.name].status == "conflict" and (a.name, b.branch if b is base else b.name) in reported]
    couples = [c for c in couples if c not in known]
    needed = {n for pair, m in merges.items() if m.status == "clean" for n in pair}

    trees, plan = {}, {}  # plan: tree id -> what to call its run; the same tree never runs twice, except for the one retry
    for w in [base, *worktrees]:
        if w.name in needed:
            trees[w.name] = git.run(["rev-parse", "--verify", f"{w.rev}^{{tree}}"], report.repo)
            plan.setdefault(trees[w.name].out.strip(), w.name)
    for (a, b), m in merges.items():
        if m.status == "clean":
            plan.setdefault(m.tree, f"{a} <> {b}")
    number = {tree: i for i, tree in enumerate(plan, 1)}

    root = tempfile.mkdtemp(prefix="radar-check-")
    ran, verdicts = {}, {}  # tree id -> CheckRun

    def run(tree: str, note: str = "") -> CheckRun:
        print(f"radar: check {number[tree]}/{len(plan)} {_safe(plan[tree])}{note}", file=sys.stderr, flush=True)
        folder = tempfile.mkdtemp(dir=root)
        try:
            error = _unpack(git_dir, tree, folder)
            return _unknown(error) if error else _execute(command, folder, timeout)
        finally:
            _delete(folder)

    def once(tree: str) -> CheckRun:
        if tree not in ran:
            ran[tree] = run(tree)
        return ran[tree]

    def base_trouble(a: WorktreeChanges, b: WorktreeChanges) -> str | None:
        """Not this pair's fault: one side carries newer base commits that the other does not get along with."""
        for older, newer in ((a, b), (b, a)):
            status = with_base.get(older.name, "passed")
            if newer is not base and status != "passed" and _lacks(report.repo, older, newer):
                what = f"{older.name} breaks with {name}" if status == "broken" else f"{older.name} <> {name} is not proven"
                return f"not run: {what}, and {newer.name} has newer commits of {name}"
        return None

    try:
        sides, checked = {}, []
        for w in [base, *worktrees]:
            if w.name in needed:
                tree = trees[w.name]
                sides[w.name] = once(tree.out.strip()) if tree.ok else _unknown(tree.err_line)
                checked.append(CheckedWorktree(w.name, sides[w.name], sum(f.source == "untracked" for f in w.files.values())))
        pairs, with_base = [], {a.name: "conflict" for a, b in known if b is base}
        for a, b in couples:
            m = merges[a.name, b.name]
            if m.status == "unknown":
                result = _unknown(f"trial merge failed: {m.error}")
            elif m.status == "conflict":  # .radarignore hides it, or it is reported against the base
                result = _unknown("not run: git conflict in an ignored path or with the base")
            elif why := _blame([(a.name, sides[a.name]), (b.name, sides[b.name])]) or base_trouble(a, b):
                result = _unknown(why)
            else:
                if m.tree not in verdicts:
                    verdicts[m.tree] = _merged(once(m.tree), lambda: run(m.tree, " (retry)"))
                result = verdicts[m.tree]
            if b is base:
                with_base[a.name] = result.status
            pairs.append(CheckedPair(a.name, b.name, result))
    finally:
        _delete(root)
    return CheckResult(command, timeout, checked, pairs)
