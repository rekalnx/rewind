"""Content-addressed blob storage.

Every unique piece of file content is written once, addressed by the SHA-256
digest of its bytes. Storing the same file a thousand times costs one copy,
which is what makes cheap, frequent snapshots possible. Writes are atomic so a
crash mid-snapshot never leaves a half-written blob behind.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Iterator, Tuple

from .errors import BlobMissing

_CHUNK = 1 << 20  # 1 MiB


def hash_bytes(data: bytes) -> str:
    """SHA-256 hex digest of a byte string."""
    return hashlib.sha256(data).hexdigest()


def hash_file(path, chunk_size: int = _CHUNK) -> Tuple[str, int]:
    """Return (sha256_hex, size_bytes) for a file, reading it exactly once."""
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


class BlobStore:
    """A content-addressed store rooted at ``<vault>/objects``."""

    def __init__(self, root) -> None:
        self.root = Path(root)
        self.objects = self.root / "objects"

    # -- addressing -------------------------------------------------------
    def path_for(self, digest: str) -> Path:
        """On-disk location of a blob, sharded by the first two hex chars."""
        return self.objects / digest[:2] / digest[2:]

    def has(self, digest: str) -> bool:
        return self.path_for(digest).is_file()

    def size(self, digest: str) -> int:
        p = self.path_for(digest)
        try:
            return p.stat().st_size
        except OSError:
            raise BlobMissing(digest)

    # -- writing ----------------------------------------------------------
    def put_bytes(self, data: bytes) -> str:
        """Store a byte string, returning its digest. No-op if already present."""
        digest = hash_bytes(data)
        if not self.has(digest):
            dest = self.path_for(digest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(dest, data)
        return digest

    def put_file(self, path) -> Tuple[str, int]:
        """Store a file's contents, returning (digest, size)."""
        digest, size = hash_file(path)
        if not self.has(digest):
            dest = self.path_for(digest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            _atomic_copy(dest, path)
        return digest, size

    # -- reading ----------------------------------------------------------
    def get_bytes(self, digest: str) -> bytes:
        p = self.path_for(digest)
        if not p.is_file():
            raise BlobMissing(digest)
        with open(p, "rb") as fh:
            return fh.read()

    def copy_to(self, digest: str, dest) -> None:
        """Copy a blob's contents to ``dest`` atomically, creating parents."""
        src = self.path_for(digest)
        if not src.is_file():
            raise BlobMissing(digest)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _atomic_copy(dest, src)

    # -- housekeeping -----------------------------------------------------
    def digests(self) -> Iterator[str]:
        """Yield every digest currently stored."""
        if not self.objects.is_dir():
            return
        for shard in sorted(self.objects.iterdir()):
            if not shard.is_dir():
                continue
            for blob in sorted(shard.iterdir()):
                if blob.is_file():
                    yield shard.name + blob.name

    def total_size(self) -> int:
        total = 0
        for digest in self.digests():
            try:
                total += self.path_for(digest).stat().st_size
            except OSError:
                pass
        return total

    def delete(self, digest: str) -> bool:
        try:
            self.path_for(digest).unlink()
            return True
        except FileNotFoundError:
            return False


def _atomic_write(dest: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dest)
    except BaseException:
        _silent_unlink(tmp)
        raise


def _atomic_copy(dest: Path, src) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, _CHUNK)
        os.replace(tmp, dest)
    except BaseException:
        _silent_unlink(tmp)
        raise


def _silent_unlink(path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
