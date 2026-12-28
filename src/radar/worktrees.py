"""Parse `git worktree list --porcelain -z`."""
import os
from collections import Counter
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Worktree:
    path: str                   # realpath-normalised (macOS: /tmp -> /private/tmp)
    head: str | None = None
    branch: str | None = None   # short name, None when detached or bare
    bare: bool = False
    detached: bool = False
    locked: bool = False
    prunable: str | None = None  # git's reason when the worktree dir is gone
    suffix: str = ""            # set when another worktree would have the same name

    @property
    def name(self) -> str:
        if self.branch:
            return self.branch + self.suffix
        return (f"detached@{self.head[:7]}" if self.head else os.path.basename(self.path)) + self.suffix


def _unique_names(wts: list[Worktree]) -> list[Worktree]:
    """Names are keys everywhere else. Detached worktrees at one commit share theirs, so the folder tells them apart."""
    for label in (os.path.basename, str):  # the whole path when the folder names are the same too
        count = Counter(w.name for w in wts)
        wts = [replace(w, suffix=f" ({label(w.path)})") if count[w.name] > 1 else w for w in wts]
    return wts


def parse_porcelain_z(text: str) -> list[Worktree]:
    records, fields = [], {}
    for item in text.split("\0") + [""]:
        if not item:  # empty field ends a record
            if fields:
                records.append(fields)
            fields = {}
            continue
        key, _, value = item.partition(" ")
        fields[key] = value

    out = []
    for f in records:
        branch = f.get("branch")
        out.append(Worktree(
            path=os.path.realpath(f["worktree"]),
            head=f.get("HEAD"),
            branch=branch.removeprefix("refs/heads/") if branch else None,
            bare="bare" in f,
            detached="detached" in f,
            locked="locked" in f,
            prunable=(f["prunable"] or "prunable") if "prunable" in f else None,
        ))
    return _unique_names(out)
