import json
import os
import tempfile
import unittest

import disk_check


def _write(path, n):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * n)


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)

    def tearDown(self):
        for dirpath, dirnames, _ in os.walk(self.root):
            for d in dirnames:
                try:
                    os.chmod(os.path.join(dirpath, d), 0o755)
                except OSError:
                    pass
        self.tmp.cleanup()

    def test_scan_sizes_nested(self):
        _write(os.path.join(self.root, "a", "b", "f"), 10000)
        _write(os.path.join(self.root, "a", "g"), 5000)
        r = disk_check.scan([self.root], depth=3, big_file_bytes=10**9)
        a, b = os.path.join(self.root, "a"), os.path.join(self.root, "a", "b")
        self.assertGreaterEqual(r["sizes"][a], 15000)
        self.assertGreaterEqual(r["sizes"][b], 10000)
        self.assertGreater(r["sizes"][a], r["sizes"][b])
        self.assertEqual(r["sizes"][self.root], r["sizes"][a])

    def test_scan_depth_limit(self):
        deep = os.path.join(self.root, "l1", "l2", "l3", "l4")
        _write(os.path.join(deep, "f"), 8000)
        r = disk_check.scan([self.root], depth=3, big_file_bytes=10**9)
        self.assertNotIn(deep, r["sizes"])
        self.assertGreaterEqual(r["sizes"][os.path.join(self.root, "l1", "l2", "l3")], 8000)

    def test_scan_big_file(self):
        f = os.path.join(self.root, "big.bin")
        _write(f, 20000)
        r = disk_check.scan([self.root], depth=3, big_file_bytes=10000)
        self.assertIn(f, r["big_files"])

    def test_scan_skips_symlink(self):
        with tempfile.TemporaryDirectory() as other:
            target = os.path.join(other, "t")
            _write(target, 50000)
            os.symlink(target, os.path.join(self.root, "link"))
            r = disk_check.scan([self.root], depth=3, big_file_bytes=10000)
        self.assertLess(r["sizes"][self.root], 50000)
        self.assertEqual(r["big_files"], {})

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read anything")
    def test_scan_unreadable_dir(self):
        locked = os.path.join(self.root, "locked")
        _write(os.path.join(locked, "f"), 100)
        os.chmod(locked, 0)
        r = disk_check.scan([self.root], depth=3, big_file_bytes=10**9)
        self.assertIn(locked, r["skipped"])

    def test_scan_symlink_root_trailing_slash(self):
        with tempfile.TemporaryDirectory() as other:
            _write(os.path.join(other, "f"), 100)
            link = os.path.join(self.root, "lnk")
            os.symlink(other, link)
            r = disk_check.scan([link + "/"], depth=3, big_file_bytes=10**9)
        self.assertEqual(r["sizes"], {})
        self.assertEqual(r["skipped"], [link])

    def test_scan_missing_root(self):
        missing = os.path.join(self.root, "nope")
        r = disk_check.scan([missing], depth=3, big_file_bytes=10**9)
        self.assertIn(missing, r["skipped"])


class CompareTests(unittest.TestCase):
    def test_compare_baseline(self):
        new = {"sizes": {"/a": 10}, "big_files": {}, "skipped": []}
        c = disk_check.compare(None, new, 20)
        self.assertTrue(c["baseline"])
        self.assertEqual(c["growers"], [])
        self.assertEqual(c["largest"], [{"path": "/a", "bytes": 10}])

    def test_compare_growth_order(self):
        old = {"sizes": {"/a": 100, "/b": 100, "/c": 500}, "big_files": {}, "skipped": []}
        new = {"sizes": {"/a": 110, "/b": 400, "/c": 100}, "big_files": {}, "skipped": []}
        c = disk_check.compare(old, new, 20)
        self.assertFalse(c["baseline"])
        self.assertEqual([g["path"] for g in c["growers"]], ["/b", "/a"])
        self.assertEqual(c["growers"][0], {"path": "/b", "before": 100, "after": 400, "change": 300})

    def test_compare_new_path_counts_as_growth(self):
        old = {"sizes": {}, "big_files": {}, "skipped": []}
        new = {"sizes": {"/n": 70}, "big_files": {}, "skipped": []}
        c = disk_check.compare(old, new, 20)
        self.assertEqual(c["growers"], [{"path": "/n", "before": 0, "after": 70, "change": 70}])

    def test_compare_new_big_file(self):
        old = {"sizes": {}, "big_files": {"/old": 5}, "skipped": []}
        new = {"sizes": {}, "big_files": {"/old": 5, "/new": 9}, "skipped": []}
        c = disk_check.compare(old, new, 20)
        self.assertEqual(c["new_big_files"], [{"path": "/new", "bytes": 9}])

    def test_compare_collapses_ancestor_chain(self):
        old = {"sizes": {"/r": 0, "/r/a": 0, "/r/a/b": 0, "/r/c": 10}, "big_files": {}, "skipped": []}
        new = {"sizes": {"/r": 1000, "/r/a": 1000, "/r/a/b": 990, "/r/c": 10}, "big_files": {}, "skipped": []}
        c = disk_check.compare(old, new, 20)
        self.assertEqual([g["path"] for g in c["growers"]], ["/r/a/b"])

    def test_compare_keeps_parent_when_growth_is_spread(self):
        old = {"sizes": {"/r": 0, "/r/x": 0, "/r/y": 0}, "big_files": {}, "skipped": []}
        new = {"sizes": {"/r": 1000, "/r/x": 500, "/r/y": 500}, "big_files": {}, "skipped": []}
        c = disk_check.compare(old, new, 20)
        self.assertEqual([g["path"] for g in c["growers"]], ["/r", "/r/x", "/r/y"])

    def test_compare_top_limit(self):
        new = {"sizes": {f"/p{i}": i for i in range(30)}, "big_files": {}, "skipped": []}
        c = disk_check.compare({"sizes": {}, "big_files": {}, "skipped": []}, new, 20)
        self.assertEqual(len(c["growers"]), 20)
        self.assertEqual(len(c["largest"]), 20)

class SnapshotTests(unittest.TestCase):
    def test_corrupt_snapshot_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "2026-12-01.json"), "w") as f:
                json.dump({"sizes": {"/a": 1}, "big_files": {}, "skipped": []}, f)
            with open(os.path.join(d, "2026-12-15.json"), "w") as f:
                f.write("{trunc")
            name, data = disk_check._latest_before(d, "2026-12-22")
        self.assertEqual(name, "2026-12-01")
        self.assertEqual(data["sizes"], {"/a": 1})

    def test_write_snapshot_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            disk_check._write_snapshot(d, "2026-12-22", {"sizes": {}, "big_files": {}, "skipped": []})
            self.assertEqual(os.listdir(d), ["2026-12-22.json"])


if __name__ == "__main__":
    unittest.main()
