"""The append-only history of snapshots.

Manifests live as one JSON file per snapshot under ``.rewind/snapshots`` and a
compact line-per-snapshot index lives in ``.rewind/timeline.jsonl``. Keeping the
index separate makes listing the history fast even after thousands of
snapshots, and keeps every file human-readable.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .errors import SnapshotNotFound
from .snapshot import Snapshot


class Timeline:
    def __init__(self, root) -> None:
        self.root = Path(root)
        self.snap_dir = self.root / "snapshots"
        self.index_path = self.root / "timeline.jsonl"

    # -- writing ----------------------------------------------------------
    def add(self, snap: Snapshot) -> None:
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        manifest = self.snap_dir / (snap.id + ".json")
        tmp = self.snap_dir / (snap.id + ".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(snap.to_json(), fh, indent=1, sort_keys=True)
        os.replace(tmp, manifest)

        record = {
            "id": snap.id,
            "time": snap.time,
            "label": snap.label,
            "files": len(snap.files),
            "bytes": snap.total_bytes(),
        }
        with open(self.index_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    # -- reading ----------------------------------------------------------
    def summaries(self) -> List[dict]:
        """Every snapshot as a lightweight dict, oldest first."""
        out: List[dict] = []
        if not self.index_path.is_file():
            return out
        with open(self.index_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
        return out

    def ids(self) -> List[str]:
        return [s["id"] for s in self.summaries()]

    def get(self, ref: str) -> Snapshot:
        """Load a snapshot by exact id or unique id prefix."""
        ref = (ref or "").strip()
        manifest = self.snap_dir / (ref + ".json")
        if not manifest.is_file():
            matches = [i for i in self.ids() if i.startswith(ref)]
            if len(matches) == 1:
                ref = matches[0]
                manifest = self.snap_dir / (ref + ".json")
            elif len(matches) > 1:
                raise SnapshotNotFound("ambiguous snapshot id: " + ref)
            else:
                raise SnapshotNotFound(ref)
        with open(manifest, "r", encoding="utf-8") as fh:
            return Snapshot.from_json(json.load(fh))

    def latest(self) -> Optional[Snapshot]:
        ids = self.ids()
        return self.get(ids[-1]) if ids else None

    def at(self, when: datetime) -> Optional[Snapshot]:
        """The latest snapshot taken at or before ``when``, or None."""
        best_id = None
        best_time = None
        for s in self.summaries():
            try:
                t = datetime.fromisoformat(s["time"])
            except ValueError:
                continue
            if t <= when and (best_time is None or t >= best_time):
                best_time = t
                best_id = s["id"]
        return self.get(best_id) if best_id else None

    def count(self) -> int:
        return len(self.ids())
