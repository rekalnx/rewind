# Changelog

## Unreleased

- `rewind restore` of a whole folder saves the folder as a snapshot first. Before
  this, files made after the snapshot were deleted without a copy. It changes
  nothing if something in the way cannot be saved.
- The restored folder is recorded as a snapshot too, so "the latest" is always
  the folder as you last left it.
- `rewind restore` lists the files it removed and prints the command to undo it,
  also when it is interrupted. Files that already match the snapshot are not
  written again.
- If some files cannot be changed, a full restore does the rest, names them and
  exits with status 1.
- `rewind restore --file` no longer overwrites a file when its safety copy fails.
- A full restore leaves links and excluded files alone, and no restore writes
  through a folder that is now a link.
- A full restore works when a file was replaced by a folder, or a folder by a
  file.
- The vault's own `.rewind` folder is never tracked. With your own list of exclude
  patterns it was, and a full restore then deleted the history.
- `today`, `yesterday` and clock times such as `14:00` are local time. They were
  read as UTC, so `restore` could pick the wrong snapshot.
- `show`, `diff` and `catdiff` accept times, as their help says. Months and years
  work, and a time that cannot be read gives an error instead of a crash.
- `rewind watch` takes the first snapshot itself; before, it reported "no change"
  forever in a new vault. It carries on when a file cannot be read.
- `rewind -C DIR init` initialises `DIR`, not the current folder. Other commands
  refuse a `-C` folder that is not a vault, where `save` used to report success.
- File names with a backslash work on Linux and macOS.
- `rewind show` prints the exact bytes of a file, so its output can be saved.
- `--into` no longer accepts the vault itself, which skipped every safety copy.

## 0.1.0

First release.

- `rewind init` turns any directory into a versioned vault.
- `rewind save` takes a snapshot; unchanged files are reused, not rewritten.
- Content-addressed blob store with deduplication and atomic writes.
- `rewind status`, `diff`, `log`, `show`, `catdiff` for inspecting history.
- `rewind restore` by id or by a time expression (`2h`, `yesterday`,
  `2026-01-02`), for the whole tree, a single path, or into another directory.
  Overwritten files are kept as `*.rewind-bak`.
- `rewind watch` snapshots automatically on an interval.
- `rewind stats` and `rewind gc` for size and cleanup.
- Pure Python standard library, Python 3.8+.
