#!/usr/bin/env python3
"""Would radar have helped? Replays the merge commits of real repos. Read-only.

For every two-parent merge: did the two sides conflict, and how long before the merge had both
sides already committed a change to a conflicting file (the first moment radar could have warned)?
Squash and rebase merges leave no merge commit, so they are not counted.

usage: backtest.py <repo> [<repo> ...]     needs git >= 2.38, Python >= 3.9

--check "<command>" also asks: which merges that git accepted broke the code? It runs the command on both sides
and on the merged tree of the newest clean merges (--last N, default 20), like `radar --check`. This executes
old code of that repo, without a sandbox. Only merges in the history of the checked-out branch are run, not those
of other branches you fetched. It needs a clone of conflict-radar, not only this file, and Python >= 3.11.
"""
import argparse
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median

LIMIT = 1000  # newest merges per repo


def git(repo, *args):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, encoding="utf-8", errors="replace")
    return p.returncode, p.stdout, p.stderr


def replay(repo, sha, a, b, when):
    code, mb, _ = git(repo, "merge-base", a, b)
    mb = mb.strip()
    if code or mb in (a, b):
        return None  # unrelated histories, or nothing parallel (--no-ff of a branch that was simply ahead)
    code, out, _ = git(repo, "merge-tree", "--write-tree", "--name-only", "-z", "--no-messages", a, b)
    if code not in (0, 1):
        return "error", [], None
    if code == 0:
        sides = [set(git(repo, "diff", "--name-only", "-z", "--no-renames", mb, s)[1].split("\0")) - {""} for s in (a, b)]
        return ("shared" if sides[0] & sides[1] else "apart"), [], None
    files, starts = [f for f in out.split("\0")[1:] if f], []
    for f in files:
        firsts = []
        for side in (a, b):
            t = git(repo, "log", "--format=%ct", f"{mb}..{side}", "--", f":(top,literal){f}")[1].split()
            if t:
                firsts.append(min(map(int, t)))
        if len(firsts) == 2:
            starts.append(max(firsts))
    return "conflict", files, (max(0, when - min(starts)) / 3600 if starts else None)


def check(repo, merges, command):
    """merges: (sha, a, b, when), all clean, newest first."""
    import tempfile
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    try:
        from radar.check import _blame, _delete, _execute, _merged, _unknown, _unpack
        from radar.report import _safe
    except ImportError:
        sys.exit("--check needs a clone of conflict-radar, not only backtest.py")

    git_dir = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")[1].rstrip("\n")
    root, ran, results = tempfile.mkdtemp(prefix="radar-backtest-"), {}, []

    def run(tree):
        folder = tempfile.mkdtemp(dir=root)
        try:
            error = _unpack(git_dir, tree, folder)
            return _unknown(error) if error else _execute(command, folder, 300)
        finally:
            _delete(folder)

    def once(tree):
        if tree not in ran:  # the merged tree is often a side of the next merge
            ran[tree] = run(tree)
        return ran[tree]

    try:
        for i, (sha, a, b, when) in enumerate(merges, 1):
            print(f"  check {i}/{len(merges)} {sha[:9]}", file=sys.stderr, flush=True)
            sides = [(name, once(git(repo, "rev-parse", f"{rev}^{{tree}}")[1].strip())) for name, rev in (("first side", a), ("second side", b))]
            why = _blame(sides)
            if why:
                r = _unknown(why)
            else:
                # Not the merge commit's own tree: whoever merged may have repaired it there.
                tree = git(repo, "merge-tree", "--write-tree", "--no-messages", a, b)[1].strip()
                r = _merged(once(tree), lambda: run(tree))
            results.append(r)
            title = _safe(git(repo, "log", "-1", "--format=%s", sha)[1].strip())
            print(f"    {r.status:8}{sha[:9]}  {time.strftime('%Y-%m-%d', time.gmtime(when))}  {title}", flush=True)
            if r.status == "unknown":
                print(f"              {_safe(r.reason)}")
            output = next((s.output for _, s in sides if s.output), None) or r.output or ""
            for line in [l for l in output.splitlines() if any(c.isalnum() for c in l)][-4:]:
                print(f"              {_safe(line.strip())}")
    finally:
        _delete(root)
    return Counter(r.status for r in results)


def main(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("repos", nargs="*", metavar="repo")
    p.add_argument("--check", metavar="COMMAND")
    p.add_argument("--last", type=int, default=20, metavar="N")
    args = p.parse_args(argv)
    if not args.repos:
        print(__doc__)
        return 64
    for repo in args.repos:
        code, out, err = git(repo, "log", "--all", "--merges", f"-{LIMIT}", "--format=%H %ct %P")
        print(f"\n== {repo}")
        if code:
            print("  cannot read:", err.strip().splitlines()[0] if err.strip() else code)
            continue
        merges = [l.split() for l in out.splitlines()]
        merges = [(m[0], m[2], m[3], int(m[1])) for m in merges if len(m) == 4]
        with ThreadPoolExecutor(8) as pool:
            replayed = [(m, r) for m, r in zip(merges, pool.map(lambda m: replay(repo, *m), merges)) if r]
        res = [r for _, r in replayed]
        kinds = Counter(r[0] for r in res)
        n = len(res)
        wt = git(repo, "worktree", "list")[1].count("\n")
        print(f"  worktrees now: {wt}   commits: {git(repo, 'rev-list', '--all', '--count')[1].strip()}   merge commits: {len(merges)}")
        print(f"  parallel merges: {n}")
        if not n:
            continue
        for key, text in (("conflict", "real conflict"), ("shared", "same file, merged cleanly"), ("apart", "no shared file"), ("error", "could not replay")):
            print(f"    {kinds[key]:4}  {100 * kinds[key] / n:3.0f}%  {text}")
        lead = sorted(r[2] for r in res if r[2] is not None)
        if lead:
            print(f"  radar could have warned earlier by: median {median(lead):.1f} h, max {lead[-1]:.1f} h; "
                  f"at least 10 min in {sum(l >= 1 / 6 for l in lead)} of {len(lead)}")
        top = Counter(f for r in res for f in r[1]).most_common(8)
        if top:
            print("  files that conflicted most:")
            for f, c in top:
                print(f"    {c:4}  {f}")
        if args.check:
            # The replay above only reads, so it covers every ref. Running code is limited to what this branch already has.
            mine = set(git(repo, "rev-list", "--merges", "HEAD")[1].split())
            clean = [m for m, r in replayed if r[0] in ("shared", "apart") and m[0] in mine]
            todo = clean[:max(0, args.last)]
            print("  clean merges of the checked-out branch, newest first:")
            found = check(repo, todo, args.check)
            print(f"  clean merges checked: {len(todo)} of {len(clean)}")
            for key, text in (("broken", "broken: both sides pass, the merge fails twice"), ("passed", "passed"),
                              ("unknown", "unknown: a side fails alone, or no clear answer")):
                print(f"    {found[key]:4}  {100 * found[key] / max(1, len(todo)):3.0f}%  {text}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
