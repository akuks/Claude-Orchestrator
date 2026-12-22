import os
import tempfile
import unittest

import trash_items


def _write(path, n=4096):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * n)


class TrashTests(unittest.TestCase):
    def setUp(self):
        self._tmps = [tempfile.TemporaryDirectory() for _ in range(3)]
        self.root, self.trash, self.other = (os.path.realpath(t.name) for t in self._tmps)

    def tearDown(self):
        for t in self._tmps:
            t.cleanup()

    def run_trash(self, *paths):
        return trash_items.trash(list(paths), [self.root], self.trash)

    def test_moves_approved_file(self):
        f = os.path.join(self.root, "old.sql")
        _write(f)
        r = self.run_trash(f)
        self.assertEqual([m["path"] for m in r["moved"]], [f])
        self.assertFalse(os.path.exists(f))
        self.assertTrue(os.path.exists(os.path.join(self.trash, "old.sql")))
        self.assertGreater(r["freed_bytes"], 0)

    def test_moves_approved_folder(self):
        d = os.path.join(self.root, "cache")
        _write(os.path.join(d, "a"))
        r = self.run_trash(d)
        self.assertEqual(len(r["moved"]), 1)
        self.assertTrue(os.path.isdir(os.path.join(self.trash, "cache")))

    def test_missing_path(self):
        p = os.path.join(self.root, "gone")
        r = self.run_trash(p)
        self.assertEqual(r["missing"], [p])
        self.assertEqual(r["moved"], [])

    def test_refuses_outside_root(self):
        f = os.path.join(self.other, "keep")
        _write(f)
        r = self.run_trash(f)
        self.assertEqual(r["refused"], [{"path": f, "reason": "outside roots"}])
        self.assertTrue(os.path.exists(f))

    def test_refuses_root_itself(self):
        r = self.run_trash(self.root)
        self.assertEqual(r["refused"], [{"path": self.root, "reason": "is a root"}])
        self.assertTrue(os.path.isdir(self.root))

    def test_refuses_dotdot_and_symlink(self):
        f = os.path.join(self.other, "keep")
        _write(f)
        os.makedirs(os.path.join(self.root, "x"))
        sneaky = os.path.join(self.root, "x", "..", "..", os.path.basename(self.other), "keep")
        link = os.path.join(self.root, "link")
        os.symlink(f, link)
        r = self.run_trash(sneaky, link)
        self.assertEqual(sorted(x["path"] for x in r["refused"]), sorted([sneaky, link]))
        self.assertTrue(os.path.exists(f))
        self.assertTrue(os.path.islink(link))

    def test_refuses_protected(self):
        names = [os.path.join(self.root, "backend", ".env"), os.path.join(self.root, ".secret.key"),
                 os.path.join(self.root, "backend", "claude_orchestrator.db"),
                 os.path.join(self.root, "settings.local.json")]
        for n in names:
            _write(n)
        r = self.run_trash(*names)
        self.assertEqual(sorted(x["path"] for x in r["refused"]), sorted(names))
        self.assertTrue(all(x["reason"] == "protected" for x in r["refused"]))
        self.assertTrue(all(os.path.exists(n) for n in names))

    def test_refuses_folder_holding_protected_file(self):
        d = os.path.join(self.root, "backend")
        _write(os.path.join(d, ".env"))
        r = self.run_trash(d)
        self.assertEqual(r["refused"], [{"path": d, "reason": "protected"}])

    def test_name_clash_in_trash(self):
        _write(os.path.join(self.trash, "dup.log"), 10)
        f = os.path.join(self.root, "dup.log")
        _write(f, 20)
        r = self.run_trash(f)
        self.assertEqual(os.path.basename(r["moved"][0]["to"]), "dup (1).log")
        self.assertEqual(os.path.getsize(os.path.join(self.trash, "dup.log")), 10)

    def test_symlink_with_trailing_slash_refused(self):
        target = os.path.join(self.root, "B")
        _write(os.path.join(target, "f"))
        os.makedirs(os.path.join(self.root, "A"))
        link = os.path.join(self.root, "A", "link")
        os.symlink(target, link)
        r = self.run_trash(link + "/")
        self.assertEqual(r["moved"], [])
        self.assertEqual(len(r["refused"]), 1)
        self.assertTrue(os.path.isdir(target))

    def test_path_through_symlinked_folder_refused(self):
        target = os.path.join(self.root, "B")
        _write(os.path.join(target, "f"))
        os.symlink(target, os.path.join(self.root, "L"))
        r = self.run_trash(os.path.join(self.root, "L", "f"))
        self.assertEqual(r["moved"], [])
        self.assertTrue(os.path.exists(os.path.join(target, "f")))

    def test_protected_names_any_case_and_variants(self):
        names = [".ENV", ".env.local", "App.DB", "x.db-wal", "data.sqlite", "Settings.JSON",
                 ".credentials.json", "server.pem", "id_rsa", "id_ed25519.pub"]
        paths = [os.path.join(self.root, "p", n) for n in names]
        for n in paths:
            _write(n)
        r = self.run_trash(*paths)
        self.assertEqual(r["moved"], [])
        self.assertEqual(len(r["refused"]), len(paths))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read anything")
    def test_unreadable_subfolder_refused(self):
        hidden = os.path.join(self.root, "e", "hidden")
        _write(os.path.join(hidden, ".env"))
        os.chmod(hidden, 0)
        try:
            r = self.run_trash(os.path.join(self.root, "e"))
        finally:
            os.chmod(hidden, 0o755)
        self.assertEqual(r["moved"], [])
        self.assertEqual(r["refused"][0]["reason"], "cannot read all of it")

    def test_git_repository_refused(self):
        repo = os.path.join(self.root, "repo")
        _write(os.path.join(repo, ".git", "HEAD"))
        _write(os.path.join(repo, "a.py"))
        r = self.run_trash(repo)
        self.assertEqual(r["refused"], [{"path": repo, "reason": "git repository"}])

    def test_move_failure_reported_not_raised(self):
        f1, f2 = os.path.join(self.root, "a.log"), os.path.join(self.root, "b.log")
        _write(f1)
        _write(f2)
        os.chmod(self.trash, 0o500)
        try:
            r = self.run_trash(f1, f2)
        finally:
            os.chmod(self.trash, 0o755)
        self.assertEqual(r["moved"], [])
        self.assertTrue(all(x["reason"].startswith("move failed") for x in r["refused"]))
        self.assertTrue(os.path.exists(f1) and os.path.exists(f2))

    def test_trash_cannot_be_created_reported(self):
        f = os.path.join(self.root, "a.log")
        _write(f)
        blocker = os.path.join(self.other, "notadir")
        _write(blocker)
        r = trash_items.trash([f], [self.root], os.path.join(blocker, "Trash"))
        self.assertTrue(r["refused"][0]["reason"].startswith("move failed"))
        self.assertTrue(os.path.exists(f))


if __name__ == "__main__":
    unittest.main()
