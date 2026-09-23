"""Test suite for rewind. Run with `python -m pytest` or `python tests/test_rewind.py`."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rewind import Vault, __version__  # noqa: E402
from rewind.diff import diff_snapshots, unified_text_diff  # noqa: E402
from rewind.errors import AlreadyAVault, BlobMissing, NotAVault, SnapshotNotFound  # noqa: E402
from rewind.snapshot import is_excluded, scan_tree  # noqa: E402
from rewind.store import BlobStore, hash_bytes  # noqa: E402
from rewind.util import human_duration, human_size, parse_when  # noqa: E402


class TempVault(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="rewind-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, rel, text):
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def read(self, rel):
        return (self.dir / rel).read_text(encoding="utf-8")


class TestStore(unittest.TestCase):
    def test_put_is_content_addressed_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as d:
            store = BlobStore(d)
            a = store.put_bytes(b"hello")
            b = store.put_bytes(b"hello")
            c = store.put_bytes(b"world")
            self.assertEqual(a, b)
            self.assertNotEqual(a, c)
            self.assertEqual(a, hash_bytes(b"hello"))
            self.assertEqual(len(list(store.digests())), 2)
            self.assertEqual(store.get_bytes(a), b"hello")

    def test_missing_blob_raises(self):
        with tempfile.TemporaryDirectory() as d:
            store = BlobStore(d)
            with self.assertRaises(BlobMissing):
                store.get_bytes("0" * 64)


class TestSnapshot(unittest.TestCase):
    def test_excludes(self):
        self.assertTrue(is_excluded(".git/config", [".git"]))
        self.assertTrue(is_excluded("a/node_modules/x.js", ["node_modules"]))
        self.assertTrue(is_excluded("deep/a/b.sketch", ["*.sketch"]))
        self.assertFalse(is_excluded("src/main.py", ["node_modules", "*.log"]))

    def test_scan_tree_ignores_vault_and_excluded(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "keep.txt").write_text("x")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "junk.js").write_text("x")
            meta, dirs = scan_tree(root, [".rewind", "node_modules"])
            self.assertIn("keep.txt", meta)
            self.assertNotIn("node_modules/junk.js", meta)


class TestVault(TempVault):
    def test_init_and_reopen(self):
        v = Vault.init(self.dir)
        self.assertTrue(v.exists)
        again = Vault.open(self.dir)
        self.assertEqual(again.root, v.root)
        with self.assertRaises(AlreadyAVault):
            Vault.init(self.dir)

    def test_open_without_vault_raises(self):
        with self.assertRaises(NotAVault):
            Vault.open(self.dir)

    def test_snapshot_captures_files(self):
        self.write("a.txt", "one")
        self.write("sub/b.txt", "two")
        v = Vault.init(self.dir)
        snap = v.snapshot("first")
        self.assertEqual(set(snap.files), {"a.txt", "sub/b.txt"})
        self.assertEqual(snap.stats["stored"], 2)

    def test_unchanged_files_are_reused(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        v.snapshot("first")
        second = v.snapshot("second")
        self.assertEqual(second.stats["stored"], 0)
        self.assertEqual(second.stats["reused"], 1)

    def test_dedup_across_identical_files(self):
        self.write("a.txt", "same")
        self.write("b.txt", "same")
        v = Vault.init(self.dir)
        snap = v.snapshot()
        self.assertEqual(snap.files["a.txt"].h, snap.files["b.txt"].h)
        blobs = list(v.store.digests())
        self.assertEqual(len(blobs), 1)

    def test_status_detects_changes(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        v.snapshot()
        self.assertTrue(v.status().is_empty())
        self.write("a.txt", "changed and longer")
        self.write("new.txt", "hi")
        ch = v.status()
        self.assertIn("a.txt", ch.modified)
        self.assertIn("new.txt", ch.added)

    def test_restore_by_id(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot("first")
        self.write("a.txt", "two")
        v.snapshot("second")
        v.restore(first.id, force=True)
        self.assertEqual(self.read("a.txt"), "one")

    def test_restore_brings_back_deleted_file(self):
        self.write("gone.txt", "treasure")
        v = Vault.init(self.dir)
        first = v.snapshot()
        (self.dir / "gone.txt").unlink()
        self.assertFalse((self.dir / "gone.txt").exists())
        v.restore(first.id, force=True)
        self.assertEqual(self.read("gone.txt"), "treasure")

    def test_restore_full_tree_prunes_extras(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("later.txt", "new")
        v.snapshot()
        v.restore(first.id, force=True)
        self.assertFalse((self.dir / "later.txt").exists())
        self.assertTrue((self.dir / "a.txt").exists())

    def test_restore_single_file_only(self):
        self.write("a.txt", "one")
        self.write("b.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        self.write("b.txt", "two")
        v.restore(first.id, path="a.txt", force=True)
        self.assertEqual(self.read("a.txt"), "one")
        self.assertEqual(self.read("b.txt"), "two")

    def test_restore_into_other_directory(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        out = self.dir.parent / (self.dir.name + "-out")
        self.addCleanup(shutil.rmtree, out, True)
        v.restore(first.id, into=out)
        self.assertEqual((out / "a.txt").read_text(), "one")

    def test_overwrite_keeps_backup(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        v.restore(first.id)
        self.assertEqual(self.read("a.txt"), "one")
        self.assertTrue((self.dir / "a.txt.rewind-bak").exists())

    def test_content_at(self):
        self.write("a.txt", "hello")
        v = Vault.init(self.dir)
        snap = v.snapshot()
        self.assertEqual(v.content_at(snap.id, "a.txt"), b"hello")

    def test_content_at_missing(self):
        v = Vault.init(self.dir)
        snap = v.snapshot()
        with self.assertRaises(SnapshotNotFound):
            v.content_at(snap.id, "nope.txt")

    def test_resolve_by_prefix(self):
        self.write("a.txt", "x")
        v = Vault.init(self.dir)
        snap = v.snapshot()
        got = v.resolve(snap.id[:10])
        self.assertEqual(got.id, snap.id)

    def test_gc_removes_unreferenced(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        v.snapshot()
        orphan = v.store.put_bytes(b"never referenced")
        res = v.gc()
        self.assertGreaterEqual(res["removed"], 1)
        self.assertFalse(v.store.has(orphan))

    def test_gc_keeps_referenced(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        snap = v.snapshot()
        v.gc()
        self.assertTrue(v.store.has(snap.files["a.txt"].h))

    def test_timeline_at_time(self):
        import time as _t
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        v.snapshot("first")
        _t.sleep(0.01)
        self.write("a.txt", "two")
        v.snapshot("second")
        from rewind.util import now_utc
        snap = v.timeline.at(now_utc())
        self.assertEqual(snap.label, "second")

    def test_stats(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        v.snapshot()
        s = v.stats()
        self.assertEqual(s["snapshots"], 1)
        self.assertGreater(s["store_bytes"], 0)


class TestDiff(unittest.TestCase):
    def test_diff_snapshots(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            v = Vault.init(root)
            (root / "a.txt").write_text("one")
            (root / "b.txt").write_text("x")
            s1 = v.snapshot()
            (root / "a.txt").write_text("changed")
            (root / "b.txt").unlink()
            (root / "c.txt").write_text("new")
            s2 = v.snapshot()
            ch = diff_snapshots(s1, s2)
            self.assertEqual(ch.added, ["c.txt"])
            self.assertEqual(ch.removed, ["b.txt"])
            self.assertEqual(ch.modified, ["a.txt"])

    def test_unified_text_diff(self):
        lines = unified_text_diff("a\nb\n", "a\nc\n")
        text = "".join(lines)
        self.assertIn("-b", text)
        self.assertIn("+c", text)


class TestUtil(unittest.TestCase):
    def test_parse_when_relative(self):
        from datetime import timedelta
        from rewind.util import now_utc
        base = now_utc()
        got = parse_when("2h", base=base)
        self.assertAlmostEqual((base - got).total_seconds(), 7200, delta=2)

    def test_parse_when_now(self):
        from rewind.util import now_utc
        base = now_utc()
        self.assertEqual(parse_when("now", base=base), base)

    def test_parse_when_absolute(self):
        got = parse_when("2026-01-02")
        # The instant is converted to UTC, so compare in local time.
        local = got.astimezone()
        self.assertEqual((local.year, local.month, local.day), (2026, 1, 2))

    def test_parse_when_bad(self):
        with self.assertRaises(ValueError):
            parse_when("not-a-time")

    def test_human_size(self):
        self.assertEqual(human_size(512), "512 B")
        self.assertEqual(human_size(2048), "2.0 KB")

    def test_human_duration(self):
        self.assertEqual(human_duration(5), "5 seconds")
        self.assertEqual(human_duration(90), "1 minute")

    def test_version_present(self):
        self.assertTrue(__version__)


class TestCLI(TempVault):
    def run_cli(self, *argv):
        from rewind.cli import main
        return main(list(argv))

    def test_init_save_log_restore(self):
        self.write("a.txt", "one")
        self.assertEqual(self.run_cli("init", str(self.dir)), 0)
        self.assertEqual(self.run_cli("-C", str(self.dir), "save", "first"), 0)
        self.assertEqual(self.run_cli("-C", str(self.dir), "log"), 0)
        self.write("a.txt", "two")
        self.assertEqual(self.run_cli("-C", str(self.dir), "status"), 0)
        self.assertEqual(
            self.run_cli("-C", str(self.dir), "restore", "--force", self._first_id()),
            0,
        )
        self.assertEqual(self.read("a.txt"), "one")

    def _first_id(self):
        v = Vault.open(self.dir)
        return v.list()[0]["id"]

    def test_show(self):
        self.write("a.txt", "hello")
        self.run_cli("init", str(self.dir))
        self.run_cli("-C", str(self.dir), "save")
        sid = self._first_id()
        self.assertEqual(self.run_cli("-C", str(self.dir), "show", sid, "a.txt"), 0)

    def test_status_without_snapshot(self):
        self.run_cli("init", str(self.dir))
        self.assertEqual(self.run_cli("-C", str(self.dir), "status"), 0)

    def test_restore_without_ref_errors(self):
        self.run_cli("init", str(self.dir))
        self.assertEqual(self.run_cli("-C", str(self.dir), "restore"), 1)

    def test_stats(self):
        self.write("a.txt", "x")
        self.run_cli("init", str(self.dir))
        self.run_cli("-C", str(self.dir), "save")
        self.assertEqual(self.run_cli("-C", str(self.dir), "stats"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
