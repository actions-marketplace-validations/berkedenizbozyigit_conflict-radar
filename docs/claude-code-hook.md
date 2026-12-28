# Claude Code hook

`radar hook` tells an agent about an overlap *before* it writes, so it can pick other lines or go
ahead knowingly, without a person or a Notify in between.

```sh
radar hook install      # shows what it adds to ~/.claude/settings.json, asks, keeps a backup
radar hook uninstall
scripts/try-hook.sh     # or try it first in a throwaway repo, your settings untouched
```

- **Session start**: the agent gets a short list of the other worktrees with open work, the files they
  changed and how long ago, plus conflicts its own worktree already has. Nothing is added when no one
  else has open work.
- **Edit, Write, NotebookEdit**: when the lines it is about to change were also changed in another
  worktree (committed or not), the call is held once with the facts. The same edit sent again goes
  through. An edit to other lines of such a file is not held; the agent gets one short note.
- **Bash**: a command that seems to write such a file (`sed -i`, `>`, `tee`, a Python or Node one-liner)
  is held once. After every command that is not read-only, radar compares the files and reports
  changes that really landed on the other worktree's lines, also when the command failed. The same lines are
  reported once per session.
- **The other agent came second**: before a Bash command that is not read-only, radar also checks whether another
  worktree's later change now conflicts with work this worktree already has. The agent gets one note, never a hold.
- Overlapping lines are not enough: radar merges that one file on trial (`git merge-file`, in a temp folder) and
  stays silent when git can merge it, for example when the same change was copied to both sides. A file that
  cannot be merged on trial is still reported. A hold before a Bash command is a guess, made without this check.
- radar never approves a call, so your permission rules stay in force, and it never blocks twice for
  the same lines in one session.
- If radar itself fails, the edit goes ahead; the error is logged and shown to you once per session.
- Decisions are logged to `~/.local/state/radar/hook.jsonl` (paths and timings, never command text).

Limits: Claude Code only. Merge rules in `.gitattributes` are not applied, as on GitHub. Files written by a background command, or in a worktree other than the
command's own, are not reported. It compares lines, so it does not see two changes that merge
cleanly but break each other.
