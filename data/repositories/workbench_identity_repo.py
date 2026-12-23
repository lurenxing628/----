"""Read persisted identities only; GET requests never allocate or repair them."""

from __future__ import annotations

import json
from typing import Dict, Iterable, Optional

from core.models.workbench_identity import WorkbenchEntityIdentity

from .base_repo import BaseRepository


class WorkbenchIdentityRepository(BaseRepository):
    def get(self, ref: str) -> Optional[WorkbenchEntityIdentity]:
        row = self.fetchone(
            "SELECT ref, kind, entity_key, revision, active FROM WorkbenchEntityRefs WHERE ref = ?", (ref,)
        )
        return None if row is None else WorkbenchEntityIdentity.from_row(row)

    def active_map(self, kind: str, keys: Iterable[str]) -> Dict[str, WorkbenchEntityIdentity]:
        rows = self.fetchall(
            "SELECT ref, kind, entity_key, revision, active FROM WorkbenchEntityRefs WHERE kind = ? AND active = 1 AND entity_key IN (SELECT value FROM json_each(?)) ORDER BY entity_key, ref",
            (kind, json.dumps(list(keys))),
        )
        return {row["entity_key"]: WorkbenchEntityIdentity.from_row(row) for row in rows}

    def map_by_refs(self, refs: Iterable[str]) -> Dict[str, WorkbenchEntityIdentity]:
        rows = self.fetchall(
            "SELECT ref, kind, entity_key, revision, active FROM WorkbenchEntityRefs WHERE ref IN (SELECT value FROM json_each(?))",
            (json.dumps(list(refs)),),
        )
        return {row["ref"]: WorkbenchEntityIdentity.from_row(row) for row in rows}
