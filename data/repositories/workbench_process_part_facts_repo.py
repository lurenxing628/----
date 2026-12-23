"""Complete selected-template facts, captured together before a batch change."""

import json

from .base_repo import BaseRepository
from .sqlite_rows import raw_table_select_sql

_IDENTITY_KEYS = ("ref", "kind", "entity_key", "revision", "active", "created_at_utc")
_PART_KEYS = (
    "part_no",
    "part_name",
    "route_raw",
    "route_parsed",
    "remark",
    "route_confirmed_at",
    "source_confirmed_at",
    "hours_confirmed_at",
    "created_at",
    "updated_at",
)


class WorkbenchProcessPartFactsRepository(BaseRepository):
    def capture(self, refs):
        rows = self.fetchall(
            "SELECT r.*, p.* "
            "FROM json_each(?) AS j "
            "CROSS JOIN WorkbenchEntityRefs AS r ON r.ref = j.value AND r.kind = 'part' AND r.active = 1 "
            "JOIN Parts AS p ON p.part_no = r.entity_key",
            (json.dumps(list(refs)),),
        )
        snapshots = {}
        by_ref = {}
        for row in rows:
            identity = {key: row[key] for key in _IDENTITY_KEYS}
            part = {key: row[key] for key in _PART_KEYS}
            entry = {
                "identity": identity,
                "part": part,
                "operations": [],
                "groups": [],
                "batches": [],
            }
            snapshots[part["part_no"]] = entry
            by_ref[row["ref"]] = entry
        if not snapshots:
            return by_ref
        encoded_codes = json.dumps(list(snapshots))
        for field, table, order in (
            ("operations", "PartOperations", "id"),
            ("groups", "ExternalGroups", "group_id"),
            ("batches", "Batches", "batch_id"),
        ):
            for row in self.fetchall(
                raw_table_select_sql(table) + " WHERE part_no IN (SELECT value FROM json_each(?)) ORDER BY " + order,
                (encoded_codes,),
            ):
                snapshots[row["part_no"]][field].append(row)
        return by_ref
