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


class RestoreIncomplete(RewindError):
    """Raised when a full restore could not change every file it had to.

    ``result`` is the list a full restore returns, with the paths it could not
    change in ``result.failed``. ``result.saved_as`` is the snapshot to undo to.
    """

    def __init__(self, result) -> None:
        self.result = result
        super().__init__("could not change {} file(s): {}. The folder as it was is "
                         "saved as {}".format(
                             len(result.failed),
                             "; ".join("{} ({})".format(*f) for f in result.failed[:5]),
                             result.saved_as))


class BlobMissing(RewindError):
    """Raised when a blob referenced by a snapshot is missing from the store."""
