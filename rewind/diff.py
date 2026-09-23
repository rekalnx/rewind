"""Compare snapshots and the working tree."""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Iterable, List

from .snapshot import Snapshot, scan_tree


@dataclass
class ChangeSet:
    """Paths that were added, removed or modified between two states."""

    added: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    modified: List[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.modified)

    def total(self) -> int:
        return len(self.added) + len(self.removed) + len(self.modified)


def diff_snapshots(a: Snapshot, b: Snapshot) -> ChangeSet:
    """ChangeSet turning state ``a`` into state ``b``."""
    keys_a = set(a.files)
    keys_b = set(b.files)
    added = sorted(keys_b - keys_a)
    removed = sorted(keys_a - keys_b)
    modified = sorted(k for k in (keys_a & keys_b) if a.files[k].h != b.files[k].h)
    return ChangeSet(added, removed, modified)


def diff_worktree(snap: Snapshot, root, excludes: Iterable[str] = ()) -> ChangeSet:
    """ChangeSet between a snapshot and the files currently on disk.

    Uses size and mtime only, so it never hashes the working tree. That keeps
    ``rewind status`` instant even on large trees; pass ``content=True`` to
    :func:`content_diff` when you need to be certain.
    """
    meta, _dirs = scan_tree(root, excludes)
    current = set(meta)
    tracked = set(snap.files)

    added = sorted(current - tracked)
    removed = sorted(tracked - current)
    modified = []
    for rel in sorted(current & tracked):
        size, mtime, _mode = meta[rel]
        entry = snap.files[rel]
        if size != entry.size or abs(mtime - entry.mtime) > 1e-6:
            modified.append(rel)
    return ChangeSet(added, removed, modified)


def unified_text_diff(old_text: str, new_text: str,
                      old_label: str = "before", new_label: str = "after",
                      context: int = 3) -> List[str]:
    """A unified diff between two strings, as a list of lines."""
    return list(difflib.unified_diff(
        old_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=old_label,
        tofile=new_label,
        n=context,
    ))
