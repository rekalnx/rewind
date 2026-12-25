"""Test suite for rewind. Run with `python -m pytest` or `python tests/test_rewind.py`."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rewind import Vault, __version__  # noqa: E402
from rewind.diff import diff_snapshots, unified_text_diff  # noqa: E402
from rewind.errors import (  # noqa: E402
    AlreadyAVault, BlobMissing, NotAVault, RestoreIncomplete, RewindError,
    SnapshotNotFound)
from rewind.snapshot import is_excluded, scan_tree  # noqa: E402
from rewind.store import BlobStore, hash_bytes  # noqa: E402
from rewind.util import human_duration, human_size, parse_when  # noqa: E402


# Tests about folder permissions need a user that these apply to.
needs_permissions = unittest.skipIf(
    os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0,
    "folder permissions do not apply to this user")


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

    def test_restore_full_tree_saves_unsaved_work_first(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two, never saved")
        self.write("sub/later.txt", "never saved")
        done = v.restore(first.id, force=True)
        self.assertEqual(done, ["a.txt"])
        self.assertEqual(done.removed, ["sub/later.txt"])
        self.assertFalse((self.dir / "sub/later.txt").exists())
        self.assertEqual(v.resolve(done.saved_as).label, "before restore")

        v.restore(done.saved_as, force=True)
        self.assertEqual(self.read("a.txt"), "two, never saved")
        self.assertEqual(self.read("sub/later.txt"), "never saved")

    def test_restoring_the_latest_twice_gives_the_same_folder(self):
        from rewind.util import now_utc
        self.write("a.txt", "good")
        v = Vault.init(self.dir)
        v.snapshot()
        for mistake in ("bad", "bad again"):
            self.write("a.txt", mistake)
            v.restore(v.timeline.at(now_utc()).id, force=True)
            self.assertEqual(self.read("a.txt"), "good")
            self.assertTrue(v.status().is_empty())

    def test_restore_adds_no_snapshot_when_nothing_changed(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        v.snapshot()
        self.write("later.txt", "saved")
        second = v.snapshot()
        done = v.restore(second.id, force=True)
        self.assertEqual(done.saved_as, second.id)
        self.assertEqual(len(v.list()), 2)

    def test_restore_of_a_path_or_elsewhere_adds_no_snapshot(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        self.write("later.txt", "new")
        out = self.dir.parent / (self.dir.name + "-out")
        self.addCleanup(shutil.rmtree, out, True)
        for done in (v.restore(first.id, into=out), v.restore(first.id, path="a.txt")):
            self.assertIsNone(done.saved_as)
            self.assertEqual(done.removed, [])
        self.assertTrue((self.dir / "later.txt").exists())
        self.assertEqual(len(v.list()), 1)

    def test_restore_into_the_vault_itself_is_refused(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        for into in ("", self.dir, self.dir / "sub" / ".."):
            with self.assertRaises(RewindError):
                v.restore(first.id, into=into, force=True)
        self.assertEqual(self.read("a.txt"), "two")

    def test_restore_changes_nothing_when_saving_first_fails(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        self.write("later.txt", "new")
        with mock.patch.object(v.store, "put_file", side_effect=PermissionError("no")):
            with self.assertRaises(RewindError):
                v.restore(first.id, force=True)
        self.assertEqual(self.read("a.txt"), "two")
        self.assertEqual(self.read("later.txt"), "new")
        self.assertEqual(len(v.list()), 1)

    def test_restore_changes_nothing_when_a_blob_is_missing(self):
        self.write("a.txt", "one")
        self.write("b.txt", "lost")
        v = Vault.init(self.dir)
        first = v.snapshot()
        v.store.delete(first.files["b.txt"].h)
        self.write("a.txt", "two")
        (self.dir / "b.txt").unlink()
        with self.assertRaises(BlobMissing):
            v.restore(first.id, force=True)
        self.assertEqual(self.read("a.txt"), "two")

    def test_restore_saves_an_edit_with_the_same_size_and_time(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        later = self.write("later.txt", "AAAA")
        v.snapshot()
        st = later.stat()
        later.write_text("BBBB", encoding="utf-8")
        os.utime(later, ns=(st.st_atime_ns, st.st_mtime_ns))
        done = v.restore(first.id, force=True)
        self.assertFalse(later.exists())
        v.restore(done.saved_as, force=True)
        self.assertEqual(self.read("later.txt"), "BBBB")

    @unittest.skipIf(os.name == "nt", "Windows has no such permission bits")
    def test_undo_brings_back_permissions(self):
        script = self.write("run.sh", "echo")
        os.chmod(script, 0o644)
        v = Vault.init(self.dir)
        first = v.snapshot()
        os.chmod(script, 0o700)
        done = v.restore(first.id, force=True)
        self.assertEqual(script.stat().st_mode & 0o777, 0o644)
        v.restore(done.saved_as, force=True)
        self.assertEqual(script.stat().st_mode & 0o777, 0o700)

    def test_restore_leaves_excluded_files_alone(self):
        self.write("a.txt", "one")
        self.write("my.local", "old")
        self.write("gone.local", "old")
        v = Vault.init(self.dir)
        first = v.snapshot()
        v.add_exclude("*.local")
        self.write("my.local", "new")
        (self.dir / "gone.local").unlink()
        done = v.restore(first.id, force=True)
        self.assertEqual(self.read("my.local"), "new")
        self.assertFalse((self.dir / "gone.local").exists())
        self.assertEqual(done.left_alone, ["gone.local", "my.local"])
        v.restore(first.id, path="my.local", force=True)
        self.assertEqual(self.read("my.local"), "old")

    def test_undo_works_after_a_folder_with_excluded_files_became_a_file(self):
        self.write("y/s.local", "old")
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        v.add_exclude("*.local")
        shutil.rmtree(self.dir / "y")
        self.write("y", "mine")
        done = v.restore(first.id)
        v.restore(done.saved_as)
        self.assertEqual(self.read("y"), "mine")

    def test_restore_keeps_the_history_whatever_is_excluded(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir, excludes=["*.log"])
        first = v.snapshot()
        self.assertEqual(set(first.files), {"a.txt"})
        self.write("later.txt", "new")
        second = v.snapshot()
        v.restore(first.id, force=True)
        v.restore(second.id, force=True)
        self.assertEqual(self.read("later.txt"), "new")

    @unittest.skipIf(os.name == "nt", "a backslash separates folders on Windows")
    def test_a_backslash_can_be_part_of_a_name(self):
        for rel in ("top\\x.txt", "s/dev\\x2d.txt", "s/a\\b.txt", "s/a/b.txt"):
            self.write(rel, rel)
        v = Vault.init(self.dir)
        snap = v.snapshot()
        self.assertEqual(len(snap.files), 4)
        for rel in snap.files:
            self.assertEqual(v.content_at(snap.id, rel).decode(), rel)
            self.write(rel, "changed")
        v.restore(snap.id, path="s/dev\\x2d.txt")
        self.assertEqual(self.read("s/dev\\x2d.txt"), "s/dev\\x2d.txt")
        v.restore(snap.id)
        self.assertEqual(self.read("s/a\\b.txt"), "s/a\\b.txt")

    def test_restore_swaps_a_file_and_a_folder(self):
        self.write("x", "file")
        self.write("y/deep/f.txt", "in a folder")
        self.write("z.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        (self.dir / "x").unlink()
        shutil.rmtree(self.dir / "y")
        self.write("x/deep/new.txt", "new")
        (self.dir / "x" / "empty").mkdir()
        self.write("y", "now a file")
        self.write("z.txt", "two")
        done = v.restore(first.id)
        self.assertEqual(self.read("x"), "file")
        self.assertEqual(self.read("y/deep/f.txt"), "in a folder")
        self.assertEqual(self.read("z.txt"), "one")
        v.restore(done.saved_as)
        self.assertEqual(self.read("x/deep/new.txt"), "new")
        self.assertEqual(self.read("y"), "now a file")

    def test_restore_refuses_when_an_unsaved_file_is_in_the_way(self):
        self.write("a.txt", "one")
        self.write("x", "file")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        (self.dir / "x").unlink()
        self.write("x/node_modules/kept.js", "excluded, so not saved")
        self.write("later.txt", "new")
        with self.assertRaises(RewindError):
            v.restore(first.id, force=True)
        self.assertEqual(self.read("a.txt"), "two")
        self.assertEqual(self.read("later.txt"), "new")
        self.assertEqual(self.read("x/node_modules/kept.js"), "excluded, so not saved")

    @needs_permissions
    def test_restore_does_not_touch_what_is_already_right(self):
        self.write("a.txt", "one")
        self.write("ro/f.txt", "same")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        self.write("later.txt", "new")
        self.addCleanup(os.chmod, self.dir / "ro", 0o700)
        os.chmod(self.dir / "ro", 0o500)
        done = v.restore(first.id)
        self.assertEqual(done, ["a.txt", "ro/f.txt"])
        self.assertEqual(done.copies, 1)
        self.assertEqual(self.read("a.txt"), "one")
        v.restore(done.saved_as)
        self.assertEqual(self.read("later.txt"), "new")

    @needs_permissions
    def test_restore_carries_on_past_a_file_it_cannot_change(self):
        for rel in ("a.txt", "ro/f.txt", "z.txt"):
            self.write(rel, "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        for rel in ("a.txt", "ro/f.txt", "z.txt"):
            self.write(rel, "two")
        self.write("later.txt", "new")
        self.write("ro/later.txt", "new")
        self.addCleanup(os.chmod, self.dir / "ro", 0o700)
        os.chmod(self.dir / "ro", 0o500)
        with self.assertRaises(RestoreIncomplete) as caught:
            v.restore(first.id, force=True)
        done = caught.exception.result
        self.assertEqual([rel for rel, _why in done.failed],
                         ["ro/later.txt", "ro/f.txt"])
        self.assertEqual(self.read("a.txt"), "one")
        self.assertEqual(self.read("z.txt"), "one")
        self.assertFalse((self.dir / "later.txt").exists())
        self.assertTrue(v.status().is_empty())
        v.restore(done.saved_as, force=True)
        for rel in ("a.txt", "ro/f.txt", "z.txt"):
            self.assertEqual(self.read(rel), "two")
        self.assertEqual(self.read("later.txt"), "new")

    @needs_permissions
    def test_restore_of_a_file_refuses_when_no_copy_can_be_kept(self):
        path = self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        path.write_text("two, never saved")
        os.chmod(path, 0o000)
        with self.assertRaises(RewindError):
            v.restore(first.id, path="a.txt")
        os.chmod(path, 0o600)
        self.assertEqual(self.read("a.txt"), "two, never saved")

    def test_a_failed_safety_copy_leaves_nothing_behind(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")

        def disk_full(_src, dest):
            Path(dest).write_text("tw")
            raise OSError("disk full")

        with mock.patch("rewind.vault.shutil.copy2", side_effect=disk_full):
            with self.assertRaises(RewindError):
                v.restore(first.id, path="a.txt")
            self.assertEqual(self.read("a.txt"), "two")
            self.assertEqual(v.restore(first.id).copies, 0)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         [".rewind", "a.txt"])

    @unittest.skipIf(os.name == "nt", "Windows counts name length differently")
    def test_safety_copy_of_a_file_with_a_long_name(self):
        name = "\u3042" * 82 + ".txt"  # 250 bytes
        try:
            self.write(name, "one")
        except OSError:
            self.skipTest("this disk has a shorter limit")
        v = Vault.init(self.dir)
        first = v.snapshot()
        for path in (None, name):
            self.write(name, "two")
            self.assertEqual(v.restore(first.id, path=path).copies, 1)
            self.assertEqual(self.read(name), "one")
        self.assertEqual(len(list(self.dir.glob("*.rewind-bak*"))), 2)

    @needs_permissions
    def test_restore_refuses_when_a_folder_cannot_be_read(self):
        self.write("a.txt", "one")
        self.write("z/f.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        self.write("z/f.txt", "two")
        self.addCleanup(os.chmod, self.dir / "z", 0o700)
        for mode in (0o000, 0o300, 0o400):
            os.chmod(self.dir / "z", mode)
            with self.assertRaises(RewindError):
                v.restore(first.id, force=True)
            self.assertEqual(self.read("a.txt"), "two")
        os.chmod(self.dir / "z", 0o700)
        self.assertEqual(self.read("z/f.txt"), "two")

    def link(self, rel, target):
        try:
            os.symlink(target, self.dir / rel)
        except (OSError, NotImplementedError):
            self.skipTest("cannot make links here")

    def test_restore_leaves_links_alone(self):
        self.write("a.txt", "one")
        self.write("was-a-file", "one")
        self.link("link", "a.txt")
        v = Vault.init(self.dir)
        first = v.snapshot()
        (self.dir / "was-a-file").unlink()
        self.link("was-a-file", "nowhere")
        self.link("newer", "a.txt")
        self.write("a.txt", "two")
        done = v.restore(first.id, force=True)
        self.assertEqual(self.read("a.txt"), "one")
        self.assertEqual(done.left_alone, ["link", "newer", "was-a-file"])
        for name, target in (("link", "a.txt"), ("newer", "a.txt"),
                             ("was-a-file", "nowhere")):
            self.assertEqual(os.readlink(self.dir / name), target)

    @needs_permissions
    def test_a_link_to_an_unreadable_file_does_not_block_a_restore(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        secret = self.dir.parent / (self.dir.name + "-secret")
        secret.write_text("not yours")
        self.addCleanup(secret.unlink)
        os.chmod(secret, 0o000)
        self.link("log", secret)
        v.restore(first.id, force=True)
        self.assertEqual(self.read("a.txt"), "one")
        self.assertEqual(os.readlink(self.dir / "log"), str(secret))

    def test_restore_elsewhere_never_writes_through_a_linked_folder(self):
        self.write("notes/n.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("notes/n.txt", "two")
        out = self.dir.parent / (self.dir.name + "-out")
        out.mkdir()
        self.addCleanup(shutil.rmtree, out, True)
        self.link(out / "notes", self.dir / "notes")
        with self.assertRaises(RewindError):
            v.restore(first.id, into=out)
        self.assertEqual(self.read("notes/n.txt"), "two")

    def test_restore_never_writes_into_a_linked_folder_of_the_vault(self):
        self.write("notes/n.txt", "one")
        self.write("other/n.txt", "other")
        v = Vault.init(self.dir)
        first = v.snapshot()
        shutil.rmtree(self.dir / "notes")
        self.link("notes", self.dir / "other")
        with self.assertRaises(RewindError):
            v.restore(first.id, force=True)
        self.assertEqual(self.read("other/n.txt"), "other")

    def test_restore_never_writes_through_a_linked_folder(self):
        self.write("a.txt", "one")
        self.write("notes/n.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        out = self.dir.parent / (self.dir.name + "-moved")
        self.addCleanup(shutil.rmtree, out, True)
        shutil.move(str(self.dir / "notes"), str(out))
        self.link("notes", out)
        (out / "n.txt").write_text("two")
        self.write("a.txt", "two")
        for path in (None, "notes/n.txt"):
            with self.assertRaises(RewindError):
                v.restore(first.id, path=path, force=True)
        self.assertEqual((out / "n.txt").read_text(), "two")
        self.assertEqual(self.read("a.txt"), "two")

    def test_restore_works_when_the_latest_snapshot_is_damaged(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        first = v.snapshot()
        self.write("a.txt", "two")
        second = v.snapshot()
        (v.timeline.snap_dir / (second.id + ".json")).write_text("")
        done = v.restore(first.id, force=True)
        self.assertEqual(self.read("a.txt"), "one")
        v.restore(done.saved_as, force=True)
        self.assertEqual(self.read("a.txt"), "two")

    def test_the_later_of_two_snapshots_at_one_moment_counts(self):
        from rewind.util import now_utc
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        moment = now_utc()
        with mock.patch("rewind.snapshot.now_utc", return_value=moment):
            v.snapshot("before restore")
            later = v.snapshot("restored")
        self.assertEqual(v.timeline.at(moment).id, later.id)

    def test_restore_result_is_a_normal_list(self):
        self.write("a.txt", "one")
        v = Vault.init(self.dir)
        done = v.restore(v.snapshot().id)
        self.assertEqual(done, ["a.txt"])
        self.assertEqual(type(done)(p for p in done), ["a.txt"])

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

    def test_parse_when_months_and_years(self):
        from rewind.util import now_utc
        base = now_utc()
        self.assertEqual((base - parse_when("2 months", base=base)).days, 60)
        self.assertEqual((base - parse_when("1y", base=base)).days, 365)
        with self.assertRaises(ValueError):
            parse_when("99999999999d")

    @unittest.skipUnless(hasattr(time, "tzset"), "cannot change the time zone here")
    def test_parse_when_uses_local_time(self):
        def set_zone(name):
            if name is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = name
            time.tzset()

        self.addCleanup(set_zone, os.environ.get("TZ"))
        set_zone("WIB-7")
        base = datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc)  # 05:00 on the 25th
        for text, expected in (("today", (24, 17, 0)), ("yesterday", (23, 17, 0)),
                               ("04:30", (24, 21, 30)), ("2026-12-25", (24, 17, 0))):
            got = parse_when(text, base=base)
            self.assertEqual((got.day, got.hour, got.minute), expected, text)
        # The clock went back one hour at 02:00 that day.
        set_zone("EST5EDT,M3.2.0,M11.1.0")
        base = datetime(2026, 11, 1, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_when("today", base=base).hour, 4)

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

    def test_commands_take_a_time_or_an_id(self):
        self.write("a.txt", "hello")
        self.run_cli("init", str(self.dir))
        self.run_cli("-C", str(self.dir), "save")
        start = self._first_id()[:17]
        for ref in ("0m", "now", start):
            for command in (["show", ref, "a.txt"], ["diff", ref], ["diff", ref, ref],
                            ["catdiff", ref, ref, "a.txt"], ["restore", ref]):
                self.assertEqual(self.run_cli("-C", str(self.dir), *command), 0, command)
        for ref in ("garbage", "25:00", "2 parsecs", "1 year", "99999999999d"):
            for command in (["show", ref, "a.txt"], ["diff", ref], ["restore", ref]):
                self.assertEqual(self.run_cli("-C", str(self.dir), *command), 1, command)

    def watch(self, *between):
        """Run `rewind watch`, calling one function during each pause."""
        steps = iter(between)

        def pause(_seconds):
            step = next(steps, None)
            if step is None:
                raise KeyboardInterrupt
            step()

        out = StringIO()
        with redirect_stdout(out), redirect_stderr(out), mock.patch(
                "rewind.cli.time.sleep", side_effect=pause):
            self.assertEqual(self.run_cli("-C", str(self.dir), "watch"), 0)
        return out.getvalue()

    def test_watch_takes_the_first_snapshot(self):
        self.write("a.txt", "one")
        self.run_cli("init", str(self.dir))
        out = self.watch(lambda: None, lambda: self.write("a.txt", "two!"))
        self.assertIn("first snapshot, 1 files", out)
        self.assertIn("no change", out)
        self.assertIn("1 changed", out)
        self.assertEqual(len(Vault.open(self.dir).list()), 2)

    @needs_permissions
    def test_watch_carries_on_after_a_file_it_cannot_read(self):
        path = self.write("a.txt", "one")
        self.run_cli("init", str(self.dir))
        os.chmod(path, 0o000)
        out = self.watch(lambda: os.chmod(path, 0o600))
        self.assertIn("not saved: ", out)
        self.assertIn("first snapshot, 1 files", out)

    @needs_permissions
    def test_save_reports_a_file_it_cannot_read(self):
        os.chmod(self.write("a.txt", "one"), 0o000)
        self.run_cli("init", str(self.dir))
        err = StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.run_cli("-C", str(self.dir), "save"), 1)
        self.assertIn("a.txt", err.getvalue())

    def test_save_skips_a_file_deleted_meanwhile(self):
        self.write("a.txt", "one")
        gone = self.write("b.txt", "two")
        v = Vault.init(self.dir)
        real = v.store.put_file

        def put_file(path):
            if Path(path).name == "a.txt":
                gone.unlink()
            return real(path)

        with mock.patch.object(v.store, "put_file", side_effect=put_file):
            with mock.patch("rewind.snapshot.scan_tree", side_effect=lambda *a: (
                    {k: scan_tree(*a)[0][k] for k in ("a.txt", "b.txt")}, [])):
                self.assertEqual(set(v.snapshot().files), {"a.txt"})

    def test_init_uses_the_directory_given_with_C(self):
        (self.dir / "sub").mkdir()
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        elsewhere = tempfile.mkdtemp(prefix="rewind-test-")
        self.addCleanup(shutil.rmtree, elsewhere, True)
        self.addCleanup(os.chdir, here)
        os.chdir(elsewhere)
        self.assertEqual(self.run_cli("-C", str(self.dir), "init"), 0)
        self.assertEqual(self.run_cli("-C", str(self.dir), "init", "sub"), 0)
        self.assertTrue(Vault(self.dir).exists)
        self.assertTrue(Vault(self.dir / "sub").exists)
        self.assertEqual(os.listdir(elsewhere), [])
        self.assertEqual(self.run_cli("init"), 0)
        self.assertEqual(os.listdir(elsewhere), [".rewind"])

    def test_history_without_a_config_is_opened(self):
        # What "rewind -C DIR init" and "rewind -C DIR save" left in DIR in 0.1.0.
        self.write("a.txt", "one")
        first = Vault(self.dir).snapshot("old")
        self.write("a.txt", "two")
        self.assertEqual(self.run_cli("-C", str(self.dir), "restore", first.id), 0)
        self.assertEqual(self.read("a.txt"), "one")
        self.assertTrue(Vault(self.dir).exists)

    def test_save_refuses_a_directory_that_is_no_vault(self):
        self.assertEqual(self.run_cli("-C", str(self.dir), "save"), 1)
        self.assertEqual(list(self.dir.iterdir()), [])
        self.run_cli("init", str(self.dir))
        self.assertEqual(self.run_cli("-C", str(self.dir / "typo"), "save"), 1)
        self.assertFalse((self.dir / "typo").exists())
        self.assertEqual(Vault(self.dir).list(), [])

    def test_show_gives_back_the_exact_bytes(self):
        data = "caf\u00e9 \u3042\r\n".encode("utf-8") + b"\xff no newline"
        (self.dir / "a.bin").write_bytes(data)
        self.run_cli("init", str(self.dir))
        self.run_cli("-C", str(self.dir), "save")
        done = subprocess.run(
            [sys.executable, "-m", "rewind", "-C", str(self.dir), "show",
             self._first_id(), "a.bin"], stdout=subprocess.PIPE,
            cwd=str(Path(__file__).resolve().parent.parent),
            env=dict(os.environ, PYTHONIOENCODING="cp1252"))
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stdout, data)

    def test_status_without_snapshot(self):
        self.run_cli("init", str(self.dir))
        self.assertEqual(self.run_cli("-C", str(self.dir), "status"), 0)

    def test_restore_says_what_it_removed_and_how_to_undo(self):
        import shlex
        self.write("a.txt", "one")
        self.run_cli("init", str(self.dir))
        self.run_cli("-C", str(self.dir), "save")
        for force in ([], ["--force"]):
            self.write("a.txt", "two")
            self.write("later.txt", "new")
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(self.run_cli(
                    "-C", str(self.dir), "restore", *force, self._first_id()), 0)
            self.assertIn("Removed 1 file(s)", out.getvalue())
            self.assertIn("later.txt", out.getvalue())
            self.assertEqual("rewind-bak" in out.getvalue(), not force)
            self.assertFalse((self.dir / "later.txt").exists())
            # The last line is the command that undoes it, as printed.
            undo = out.getvalue().splitlines()[-1]
            self.assertTrue(undo.startswith("To undo: rewind "), undo)
            if os.name != "nt":
                self.assertEqual(self.run_cli(*shlex.split(undo)[3:]), 0)
                self.assertEqual(self.read("later.txt"), "new")

    def test_interrupted_restore_says_how_to_undo(self):
        self.write("a.txt", "one")
        self.run_cli("init", str(self.dir))
        self.run_cli("-C", str(self.dir), "save")
        self.write("a.txt", "two")
        self.write("later.txt", "new")
        err = StringIO()
        with redirect_stderr(err), mock.patch(
                "rewind.store.BlobStore.copy_to", side_effect=KeyboardInterrupt):
            self.assertEqual(self.run_cli(
                "-C", str(self.dir), "restore", self._first_id()), 130)
        undo = err.getvalue().split()[-1]
        self.assertIn("To undo: rewind ", err.getvalue())
        self.assertEqual(self.run_cli("-C", str(self.dir), "restore", undo), 0)
        self.assertEqual(self.read("a.txt"), "two")
        self.assertEqual(self.read("later.txt"), "new")

    @needs_permissions
    def test_incomplete_restore_is_reported(self):
        self.write("ro/a.txt", "one")
        self.run_cli("init", str(self.dir))
        self.run_cli("-C", str(self.dir), "save")
        self.write("ro/later.txt", "new")
        self.addCleanup(os.chmod, self.dir / "ro", 0o700)
        os.chmod(self.dir / "ro", 0o500)
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(self.run_cli(
                "-C", str(self.dir), "restore", self._first_id()), 1)
        self.assertIn("Could not change 1 file(s)\n  ro/later.txt (", out.getvalue())
        self.assertIn("To undo: rewind ", out.getvalue())

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs byte file names")
    def test_restore_prints_any_file_name(self):
        self.write("a.txt", "one")
        self.run_cli("init", str(self.dir))
        self.run_cli("-C", str(self.dir), "save")
        with open(os.fsencode(str(self.dir)) + b"/caf\xe9.txt", "w") as fh:
            fh.write("new")
        done = subprocess.run(
            [sys.executable, "-m", "rewind", "-C", str(self.dir), "restore",
             self._first_id()], cwd=str(Path(__file__).resolve().parent.parent),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn(b"To undo: rewind ", done.stdout)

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
