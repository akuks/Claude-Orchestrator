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


if __name__ == "__main__":
    unittest.main()
