"""Command line interface for rewind.

Designed so that the common actions need no flags: `rewind save` snapshots the
current directory, `rewind log` shows its history, `rewind restore 2h` puts it
back the way it was two hours ago.
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime

from . import __version__
from .diff import unified_text_diff
from .errors import NotAVault, RestoreIncomplete, RewindError, SnapshotNotFound
from .util import human_age, human_size, parse_when
from .vault import Vault

_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_RED = "\033[31m"
_DIM = "\033[2m"
_BOLD = "\033[1m"
_RESET = "\033[0m"


def _supports_color() -> bool:
    return sys.stdout.isatty()


def _c(text: str, color: str) -> str:
    if not _supports_color():
        return text
    return color + text + _RESET


def _print_names(paths) -> None:
    for p in paths[:20]:
        print("  " + p)
    if len(paths) > 20:
        print(_DIM + "  ... and {} more".format(len(paths) - 20) + _RESET)


def _command(args, *words) -> str:
    """A rewind command line for the same vault, ready to paste."""
    where = ["-C", args.path] if getattr(args, "path", None) else []
    words = ["rewind", *where, *words]
    if os.name == "nt":
        return subprocess.list2cmdline(words)
    return " ".join(shlex.quote(w) for w in words)


def _open_vault(args) -> Vault:
    where = args.path or "."
    if not os.path.isdir(where):
        raise NotAVault("no such directory: " + where)
    try:
        return Vault.open(where)
    except NotAVault:
        # "rewind -C DIR init" used to initialise another folder, so DIR can have
        # a history but no config. Adding the config makes it a normal vault.
        if Vault(where).list():
            return Vault.init(where)
        raise


def _print_changes(changes) -> None:
    for p in changes.added:
        print("  " + _c("+", _GREEN) + " " + p)
    for p in changes.modified:
        print("  " + _c("~", _YELLOW) + " " + p)
    for p in changes.removed:
        print("  " + _c("-", _RED) + " " + p)


# -- commands -------------------------------------------------------------
def cmd_init(args) -> int:
    try:
        v = Vault.init(os.path.join(args.path or ".", args.dir), excludes=None)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    print(_c("Initialised a rewind vault in", _GREEN) + " " + str(v.root))
    print(_DIM + "Next: `rewind save` to take the first snapshot." + _RESET)
    return 0


def cmd_save(args) -> int:
    try:
        v = _open_vault(args)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    label = args.label or "manual"
    snap = v.snapshot(label=label)
    st = snap.stats
    print("{} {}  {}  ({} files, {})".format(
        _c("snapshot", _GREEN), snap.id, label,
        len(snap.files), human_size(snap.total_bytes())))
    if st.get("stored"):
        print(_DIM + "  {} stored, {} unchanged".format(
            st.get("stored", 0), st.get("reused", 0)) + _RESET)
    return 0


def cmd_status(args) -> int:
    try:
        v = _open_vault(args)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    last = v.latest()
    if last is None:
        print("No snapshots yet. Run `rewind save` to take the first one.")
        return 0
    changes = v.status()
    print(_DIM + "Vault: {}  (last snapshot {} - {})".format(
        v.root, last.id, human_age(last.time)) + _RESET)
    if changes.is_empty():
        print(_c("Clean.", _GREEN) + " Nothing changed since the last snapshot.")
        return 0
    print("Changed since the last snapshot ({}):".format(changes.total()))
    _print_changes(changes)
    return 0


def cmd_log(args) -> int:
    try:
        v = _open_vault(args)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    snaps = v.list()
    if not snaps:
        print("No snapshots yet.")
        return 0
    rows = snaps[-args.limit:] if args.limit else snaps
    for s in rows:
        print("{}  {}  {:>4} files  {:>9}  {}".format(
            _c(s["id"], _BOLD), human_age(s["time"]).ljust(16),
            s["files"], human_size(s["bytes"]), _DIM + s["label"] + _RESET))
    return 0


def cmd_diff(args) -> int:
    try:
        v = _open_vault(args)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    from .diff import diff_worktree
    if args.a and args.b:
        a, b = _find(v, args.a), _find(v, args.b)
        changes = v.changes_between(a, b)
        header = "{} -> {}".format(a, b)
    elif args.a:
        snap = v.resolve(_find(v, args.a))
        changes = diff_worktree(snap, v.root, v.excludes())
        header = "{} -> working tree".format(snap.id)
    else:
        last = v.latest()
        if last is None:
            print("No snapshots yet.")
            return 0
        changes = diff_worktree(last, v.root, v.excludes())
        header = "{} -> working tree".format(last.id)
    print(header)
    if changes.is_empty():
        print(_DIM + "  (no differences)" + _RESET)
        return 0
    _print_changes(changes)
    return 0


def cmd_show(args) -> int:
    try:
        v = _open_vault(args)
        data = v.content_at(_find(v, args.ref), args.file)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    if hasattr(sys.stdout, "buffer"):
        # Unchanged, so that `rewind show ... > copy` gives the same file.
        sys.stdout.flush()
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(data.decode("utf-8", errors="replace"))
    if data and not data.endswith(b"\n") and sys.stdout.isatty():
        sys.stdout.write("\n")
    return 0


def cmd_catdiff(args) -> int:
    """Show a unified diff of one file between two snapshots."""
    try:
        v = _open_vault(args)
        a, b = _find(v, args.a), _find(v, args.b)
        old = v.content_at(a, args.file).decode("utf-8", errors="replace")
        new = v.content_at(b, args.file).decode("utf-8", errors="replace")
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    lines = unified_text_diff(old, new, old_label=a, new_label=b)
    if not lines:
        print(_DIM + "(no textual change)" + _RESET)
        return 0
    for line in lines:
        sys.stdout.write(line if line.endswith("\n") else line + "\n")
    return 0


def cmd_restore(args) -> int:
    try:
        v = _open_vault(args)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1

    ref = args.ref
    if ref is None:
        print(_c("error: ", _RED) + "a snapshot id or time is required "
              "(e.g. `rewind restore 2h`)", file=sys.stderr)
        return 1
    try:
        ref = _find(v, ref)
        written = v.restore(ref, path=args.file, into=args.into,
                            force=args.force)
    except RestoreIncomplete as e:
        written = e.result
    except KeyboardInterrupt:
        if v.saved_before_restore:
            print("\nStopped halfway. To undo: " + _command(
                args, "restore", v.saved_before_restore), file=sys.stderr)
        raise
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    where = args.into or str(v.root)
    print("{} {} file(s) from {} into {}".format(
        _c("Restored", _GREEN), len(written), ref, where))
    _print_names(written)
    if written.removed:
        print("{} {} file(s) that were not in that snapshot".format(
            _c("Removed", _RED), len(written.removed)))
        _print_names(written.removed)
    if written.left_alone:
        print("{} {} link(s) or excluded file(s)".format(
            _c("Left alone", _YELLOW), len(written.left_alone)))
        _print_names(written.left_alone)
    if written.failed:
        print("{} {} file(s)".format(
            _c("Could not change", _RED), len(written.failed)))
        _print_names(["{} ({})".format(*f) for f in written.failed])
    if written.copies:
        print(_DIM + "Tip: overwritten files were kept as *.rewind-bak*." + _RESET)
    if written.saved_as:
        print("To undo: " + _command(args, "restore", written.saved_as))
    return 1 if written.failed else 0


def cmd_watch(args) -> int:
    """Snapshot on a fixed interval until interrupted."""
    try:
        v = _open_vault(args)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    every = max(5, int(args.every))
    print(_c("Watching", _GREEN) + " {} - a snapshot every {}s. Ctrl-C to stop."
          .format(v.root, every))
    try:
        while True:
            try:
                _watch_once(v)
            except (OSError, RewindError) as e:
                # One file that cannot be read must not end the history.
                print("[{}] {}{}".format(_stamp(), _c("not saved: ", _RED), e),
                      file=sys.stderr)
            time.sleep(every)
    except KeyboardInterrupt:
        print("\n" + _DIM + "Stopped." + _RESET)
        return 0


def _watch_once(v: Vault) -> None:
    if not v.exists:
        raise NotAVault("the vault is gone: {}".format(v.root))
    first = v.latest() is None
    changes = v.status()
    if changes.is_empty() and not first:
        print(_DIM + "[{}] no change".format(_stamp()) + _RESET)
        return
    snap = v.snapshot(label="auto")
    print("[{}] {} {} ({})".format(
        _stamp(), _c("saved", _GREEN), snap.id,
        "first snapshot, {} files".format(len(snap.files)) if first
        else "{} changed".format(changes.total())))


def cmd_gc(args) -> int:
    try:
        v = _open_vault(args)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    res = v.gc()
    print("Removed {} unreferenced blob(s), freed {}.".format(
        res["removed"], human_size(res["freed"])))
    return 0


def cmd_stats(args) -> int:
    try:
        v = _open_vault(args)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    s = v.stats()
    print("vault:     " + str(v.root))
    print("snapshots: " + str(s["snapshots"]))
    print("blobs:     " + str(s["blobs"]))
    print("store:     " + human_size(s["store_bytes"]))
    if s["first"]:
        print("first:     {} ({})".format(s["first"]["id"],
                                          human_age(s["first"]["time"])))
    if s["latest"]:
        print("latest:    {} ({})".format(s["latest"]["id"],
                                          human_age(s["latest"]["time"])))
    return 0


def cmd_exclude(args) -> int:
    try:
        v = _open_vault(args)
    except RewindError as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1
    v.add_exclude(args.pattern)
    print("Added exclude pattern: " + args.pattern)
    return 0


def cmd_version(args) -> int:
    print("rewind " + __version__)
    return 0


# -- helpers --------------------------------------------------------------
def _find(v: Vault, ref: str) -> str:
    """The id of a snapshot, from an id, the start of one, or a time."""
    try:
        return v.resolve(ref).id
    except SnapshotNotFound as e:
        if "ambiguous" in str(e):
            raise
        try:
            when = parse_when(ref)
        except ValueError:
            raise SnapshotNotFound("not a snapshot id or a time: " + ref) from None
    snap = v.timeline.at(when)
    if snap is None:
        raise SnapshotNotFound("no snapshot at or before " + ref)
    return snap.id


def _stamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


# -- parser ---------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rewind",
        description="Local time travel for your files. Version any folder "
                    "without knowing git.",
    )
    p.add_argument("--version", action="version", version="rewind " + __version__)
    p.add_argument("-C", "--path", default=None,
                   help="operate on this directory instead of the current one")
    sub = p.add_subparsers(dest="command")

    sp = sub.add_parser("init", help="turn a directory into a rewind vault")
    sp.add_argument("dir", nargs="?", default=".", help="directory to initialise")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("save", aliases=["snapshot", "commit"],
                        help="take a snapshot of the current state")
    sp.add_argument("label", nargs="?", default="", help="a short note for this snapshot")
    sp.set_defaults(func=cmd_save)

    sp = sub.add_parser("status", help="show what changed since the last snapshot")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("log", aliases=["history"], help="list snapshots")
    sp.add_argument("-n", "--limit", type=int, default=20, help="how many to show")
    sp.set_defaults(func=cmd_log)

    sp = sub.add_parser("diff", help="compare snapshots or the working tree")
    sp.add_argument("a", nargs="?", help="snapshot id or time")
    sp.add_argument("b", nargs="?", help="second snapshot id or time")
    sp.set_defaults(func=cmd_diff)

    sp = sub.add_parser("show", aliases=["cat"],
                        help="print a file as it was in a snapshot")
    sp.add_argument("ref", help="snapshot id or time")
    sp.add_argument("file", help="path inside the vault")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("catdiff", help="unified diff of one file across two snapshots")
    sp.add_argument("a", help="snapshot id or time")
    sp.add_argument("b", help="second snapshot id or time")
    sp.add_argument("file")
    sp.set_defaults(func=cmd_catdiff)

    sp = sub.add_parser("restore", aliases=["back", "revert"],
                        help="bring files back from a snapshot")
    sp.add_argument("ref", nargs="?", default=None,
                    help="snapshot id or a time like '2h', 'yesterday', '2026-01-01'")
    sp.add_argument("--file", default=None, help="restore only this path")
    sp.add_argument("--into", default=None, help="write into this directory instead")
    sp.add_argument("--force", action="store_true",
                    help="overwrite without keeping a .rewind-bak copy")
    sp.set_defaults(func=cmd_restore)

    sp = sub.add_parser("watch", help="snapshot automatically on an interval")
    sp.add_argument("--every", type=int, default=300, help="seconds between snapshots")
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("gc", help="delete blobs no longer referenced")
    sp.set_defaults(func=cmd_gc)

    sp = sub.add_parser("stats", help="show vault statistics")
    sp.set_defaults(func=cmd_stats)

    sp = sub.add_parser("exclude", help="add a pattern to ignore")
    sp.add_argument("pattern")
    sp.set_defaults(func=cmd_exclude)

    sp = sub.add_parser("version", help="print the version")
    sp.set_defaults(func=cmd_version)

    return p


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        # A file name can hold bytes that cannot be printed as they are.
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("", file=sys.stderr)
        return 130
    except (RewindError, OSError) as e:
        print(_c("error: ", _RED) + str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
