"""The vault ties everything together: config, blobs, snapshots, restore.

A vault is a directory containing a ``.rewind`` folder. Inside it live the
blob store, the snapshot timeline and a small config file. The tracked working
tree is the vault directory itself, so dropping a ``.rewind`` folder into any
directory turns that directory into a time machine.
"""

from __future__ import annotations

import json
import os
import shutil
import stat as stat_mod
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .diff import ChangeSet, diff_snapshots, diff_worktree
from .errors import (
    AlreadyAVault, BlobMissing, NotAVault, RestoreIncomplete, RewindError,
    SnapshotNotFound)
from .snapshot import (
    DEFAULT_EXCLUDES, Entry, Snapshot, create_snapshot, is_excluded)
from .store import BlobStore
from .timeline import Timeline
from .util import find_vault, norm_rel

CONFIG_NAME = "config.json"
_VAULT_DIR = ".rewind"


class RestoredPaths(list):
    """The paths a restore brought back, plus what else it did.

    ``copies`` is how many overwritten files were kept as ``.rewind-bak``. Only a
    full restore fills in the rest: ``removed`` lists the files it deleted because
    they were not in the snapshot, ``left_alone`` the links and excluded files it
    did not touch, ``failed`` the (path, reason) pairs it could not change, and
    ``saved_as`` is the id of the snapshot that holds the folder as it was before.
    """

    def __init__(self, paths: Iterable[str] = ()) -> None:
        super().__init__(paths)
        self.copies = 0
        self.removed: List[str] = []
        self.left_alone: List[str] = []
        self.failed: List[Tuple[str, str]] = []
        self.saved_as: Optional[str] = None


