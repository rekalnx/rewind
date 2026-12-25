"""rewind - local time travel for your files. Pure Python, no dependencies.

    >>> from rewind import Vault
    >>> v = Vault.init("notes")
    >>> v.snapshot("first")          # doctest: +SKIP
    >>> v.status().is_empty()        # doctest: +SKIP
"""

from __future__ import annotations

from .errors import (
    AlreadyAVault,
    BlobMissing,
    NotAVault,
    RestoreIncomplete,
    RewindError,
    SnapshotNotFound,
)
from .snapshot import Snapshot
from .store import BlobStore
from .timeline import Timeline
from .util import find_vault, human_age, human_size, parse_when
from .vault import Vault

__version__ = "0.1.0"

__all__ = [
    "Vault",
    "Snapshot",
    "BlobStore",
    "Timeline",
    "find_vault",
    "parse_when",
    "human_age",
    "human_size",
    "RewindError",
    "NotAVault",
    "AlreadyAVault",
    "SnapshotNotFound",
    "BlobMissing",
    "RestoreIncomplete",
    "__version__",
]
