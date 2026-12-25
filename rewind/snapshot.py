"""Snapshots: an immutable picture of a directory at a moment in time.

A snapshot is a small JSON manifest that maps every tracked path to the digest
of its contents in the blob store, plus the size, mtime and permission bits
needed to bring the file back exactly as it was.
"""

from __future__ import annotations

import fnmatch
import os
import secrets
import stat as stat_mod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

from .store import BlobStore
from .util import now_utc, norm_rel

# Directories and files that are almost never worth versioning, and that would
# otherwise blow up the first snapshot. Users can override with --exclude or by
# editing .rewind/config.json.
DEFAULT_EXCLUDES = [
    ".rewind", ".git", ".hg", ".svn",
    "__pycache__", "*.pyc", "*.pyo", "*.pyd",
    ".DS_Store", "Thumbs.db", "desktop.ini",
    "node_modules", ".venv", "venv", "env",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    "*.rewind-bak*",
]


@dataclass
class Entry:
    """A single tracked file inside a snapshot."""

    h: str              # blob digest
    size: int
    mtime: float
    mode: int = 0o644

    def to_json(self) -> dict:
        return {"h": self.h, "s": self.size, "t": self.mtime, "m": self.mode}

    @classmethod
    def from_json(cls, d: dict) -> "Entry":
        return cls(
            h=d["h"],
            size=int(d.get("s", 0)),
            mtime=float(d.get("t", 0.0)),
            mode=int(d.get("m", 0o644)),
        )


@dataclass
class Snapshot:
    """An immutable manifest of a directory tree."""

    id: str
    time: str
    label: str
    root: str
    files: Dict[str, Entry] = field(default_factory=dict)
    dirs: List[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    @property
    def dt(self) -> datetime:
        return datetime.fromisoformat(self.time)

    def total_bytes(self) -> int:
        return sum(e.size for e in self.files.values())

    def to_json(self) -> dict:
        return {
            "version": 1,
            "id": self.id,
            "time": self.time,
            "label": self.label,
            "root": self.root,
            "dirs": self.dirs,
            "stats": self.stats,
            "files": {p: e.to_json() for p, e in self.files.items()},
        }

    @classmethod
    def from_json(cls, d: dict) -> "Snapshot":
        files = {p: Entry.from_json(v) for p, v in d.get("files", {}).items()}
        return cls(
            id=d["id"],
            time=d["time"],
            label=d.get("label", ""),
            root=d.get("root", ""),
            files=files,
            dirs=list(d.get("dirs", [])),
            stats=dict(d.get("stats", {})),
        )


def new_id(when: datetime = None) -> str:
    """Time-ordered, unique snapshot id: YYYYMMDDThhmmss-<6 hex>."""
    when = when or now_utc()
    return when.strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(3)


def is_excluded(rel: str, excludes: Iterable[str]) -> bool:
    """True if a relative path matches any exclude pattern.

    A pattern matches the whole relative path or any single path component, so
    "node_modules" prunes it anywhere in the tree while "*.log" matches any log
    file.
    """
    parts = rel.split("/")
    for pattern in excludes:
        if fnmatch.fnmatch(rel, pattern):
            return True
        for part in parts:
            if fnmatch.fnmatch(part, pattern):
                return True
    return False


def scan_tree(root, excludes: Iterable[str] = ()) -> Tuple[dict, List[str]]:
    """Walk ``root`` and return (files_meta, dirs).

    ``files_meta`` maps a normalised relative path to (size, mtime, mode).
    No file contents are read here, so this is cheap enough to run often.
    """
    root = Path(root)
    excludes = list(excludes)
    meta: Dict[str, Tuple[int, float, int]] = {}
    dirs: List[str] = []

    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        rel_dir = os.path.relpath(dirpath, str(root))
        keep = []
        for name in dirnames:
            rel = name if rel_dir == "." else norm_rel(os.path.join(rel_dir, name))
            if not is_excluded(rel, excludes):
                keep.append(name)
        dirnames[:] = keep

        if rel_dir != ".":
            dirs.append(norm_rel(rel_dir))

        for name in filenames:
            rel = name if rel_dir == "." else norm_rel(os.path.join(rel_dir, name))
            if is_excluded(rel, excludes):
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if not stat_mod.S_ISREG(st.st_mode):
                continue
            meta[rel] = (int(st.st_size), float(st.st_mtime), stat_mod.S_IMODE(st.st_mode))

    return meta, sorted(dirs)


def create_snapshot(store: BlobStore, root, label: str = "manual",
                    excludes: Iterable[str] = (), prev: Snapshot = None) -> Snapshot:
    """Scan ``root``, store any new blobs and build a snapshot manifest.

    Files whose size and mtime match the previous snapshot reuse their existing
    digest, so an unchanged file is never re-read or re-written.
    """
    root = Path(root).resolve()
    meta, dirs = scan_tree(root, excludes)
    files: Dict[str, Entry] = {}
    reused = 0
    stored = 0

    for rel, (size, mtime, mode) in meta.items():
        prior = prev.files.get(rel) if prev is not None else None
        if (prior is not None and prior.size == size
                and abs(prior.mtime - mtime) < 1e-6 and store.has(prior.h)):
            files[rel] = Entry(prior.h, size, mtime, mode)
            reused += 1
            continue
        try:
            digest, _ = store.put_file(root / rel)
        except OSError:
            # Links are not versioned, so one that leads to a file we may not
            # read is no reason to fail. Neither is a file deleted since the scan.
            if os.path.islink(root / rel) or not os.path.lexists(root / rel):
                continue
            raise
        files[rel] = Entry(digest, size, mtime, mode)
        stored += 1

    return Snapshot(
        id=new_id(),
        time=now_utc().isoformat(),
        label=label,
        root=str(root),
        files=files,
        dirs=dirs,
        stats={"reused": reused, "stored": stored, "scanned": len(meta)},
    )