class Vault:
    """A versioned directory backed by a content-addressed store."""

    def __init__(self, root) -> None:
        self.root = Path(root).resolve()
        self.meta = self.root / _VAULT_DIR
        self.store = BlobStore(self.meta)
        self.timeline = Timeline(self.meta)
        # Set as soon as a full restore starts to change files, so that even an
        # interrupted one can be undone.
        self.saved_before_restore: Optional[str] = None

    # -- lifecycle --------------------------------------------------------
    @classmethod
    def init(cls, root, excludes: Optional[Iterable[str]] = None) -> "Vault":
        root = Path(root).resolve()
        meta = root / _VAULT_DIR
        if (meta / CONFIG_NAME).is_file():
            raise AlreadyAVault(str(root))
        meta.mkdir(parents=True, exist_ok=True)
        (meta / "objects").mkdir(exist_ok=True)
        (meta / "snapshots").mkdir(exist_ok=True)
        config = {
            "version": 1,
            "root": str(root),
            "excludes": list(excludes) if excludes is not None else list(DEFAULT_EXCLUDES),
            "created": _now_iso(),
        }
        with open(meta / CONFIG_NAME, "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=2, sort_keys=True)
        return cls(root)

    @classmethod
    def open(cls, start) -> "Vault":
        root = find_vault(start)
        if root is None:
            raise NotAVault(
                "no rewind vault found in {} or any parent directory".format(start)
            )
        return cls(root)

    @property
    def exists(self) -> bool:
        return (self.meta / CONFIG_NAME).is_file()

    # -- config -----------------------------------------------------------
    def config(self) -> dict:
        try:
            with open(self.meta / CONFIG_NAME, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"version": 1, "root": str(self.root),
                    "excludes": list(DEFAULT_EXCLUDES)}

    def excludes(self) -> List[str]:
        patterns = list(self.config().get("excludes", DEFAULT_EXCLUDES))
        # Tracking the vault inside itself would let a restore delete history.
        return patterns if _VAULT_DIR in patterns else [_VAULT_DIR] + patterns

    def save_config(self, config: dict) -> None:
        with open(self.meta / CONFIG_NAME, "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=2, sort_keys=True)

    def add_exclude(self, pattern: str) -> None:
        config = self.config()
        patterns = list(config.get("excludes", DEFAULT_EXCLUDES))
        if pattern not in patterns:
            patterns.append(pattern)
        config["excludes"] = patterns
        self.save_config(config)

    # -- snapshot ---------------------------------------------------------
    def snapshot(self, label: str = "manual") -> Snapshot:
        prev = self.timeline.latest()
        snap = create_snapshot(self.store, self.root, label=label,
                               excludes=self.excludes(), prev=prev)
        self.timeline.add(snap)
        return snap

    def status(self) -> ChangeSet:
        """Changes on disk since the last snapshot (size/mtime based)."""
        last = self.timeline.latest()
        if last is None:
            return ChangeSet()
        return diff_worktree(last, self.root, self.excludes())

    # -- reading history --------------------------------------------------
    def list(self) -> List[dict]:
        return self.timeline.summaries()

    def resolve(self, ref: str) -> Snapshot:
        return self.timeline.get(ref)

    def latest(self) -> Optional[Snapshot]:
        return self.timeline.latest()

    def changes_between(self, ref_a: str, ref_b: str) -> ChangeSet:
        return diff_snapshots(self.resolve(ref_a), self.resolve(ref_b))

    # -- restore ----------------------------------------------------------
    def restore(self, ref: str, path: Optional[str] = None,
                into: Optional[str] = None, force: bool = False) -> RestoredPaths:
        """Bring files from a snapshot back onto disk.

        ``path`` limits the restore to one tracked file or directory prefix.
        ``into`` redirects the output to another directory instead of writing
        over the working tree. Returns the list of paths written.

        A full restore also removes files that are not in the snapshot. It saves
        the working tree as a snapshot first, and changes nothing if a file that
        it would replace or remove could not be saved. Links and excluded files
        are left alone. RestoreIncomplete is raised if some files could not be
        changed; everything else is restored by then.
        """
        snap = self.resolve(ref)
        prefix = _norm(path) if path else None
        targets = sorted(p for p in snap.files if prefix is None or p == prefix
                         or p.startswith(prefix + "/"))
        if prefix is not None and not targets:
            raise SnapshotNotFound("not in snapshot: " + prefix)
        if into is None and prefix is None:
            return self._restore_all(snap, targets, backup=not force)

        base = self.root if into is None else self._other_folder(into)
        for rel in targets:
            _refuse_linked_parent(base, rel)
        done = RestoredPaths()
        for rel in targets:
            dest = base / rel
            try:
                if into is None and not force and dest.exists():
                    # The only copy of the current file, so it has to succeed.
                    _backup(dest)
                    done.copies += 1
                self._write(snap.files[rel], dest)
            except OSError as e:
                raise RewindError("could not restore {}: {}".format(rel, e)) from e
            done.append(rel)
        return done

    def _other_folder(self, into) -> Path:
        if not str(into):
            raise RewindError("no directory given to restore into")
        base = Path(into).resolve()
        # Two spellings can be one folder on a disk that ignores case.
        if base == self.root or (base.exists() and os.path.samefile(base, self.root)):
            raise RewindError("cannot restore into the vault itself; leave out "
                              "--into to restore in place")
        return base

    def _write(self, entry: Entry, dest: Path) -> None:
        self.store.copy_to(entry.h, dest)
        _restore_meta(dest, entry)

    def _restore_all(self, snap: Snapshot, targets: List[str],
                     backup: bool) -> RestoredPaths:
        """Put the whole working tree back: save, check, remove, then write."""
        self.saved_before_restore = None
        try:
            before = self._record_state("before restore")
            left_alone = self._check_all_saved(targets, before)
        except OSError as e:
            raise RewindError("nothing was restored, because the current files "
                              "could not be saved first: {}".format(e)) from e
        targets = [rel for rel in targets if rel not in left_alone]
        now, then = _contents(before), _contents(snap)
        for rel in targets:
            if now.get(rel) != then[rel] and not self.store.has(snap.files[rel].h):
                raise BlobMissing("nothing was restored, because the vault has lost "
                                  "the contents of " + rel)

        done = RestoredPaths()
        done.saved_as = self.saved_before_restore = before.id
        # Removing comes first: a newer file or folder can be in the way of an
        # older one, or be the same file under a new spelling of its name.
        for rel in sorted(set(before.files) - set(snap.files)):
            if os.path.islink(self.root / rel):
                left_alone.add(rel)
                continue
            try:
                os.unlink(self.root / rel)
            except FileNotFoundError:
                pass
            except OSError as e:
                done.failed.append((rel, e.strerror or str(e)))
                continue
            done.removed.append(rel)
        for rel in targets:
            entry, dest = snap.files[rel], self.root / rel
            try:
                if now.get(rel) == then[rel]:
                    _restore_meta(dest, entry)  # Only the time can differ.
                else:
                    _remove_empty_folders(dest)
                    if backup and dest.exists():
                        done.copies += _try_backup(dest)
                    self._write(entry, dest)
            except OSError as e:
                done.failed.append((rel, e.strerror or str(e)))
                continue
            done.append(rel)
        done.left_alone = sorted(left_alone)
        try:
            # Without this, "the latest snapshot" would be the state just undone.
            self._record_state(
                ("partly restored " if done.failed else "restored ") + snap.id,
                prev=None if done.failed else snap)
        except OSError as e:
            done.failed.append((_VAULT_DIR, e.strerror or str(e)))
        if done.failed:
            raise RestoreIncomplete(done)
        return done

    def _record_state(self, label: str, prev: Optional[Snapshot] = None) -> Snapshot:
        """Save the working tree, unless the latest snapshot already matches it.

        Without ``prev`` every file is read, so an edit that kept the size and
        mtime is saved too.
        """
        state = create_snapshot(self.store, self.root, label=label,
                                excludes=self.excludes(), prev=prev)
        try:
            last = self.timeline.latest()
        except (RewindError, OSError, ValueError, KeyError):
            last = None  # A damaged latest snapshot must not block a restore.
        if last is not None and _contents(last) == _contents(state):
            return last
        self.timeline.add(state)
        return state

    def _check_all_saved(self, targets: List[str], before: Snapshot) -> Set[str]:
        """Refuse a full restore that would destroy something not in ``before``.

        Returns the targets to leave alone: links, and files excluded by now.
        """
        excludes = self.excludes()
        # Compared by file, not by name: on Windows and macOS one file can be
        # reached under several spellings.
        saved = set()
        for rel in before.files:
            info = _lstat(self.root / rel)
            if info is not None:
                saved.add((info.st_dev, info.st_ino))

        def check(path, info) -> None:
            if (not stat_mod.S_ISREG(info.st_mode)
                    or (info.st_dev, info.st_ino) not in saved
                    or is_excluded(norm_rel(os.path.relpath(path, self.root)), excludes)):
                raise RewindError(
                    "nothing was restored, because this is in the way and is not "
                    "saved in a snapshot: {}. Move it away and try again".format(path))

        left_alone = set()
        for rel in targets:
            dest = self.root / rel
            if is_excluded(rel, excludes):
                left_alone.add(rel)
                continue
            _refuse_linked_parent(self.root, rel)
            info = _lstat(dest)
            if info is None:
                for parent in _parents(self.root, rel):
                    info = _lstat(parent)
                    if info is not None and not stat_mod.S_ISDIR(info.st_mode):
                        check(parent, info)
            elif stat_mod.S_ISLNK(info.st_mode):
                left_alone.add(rel)
            elif stat_mod.S_ISDIR(info.st_mode):
                for folder, dirs, names in os.walk(str(dest), onerror=_raise):
                    for name in dirs + names:
                        path = os.path.join(folder, name)
                        info = os.lstat(path)
                        if not stat_mod.S_ISDIR(info.st_mode):
                            check(path, info)
            else:
                check(dest, info)
        return left_alone

    # -- content helpers --------------------------------------------------
    def content_at(self, ref: str, path: str) -> bytes:
        snap = self.resolve(ref)
        rel = _norm(path)
        entry = snap.files.get(rel)
        if entry is None:
            raise SnapshotNotFound("not in snapshot: " + rel)
        return self.store.get_bytes(entry.h)

    # -- maintenance ------------------------------------------------------
    def gc(self) -> dict:
        """Delete blobs no longer referenced by any snapshot."""
        live = set()
        for summary in self.timeline.summaries():
            try:
                snap = self.resolve(summary["id"])
            except Exception:
                continue
            live.update(e.h for e in snap.files.values())
        removed = 0
        freed = 0
        for digest in list(self.store.digests()):
            if digest not in live:
                try:
                    freed += self.store.size(digest)
                except Exception:
                    pass
                if self.store.delete(digest):
                    removed += 1
        return {"removed": removed, "freed": freed}

    def stats(self) -> dict:
        snaps = self.list()
        store_bytes = self.store.total_size()
        unique_blobs = sum(1 for _ in self.store.digests())
        return {
            "snapshots": len(snaps),
            "blobs": unique_blobs,
            "store_bytes": store_bytes,
            "latest": snaps[-1] if snaps else None,
            "first": snaps[0] if snaps else None,
        }


def _norm(path: str) -> str:
    p = str(path).replace("\\", "/").strip("/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _parents(base: Path, rel: str) -> List[Path]:
    """The folders between ``base`` and a tracked path, topmost first."""
    parts = rel.split("/")[:-1]
    return [base.joinpath(*parts[:n + 1]) for n in range(len(parts))]


def _refuse_linked_parent(base: Path, rel: str) -> None:
    """Never write through a link: what it leads to was not saved."""
    for parent in _parents(base, rel):
        if os.path.islink(parent):
            raise RewindError("nothing was restored, because this folder is a link "
                              "to another place: {}".format(parent))


def _backup(dest: Path) -> None:
    """Copy an about-to-be-overwritten file next to itself as .rewind-bak-N.

    Raises OSError, and leaves no partial copy, when that is not possible.
    """
    n = 0
    while True:
        suffix = ".rewind-bak" + ("" if n == 0 else str(n))
        name = dest.name
        while len(os.fsencode(name + suffix)) > 255:  # The usual limit for a name.
            name = name[:-1]
        cand = dest.with_name(name + suffix)
        if not os.path.lexists(cand):
            try:
                shutil.copy2(dest, cand)
            except OSError:
                _silent_unlink(cand)
                raise
            return
        n += 1


def _try_backup(dest: Path) -> bool:
    """Like _backup, for a file that is also saved in a snapshot."""
    try:
        _backup(dest)
        return True
    except OSError:
        return False


def _contents(snap: Snapshot) -> Dict[str, Tuple[str, int]]:
    return {rel: (entry.h, entry.mode) for rel, entry in snap.files.items()}


def _lstat(path) -> Optional[os.stat_result]:
    """Like os.lstat, but None when nothing is there. Other errors are raised."""
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _raise(error: OSError) -> None:
    raise error


def _silent_unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _remove_empty_folders(path: Path) -> None:
    """Remove a folder that holds only empty folders. Fails if a file is left."""
    if path.is_dir() and not path.is_symlink():
        for folder, _dirs, _names in os.walk(str(path), topdown=False):
            os.rmdir(folder)


def _restore_meta(dest: Path, entry) -> None:
    try:
        os.chmod(dest, entry.mode)
    except OSError:
        pass
    try:
        os.utime(dest, (entry.mtime, entry.mtime))
    except OSError:
        pass


def _now_iso() -> str:
    from .util import now_utc
    return now_utc().isoformat()
