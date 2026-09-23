"""Exception types used across rewind."""

from __future__ import annotations


class RewindError(Exception):
    """Base class for every error rewind raises on purpose."""


class NotAVault(RewindError):
    """Raised when a directory is not (and does not contain) a rewind vault."""


class AlreadyAVault(RewindError):
    """Raised when initialising a directory that is already a vault."""


class SnapshotNotFound(RewindError):
    """Raised when a snapshot reference cannot be resolved."""


class BlobMissing(RewindError):
    """Raised when a blob referenced by a snapshot is missing from the store."""
