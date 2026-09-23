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
from typing import Iterable, List, Optional

from .diff import ChangeSet, diff_snapshots, diff_worktree
from .errors import AlreadyAVault, NotAVault
from .snapshot import DEFAULT_EXCLUDES, Snapshot, create_snapshot
from .store import BlobStore
from .timeline import Timeline
from .util import find_vault

CONFIG_NAME = "config.json"
_VAULT_DIR = ".rewind"


class Vault:
    """A versioned directory backed by a content-addressed store."""

    def __init__(self, root) -> None:
        self.root = Path(root).resolve()
        self.meta = self.root / _VAULT_DIR
        self.store = BlobStore(self.meta)
        self.timeline = Timeline(self.meta)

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
        return list(self.config().get("excludes", DEFAULT_EXCLUDES))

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
                into: Optional[str] = None, force: bool = False) -> List[str]:
        """Bring files from a snapshot back onto disk.

        ``path`` limits the restore to one tracked file or directory prefix.
        ``into`` redirects the output to another directory instead of writing
        over the working tree. Returns the list of paths written.
        """
        snap = self.resolve(ref)
        prefix = _norm(path) if path else None
        targets = [p for p in snap.files if prefix is None or p == prefix
                   or p.startswith(prefix + "/")]
        if prefix is not None and not targets:
            from .errors import SnapshotNotFound
            raise SnapshotNotFound("not in snapshot: " + prefix)

        written: List[str] = []
        base = Path(into).resolve() if into else self.root
        for rel in sorted(targets):
            entry = snap.files[rel]
            dest = base / rel
            if dest.exists() and not force and into is None:
                # Preserve the current file as a safety copy before overwrite.
                _backup(dest)
            self.store.copy_to(entry.h, dest)
            _restore_meta(dest, entry)
            written.append(rel)

        if into is None and prefix is None:
            self._prune_extras(snap)
        return written

    def _prune_extras(self, snap: Snapshot) -> None:
        """Remove files that exist on disk but not in the snapshot.

        Only ever runs for a full-tree restore (the explicit "go back in time"
        action). Skipped files and the vault metadata are always left alone.
        """
        from .snapshot import scan_tree
        meta, _dirs = scan_tree(self.root, self.excludes())
        for rel in sorted(set(meta) - set(snap.files), reverse=True):
            try:
                os.unlink(self.root / rel)
            except OSError:
                continue

    # -- content helpers --------------------------------------------------
    def content_at(self, ref: str, path: str) -> bytes:
        snap = self.resolve(ref)
        rel = _norm(path)
        entry = snap.files.get(rel)
        if entry is None:
            from .errors import SnapshotNotFound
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


def _backup(dest: Path) -> None:
    """Copy an about-to-be-overwritten file next to itself as .rewind-bak-N."""
    n = 0
    while True:
        cand = dest.with_name(dest.name + ".rewind-bak" + ("" if n == 0 else str(n)))
        if not cand.exists():
            try:
                shutil.copy2(dest, cand)
            except OSError:
                pass
            return
        n += 1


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
