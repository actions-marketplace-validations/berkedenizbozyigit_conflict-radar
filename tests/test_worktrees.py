import os
import sys
import tempfile
import unittest

from radar.worktrees import parse_porcelain_z

PORCELAIN = "\0".join([
    "worktree /repo", "HEAD aaaaaaaaaa", "branch refs/heads/main", "",
    "worktree /repo/.worktrees/a", "HEAD bbbbbbbbbb", "branch refs/heads/agent/a", "locked", "",
    "worktree /repo/.worktrees/d", "HEAD cccccccccc", "detached", "",
    "worktree /repo/.worktrees/gone", "HEAD dddddddddd", "branch refs/heads/agent/gone",
    "prunable gitdir file points to non-existent location", "",
    "worktree /bare.git", "bare", "",
]) + "\0"


class Porcelain(unittest.TestCase):
    def test_records(self):
        wts = parse_porcelain_z(PORCELAIN)
        self.assertEqual(len(wts), 5)
        main, a, d, gone, bare = wts
        self.assertEqual((main.branch, main.name, main.head), ("main", "main", "aaaaaaaaaa"))
        self.assertEqual((a.branch, a.locked), ("agent/a", True))
        self.assertTrue(d.detached)
        self.assertIsNone(d.branch)
        self.assertEqual(d.name, "detached@ccccccc")
        self.assertIn("non-existent", gone.prunable)
        self.assertTrue(bare.bare)
        self.assertIsNone(main.prunable)

    def test_only_colliding_names_change(self):
        def names(*wts):
            text = "".join(f"worktree {path}\0HEAD {head}\0{kind}\0\0" for path, head, kind in wts)
            return [w.name for w in parse_porcelain_z(text)]

        self.assertEqual(names(("/r", "a" * 9, "branch refs/heads/main"), ("/w/1", "b" * 9, "detached"), ("/w/2", "b" * 9, "detached"),
                               ("/w/3", "c" * 9, "detached")),
                         ["main", "detached@bbbbbbb (1)", "detached@bbbbbbb (2)", "detached@ccccccc"])
        self.assertEqual(names(("/v/1", "b" * 9, "detached"), ("/w/1", "b" * 9, "detached")),  # same folder name too
                         ["detached@bbbbbbb (/v/1)", "detached@bbbbbbb (/w/1)"])
        self.assertEqual(names(("/w/1", "a" * 9, "branch refs/heads/x"), ("/w/2", "a" * 9, "branch refs/heads/x")),  # worktree add --force
                         ["x (1)", "x (2)"])

    def test_realpath(self):
        with tempfile.TemporaryDirectory() as td:
            real = os.path.join(td, "real")
            link = os.path.join(td, "link")
            os.mkdir(real)
            os.symlink(real, link)
            [w] = parse_porcelain_z(f"worktree {link}\0HEAD a\0detached\0\0")
            self.assertEqual(w.path, os.path.realpath(real))

    @unittest.skipUnless(sys.platform == "darwin", "macOS /tmp symlink")
    def test_macos_tmp(self):
        [w] = parse_porcelain_z("worktree /tmp\0HEAD a\0detached\0\0")
        self.assertEqual(w.path, "/private/tmp")


if __name__ == "__main__":
    unittest.main()
