"""A runnable tour of rewind as a library, with no command line involved.

    python examples/tour.py

It creates a temporary vault, edits files between snapshots, then walks the
history back and forward so you can see what each call returns.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rewind import Vault  # noqa: E402
from rewind.util import human_size  # noqa: E402


def show(title: str) -> None:
    print("\n== " + title + " ==")


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="rewind-tour-"))
    try:
        docs = root / "docs"
        docs.mkdir()

        show("init")
        v = Vault.init(root)
        print("vault at", v.root)

        (docs / "hello.txt").write_text("Hello world\n")
        (docs / "draft.txt").write_text("a first draft\n")

        show("save")
        first = v.snapshot("first draft")
        print("snapshot", first.id, "with", len(first.files), "files")

        (docs / "hello.txt").write_text("Hello world, edited\n")
        (docs / "draft.txt").unlink()
        (docs / "new.txt").write_text("something new\n")

        show("status")
        changes = v.status()
        print("added:   ", changes.added)
        print("modified:", changes.modified)
        print("removed: ", changes.removed)

        second = v.snapshot("edits")
        print("snapshot", second.id)

        show("log")
        for snap in v.list():
            print(" ", snap["id"], snap["label"], snap["files"], "files")

        show("read a file from the past")
        print(repr(v.content_at(first.id, "docs/hello.txt")))

        show("restore just one file")
        v.restore(first.id, path="docs/hello.txt", force=True)
        print((docs / "hello.txt").read_text().strip())

        show("restore the whole tree")
        v.restore(first.id, force=True)
        print("files now:", sorted(p.name for p in docs.iterdir()))

        show("stats")
        s = v.stats()
        print("snapshots:", s["snapshots"])
        print("blobs:    ", s["blobs"])
        print("store:    ", human_size(s["store_bytes"]))
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
