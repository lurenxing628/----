"""SQL filtering before pagination; no implicit entity or relationship creation."""

import json
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.models.workbench_identity import WorkbenchEntityIdentity
from core.models.workbench_resource_status import PUBLIC_STATUS_VALUES, public_status_sql
from core.models.workbench_resource_table_query import SqlOrder

from .base_repo import BaseRepository
from .sql_ranks import order_by
from .workbench_resource_state_repo import RESOURCE_KEYS

_TABLES = {**RESOURCE_KEYS, "supplier": ("Suppliers", "supplier_id")}


def _public_status(kind):
    """The shared public-status rule over this scope's ``source`` and ``profile`` aliases."""
    reason = "source.inactive_reason" if kind == "supplier" else "profile.inactive_reason"
    return public_status_sql(kind, "source.status", reason)


def _choice_item(kind: str, row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ref": row["ref"],
        "business_code": row["business_code"],
        "label": row["label"],
        "status": None if kind == "op_type" else row["status"],
        "fields": {"category": row["category"]} if kind == "op_type" else {},
    }


class WorkbenchResourceQueryRepository(BaseRepository):
    """``order`` 参数都来自表格列定义（``facts.table_columns.sql_order``）：只有能在 SQL 里排的列才会到这里。"""

    @staticmethod
    def _order(query, order: SqlOrder, key):
        return order_by(order, query.direction, alias="source", status=_public_status(query.kind), code="source." + key)

    def toolbar_keys(self, query):
        """工具栏范围内的编号。"""
        key, source, where, params = self._scope(query)
        return [
            row["business_code"]
            for row in self.fetchall("SELECT source." + key + " AS business_code" + source + where, params)
        ]

    def toolbar_count(self, query) -> int:
        _key, source, where, params = self._scope(query)
        return int(self.fetchvalue("SELECT COUNT(*)" + source + where, params))

    def operator_authorization_count(self, query=None, *, codes: Optional[Sequence[str]] = None) -> int:
        if codes is not None:
            if not codes:
                return 0
            return int(
                self.fetchvalue(
                    "SELECT COUNT(*) FROM OperatorMachine WHERE operator_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(list(codes)),),
                )
            )
        if query is None:
            return int(self.fetchvalue("SELECT COUNT(*) FROM OperatorMachine"))
        key, source, where, params = self._scope(query)
        return int(
            self.fetchvalue(
                f"SELECT COUNT(*) FROM OperatorMachine WHERE operator_id IN (SELECT source.{key}{source}{where})",
                params,
            )
        )

    def _scope(self, query):
        table, key = _TABLES[query.kind]
        source = f" FROM {table} AS source"
        if query.kind == "operator":
            source += f" LEFT JOIN WorkbenchOperatorProfiles AS profile ON profile.{key}=source.{key}"
        conditions, params = [], []
        if query.query:
            needle = query.query.casefold()
            conditions.append(f"(instr(aps_casefold(source.{key}), ?) > 0 OR instr(aps_casefold(source.name), ?) > 0)")
            params.extend((needle, needle))
        if query.status is not None:
            conditions.append(_public_status(query.kind) + "=?")
            params.append(query.status)
        if query.category is not None:
            conditions.append(
                "(source.category=? OR source.category='both')" if query.kind == "op_type" else "source.category=?"
            )
            params.append(query.category)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        return key, source, where, params

    def status_counts(self, query) -> Dict[str, int]:
        """工具栏范围按对外状态计数：每种状态都有键，total 是各状态之和；
        设备另数实际绑定的设备组，人员另数技能登记条数。工种与格子索引路径均在内存聚合。"""
        key, source, where, params = self._scope(query)
        counts: Dict[str, int] = dict.fromkeys(PUBLIC_STATUS_VALUES[query.kind], 0)
        status_rows = self.fetchall(
            f"SELECT {_public_status(query.kind)} AS status_key, COUNT(*) AS cnt{source}{where} GROUP BY status_key",
            params,
        )
        for row in status_rows:
            counts[row["status_key"]] = row["cnt"]
        counts["total"] = sum(row["cnt"] for row in status_rows)
        if query.kind == "machine":
            counts["groups"] = self.fetchvalue(
                f"SELECT COUNT(DISTINCT gm.group_id) FROM WorkbenchMachineGroupMembers AS gm "
                f"WHERE gm.machine_id IN (SELECT source.{key}{source}{where})",
                params,
            )
        elif query.kind == "operator":
            counts["skills"] = self.fetchvalue(
                f"SELECT COUNT(*) FROM OperatorSkill AS sk "
                f"WHERE sk.operator_id IN (SELECT source.{key}{source}{where})",
                params,
            )
        return counts

    def _identity_query(self, query, order: Optional[SqlOrder] = None):
        key, source, where, params = self._scope(query)
        join = (
            " CROSS JOIN WorkbenchEntityRefs AS refs ON refs.kind=? AND refs.active=1 AND refs.entity_key=source." + key
        )
        order_sql = "" if order is None else " ORDER BY " + self._order(query, order, key)
        sql = "SELECT source." + key + " AS business_code, refs.ref, refs.revision" + source + join + where + order_sql
        return sql, [query.kind] + params

    def toolbar_identities(self, query, order: Optional[SqlOrder] = None):
        sql, params = self._identity_query(query, order)
        return self.fetchall(sql, params)

    def toolbar_records(self, query) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        key, source, where, params = self._scope(query)
        join = (
            " CROSS JOIN WorkbenchEntityRefs AS refs ON refs.kind=? AND refs.active=1 AND refs.entity_key=source." + key
        )
        joined = self.fetchall(
            "SELECT source.*, refs.ref AS _ref, refs.revision AS _revision" + source + join + where,
            [query.kind] + params,
        )
        records: List[Dict[str, Any]] = []
        identities: List[Dict[str, Any]] = []
        for row in joined:
            identities.append(
                {
                    "business_code": row[key],
                    "ref": row.pop("_ref"),
                    "revision": row.pop("_revision"),
                }
            )
            records.append(row)
        return records, identities

    def active_record_by_ref(self, kind: str, ref: str) -> Optional[Tuple[WorkbenchEntityIdentity, Dict[str, Any]]]:
        table, key = _TABLES[kind]
        row = self.fetchone(
            f"SELECT source.*, refs.ref AS _ref, refs.revision AS _revision "
            f"FROM WorkbenchEntityRefs AS refs "
            f"CROSS JOIN {table} AS source ON source.{key} = refs.entity_key "
            f"WHERE refs.ref = ? AND refs.kind = ? AND refs.active = 1",
            (ref, kind),
        )
        if row is None:
            return None
        ref_val = row.pop("_ref")
        revision = row.pop("_revision")
        return WorkbenchEntityIdentity(ref_val, kind, row[key], revision, True), row

    def page_rows(self, query, order: SqlOrder):
        sql, params = self._identity_query(query, order)
        return self.fetchall(
            sql + " LIMIT ? OFFSET ?",
            params + [query.size, (query.number - 1) * query.size],
        )

    def choice_rows(self, query, order: SqlOrder) -> List[Dict[str, Any]]:
        key, source, where, params = self._scope(query)
        join = (
            " CROSS JOIN WorkbenchEntityRefs AS refs ON refs.kind=? AND refs.active=1 AND refs.entity_key=source." + key
        )
        extra = "source.category AS category" if query.kind == "op_type" else f"{_public_status(query.kind)} AS status"
        order_sql = self._order(query, order, key)
        rows = self.fetchall(
            f"SELECT refs.ref, source.{key} AS business_code, source.name AS label, {extra}"
            f"{source}{join}{where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            [query.kind] + params + [query.size, (query.number - 1) * query.size],
        )
        return [_choice_item(query.kind, row) for row in rows]

    def choice_rows_by_refs(self, kind: str, refs: Sequence[str]) -> List[Dict[str, Any]]:
        table, key = _TABLES[kind]
        source = f" FROM WorkbenchEntityRefs AS refs CROSS JOIN {table} AS source ON source.{key} = refs.entity_key"
        if kind == "operator":
            source += f" LEFT JOIN WorkbenchOperatorProfiles AS profile ON profile.{key} = source.{key}"
        extra = "source.category AS category" if kind == "op_type" else f"{_public_status(kind)} AS status"
        rows = self.fetchall(
            f"SELECT refs.ref, source.{key} AS business_code, source.name AS label, {extra}"
            f"{source} WHERE refs.kind = ? AND refs.active = 1 AND refs.ref IN (SELECT value FROM json_each(?))",
            (kind, json.dumps(list(refs))),
        )
        return [_choice_item(kind, row) for row in rows]

    def summary(self):
        return {
            "part": self.fetchvalue("SELECT COUNT(*) FROM Parts"),
            "material": self.fetchvalue("SELECT COUNT(*) FROM Materials"),
        }
