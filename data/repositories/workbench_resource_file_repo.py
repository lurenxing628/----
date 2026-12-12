"""Read-only complete selection rows and identity histories for resource actions."""

import json

from .base_repo import BaseRepository
from .workbench_resource_state_repo import RESOURCE_KEYS

TABLES = dict(RESOURCE_KEYS, supplier=("Suppliers", "supplier_id"))


class WorkbenchResourceFileRepository(BaseRepository):
    def raw_many(self, kind, codes):
        table, key = TABLES[kind]
        if not codes:
            return {}
        rows = self.fetchall(
            f'SELECT * FROM "{table}" WHERE "{key}" IN (SELECT value FROM json_each(?))',
            (json.dumps(list(codes)),),
        )
        return {row[key]: row for row in rows}

    def identity_histories(self, kind, codes):
        result = {code: [] for code in codes}
        if not result:
            return result
        for row in self.fetchall(
            "SELECT entity_key,ref,revision,active FROM WorkbenchEntityRefs "
            "WHERE kind=? AND entity_key IN (SELECT value FROM json_each(?)) ORDER BY entity_key,ref",
            (kind, json.dumps(list(result))),
        ):
            code = row.pop("entity_key")
            result[code].append(row)
        return result
