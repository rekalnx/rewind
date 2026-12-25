# rewind

**Local time travel for your files.** Version any folder, without knowing git.

Git is the best change-tracker ever built, but it lives behind a terminal and a
wall of jargon. So most people never use it, and then lose work: a document
overwritten, a config broken, a folder deleted with no way back. `rewind` puts
the same idea where everyone can reach it. Point it at any folder, and from then
on you can go back to how that folder looked an hour ago, yesterday, or last
month.

No cloud. No account. No subscription. Pure Python standard library, one command.

```
pip install git+https://github.com/rekalnx/rewind
```

Or run it straight from a checkout with no install at all:

```
python -m rewind init
```

## The thirty-second tour

```console
$ rewind init                 # turn the current folder into a vault
Initialised a rewind vault in /home/you/notes
Next: `rewind save` to take the first snapshot.

$ rewind save                 # remember how things look right now
snapshot 20260923T082411-7fddec  manual  (2 files, 22 B)

$ ... you edit, rename, delete files ...

$ rewind status               # what changed since then
Changed since the last snapshot (3):
  + notes/new.txt
  ~ notes/hello.txt
  - notes/draft.txt

$ rewind restore 2h           # put it back the way it was two hours ago
Restored 2 file(s) from 20260923T082411-7fddec into /home/you/notes
  notes/draft.txt
  notes/hello.txt
Removed 1 file(s) that were not in that snapshot
  notes/new.txt
Tip: overwritten files were kept as *.rewind-bak*.
To undo: rewind restore 20260923T102655-1c9e04
```

That is the whole idea. `save` takes a picture, `restore` goes back to one.

## Commands

| Command | What it does |
|---|---|
| `rewind init [dir]` | Turn a directory into a vault (defaults to `.`) |
| `rewind save [note]` | Snapshot the current state |
| `rewind status` | Show what changed since the last snapshot |
| `rewind log` | List every snapshot, newest last |
| `rewind diff [a] [b]` | Compare two snapshots, or a snapshot and the working tree |
| `rewind show <ref> <file>` | Print a file exactly as it was in a snapshot |
| `rewind catdiff <a> <b> <file>` | Unified diff of one file across two snapshots |
| `rewind restore <ref>` | Bring files back from a snapshot |
| `rewind watch` | Snapshot automatically on an interval |
| `rewind stats` | Show vault size and history |
| `rewind gc` | Delete blobs no longer referenced by any snapshot |
| `rewind exclude <pattern>` | Add a pattern to ignore |

Any command accepts `-C DIR` to act on another directory.

### Going back to a moment in time

`restore` takes a snapshot id, or a time written the way you would say it:

```console
$ rewind restore 30m          # half an hour ago
$ rewind restore yesterday    # start of yesterday
$ rewind restore 2026-01-02   # start of that day
$ rewind restore "3 days"     # quotes, because of the space
```

A full restore also removes files that were not in that snapshot. The folder is
saved as a snapshot first, so you can undo it, new files and unsaved edits
included: the last line of the output is the command to run. If something in the
way cannot be saved, nothing is restored. If a file cannot be changed, for
example in a read-only folder, the rest is restored and that file is named.

Links and excluded files are left alone. `rewind` does not version links: a
snapshot keeps the contents of the file a link points to.

If you would rather not touch the working tree, restore somewhere else and look
first:

```console
$ rewind restore 2h --into /tmp/look
$ rewind restore 2h --file notes/hello.txt   # just one file
```

Files of the same name in the `--into` folder are replaced without a copy.

When `rewind` overwrites a file in your folder it also keeps the old copy next to
it as `name.rewind-bak`. Use `--force` to skip those copies. With `--file`, that
copy is the only one, because no snapshot is taken first; if it cannot be made,
the file is not overwritten.

### Automatic snapshots

```console
$ rewind watch --every 300
Watching /home/you/notes - a snapshot every 300s. Ctrl-C to stop.
[08:30:00] no change
[08:35:00] saved 20260923T083500-a1b2c3 (3 changed)
```

Run it under `systemd`, `launchd`, `cron` or `nohup` and the folder keeps its
own history with no further thought.

## How it works

Three small ideas, nothing more:

1. **Content addressing.** Every file's contents are stored once, named by the
   SHA-256 of the bytes. Save the same file in a hundred snapshots and it is
   written to disk once.
2. **Snapshots are manifests.** A snapshot is a small JSON file mapping each
   path to the digest of its contents, plus size, mtime and permissions. Taking
   a snapshot does not copy the tree, so it is fast.
3. **The store is just a folder.** `.rewind/objects` holds the blobs,
   `.rewind/snapshots` holds the manifests, `.rewind/timeline.jsonl` is the
   history. All plain files. Nothing is hidden in a database, and you can read
   every one of them.

Because only changed files are written, history stays cheap. A test that edited
50 documents and snapshotted 100 times finished in 0.23s and used **93% less
space than keeping 100 full copies**:

```
snapshots: 101
100 rounds of edits + snapshots: 0.23s (2.3 ms/snapshot)
store size after 101 snapshots: 0.72 MB
naive full-copy cost (101 copies): 10.6 MB
saved vs naive full copies: 93.2%
```

### Layout of a vault

```
your-folder/
  .rewind/
    config.json         settings, including exclude patterns
    timeline.jsonl      one line per snapshot
    snapshots/          one JSON manifest per snapshot
    objects/ab/cdef...  file contents, named by their hash
  your files...
```

Delete `.rewind` and the folder is exactly as it was before. Nothing else
changes, nothing is registered anywhere.

## Library use

`rewind` is a normal Python package, not only a command.

```python
from rewind import Vault

v = Vault.init("notes")          # or Vault.open("notes") for an existing vault
v.snapshot("before refactor")

v.status()                        # what changed since the last snapshot
old = v.content_at("20260923T082411-7fddec", "notes/hello.txt")
v.restore("20260923T082411-7fddec", path="notes/hello.txt")

for snap in v.list():
    print(snap["id"], snap["label"], snap["files"], "files")
```

## What it is not

- **Not a git replacement for code.** No branches, merges or remotes. For source
  code, use git; it is superb at that.
- **Not cloud backup.** It protects against mistakes and overwrites, not against
  a dead disk. Keep a real backup for that, then let `rewind` handle the daily
  "oops".
- **Not encrypted.** Contents sit in `.rewind/objects` as they are. For secrets,
  use something built for secrets.

## Requirements

Python 3.8 or newer. No third-party packages.

## Tests

```console
$ python tests/test_rewind.py
Ran 81 tests in 0.650s
OK
```

## License

MIT. See [LICENSE](LICENSE).
