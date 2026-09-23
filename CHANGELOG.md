# Changelog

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
