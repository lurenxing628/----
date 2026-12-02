"""Batch-read original templates and paginated part lists, never allocating identity on GET."""

from __future__ import annotations

import json
from typing import Any, Collection, Dict, List, Sequence, Tuple

from core.models.workbench_process_query import PROCESS_STAGES

from .base_repo import BaseRepository

_PART_SELECT = """SELECT p.*, r.ref, r.revision,
    (SELECT COUNT(*) FROM Batches b WHERE b.part_no=p.part_no) AS batch_count
    FROM Parts p CROSS JOIN WorkbenchEntityRefs r
      ON r.kind='part' AND r.entity_key=p.part_no AND r.active=1 """

# Template rows read only the template tables and their own identities: the op types and suppliers they name are
# shared dictionaries, joined in memory by the reads that judge or display them, so a dictionary rename never
# changes a template row. ``ext_group_id`` is a foreign key into the operation's own part's groups, so the group's
# identity joins on it directly.
_OPERATION_SELECT = """SELECT o.*, r.ref, r.revision, gr.ref AS external_group_ref
    FROM PartOperations o CROSS JOIN WorkbenchEntityRefs r
      ON r.kind='template_operation' AND r.entity_key=CAST(o.id AS TEXT) AND r.active=1
    LEFT JOIN WorkbenchEntityRefs gr ON gr.kind='template_external_group' AND gr.entity_key=o.ext_group_id AND gr.active=1 """

_GROUP_SELECT = """SELECT eg.*, r.ref, r.revision FROM ExternalGroups eg
    CROSS JOIN WorkbenchEntityRefs r ON r.kind='template_external_group' AND r.entity_key=eg.group_id AND r.active=1 """

# The active identities of the shared dictionaries: a retired identity names no row a template read joins in.
_SHARED_IDENTITY_SELECT = ("SELECT ref,kind,entity_key,revision,active FROM WorkbenchEntityRefs "
                           "WHERE active=1 AND ")

# The reference catalogs only outsourced work reads: who can take which op type, and how its segments merge.
_OUTSOURCING_CATALOGS = ("Suppliers", "WorkbenchSupplierProfiles", "WorkbenchSupplierOpTypes", "WorkbenchOpTypePolicies")

_STAGE_IDX_SQL = """CASE
    WHEN p.hours_confirmed_at IS NOT NULL THEN 3
    WHEN p.source_confirmed_at IS NOT NULL THEN 2
    WHEN p.route_confirmed_at IS NOT NULL THEN 1
    ELSE 0
END"""

_SORT_SQL_MAP = {
    "business_code": "aps_text_sort_key(f.part_no)",
    "label": "aps_text_sort_key(f.part_name)",
    "operation_count": "f.op_count",
    "stage": "f.stage_idx",
}


def _part_where(query) -> Tuple[str, List[Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    needle = query.query.casefold()
    if needle:
        clauses.append(
            "(INSTR(aps_casefold(CAST(p.part_no AS TEXT)), ?) > 0 "
            "OR INSTR(aps_casefold(CAST(p.part_name AS TEXT)), ?) > 0 "
            "OR (p.route_raw IS NOT NULL AND INSTR(aps_casefold(CAST(p.route_raw AS TEXT)), ?) > 0))"
        )
        params.extend((needle, needle, needle))
    if query.stage is not None:
        clauses.append(f"({_STAGE_IDX_SQL}) = ?")
        params.append(PROCESS_STAGES.index(query.stage))
    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where_sql, params


class WorkbenchProcessQueryRepository(BaseRepository):
    def page_parts(self, query) -> Tuple[Dict[str, int], List[Dict[str, Any]]]:
        """SQLite B-Tree / index-backed pagination for process part list."""
        where_sql, filter_params = _part_where(query)
        ordering = query.ordering()
        need_op_sort = any(item["field"] == "operation_count" for item in ordering)
        op_sort_col = (
            ", (SELECT COUNT(*) FROM PartOperations o WHERE o.part_no = p.part_no AND o.status = 'active') AS op_count"
            if need_op_sort
            else ""
        )
        cte = f"""WITH filtered AS (
            SELECT p.*, r.ref, r.revision, {_STAGE_IDX_SQL} AS stage_idx{op_sort_col}
            FROM Parts p
            CROSS JOIN WorkbenchEntityRefs r
              ON r.kind='part' AND r.entity_key=p.part_no AND r.active=1
            {where_sql}
        )"""
        counts_row = self.fetchall(
            cte + """
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(stage_idx = 0), 0) AS route,
                   COALESCE(SUM(stage_idx = 1), 0) AS source,
                   COALESCE(SUM(stage_idx = 2), 0) AS hours,
                   COALESCE(SUM(stage_idx = 3), 0) AS ready
            FROM filtered""",
            tuple(filter_params),
        )[0]
        total = counts_row["total"]
        counts: Dict[str, int] = {
            stage: counts_row[stage] for stage in PROCESS_STAGES
        }
        counts["total"] = total
        offset = (query.number - 1) * query.size
        if total == 0 or offset >= total:
            return counts, []
        order_terms = [
            f"{_SORT_SQL_MAP[item['field']]} {'DESC' if item['direction'] == 'desc' else 'ASC'}"
            for item in ordering
        ]
        if not any(item["field"] == "business_code" for item in ordering):
            order_terms.append("aps_text_sort_key(f.part_no) ASC")
        order_terms.append("f.ref ASC")
        page_rows = self.fetchall(
            cte + f" SELECT * FROM filtered f ORDER BY {', '.join(order_terms)} LIMIT ? OFFSET ?",
            (*filter_params, query.size, offset),
        )
        self._attach_page_counts(page_rows)
        return counts, page_rows

    def _attach_page_counts(self, page_rows: List[Dict[str, Any]]) -> None:
        part_nos_json = json.dumps([row["part_no"] for row in page_rows])
        op_counts = {
            row["part_no"]: row
            for row in self.fetchall(
                """SELECT part_no,
                          COUNT(*) AS active_count,
                          COALESCE(SUM(source = 'internal'), 0) AS internal_count,
                          COALESCE(SUM(source = 'external'), 0) AS external_count
                   FROM PartOperations
                   WHERE status = 'active' AND part_no IN (SELECT value FROM json_each(?))
                   GROUP BY part_no""",
                (part_nos_json,),
            )
        }
        batch_counts = {
            row["part_no"]: row["batch_count"]
            for row in self.fetchall(
                """SELECT part_no, COUNT(*) AS batch_count
                   FROM Batches
                   WHERE part_no IN (SELECT value FROM json_each(?))
                   GROUP BY part_no""",
                (part_nos_json,),
            )
        }
        for row in page_rows:
            code = row["part_no"]
            op_stat = op_counts.get(code)
            row["active_count"] = op_stat["active_count"] if op_stat is not None else 0
            row["internal_count"] = op_stat["internal_count"] if op_stat is not None else 0
            row["external_count"] = op_stat["external_count"] if op_stat is not None else 0
            row["batch_count"] = batch_counts.get(code, 0)

    def part_table_summaries(self, query) -> List[Dict[str, Any]]:
        """Lightweight aggregated part rows for column_filters, facets and filtered exports."""
        where_sql, params = _part_where(query)
        return self.fetchall(
            f"""WITH matched AS (
                    SELECT p.*, r.ref, r.revision
                    FROM Parts p
                    CROSS JOIN WorkbenchEntityRefs r
                      ON r.kind='part' AND r.entity_key=p.part_no AND r.active=1
                    {where_sql}
                )
                SELECT m.*,
                       COALESCE(b.amount, 0) AS batch_count,
                       COALESCE(op.active_count, 0) AS active_count,
                       COALESCE(op.internal_count, 0) AS internal_count,
                       COALESCE(op.external_count, 0) AS external_count
                FROM matched m
                LEFT JOIN (
                    SELECT part_no, COUNT(*) AS amount
                    FROM Batches
                    WHERE part_no IN (SELECT part_no FROM matched)
                    GROUP BY part_no
                ) b ON b.part_no = m.part_no
                LEFT JOIN (
                    SELECT part_no,
                           COUNT(*) AS active_count,
                           COALESCE(SUM(source = 'internal'), 0) AS internal_count,
                           COALESCE(SUM(source = 'external'), 0) AS external_count
                    FROM PartOperations
                    WHERE status = 'active' AND part_no IN (SELECT part_no FROM matched)
                    GROUP BY part_no
                ) op ON op.part_no = m.part_no""",
            tuple(params),
        )

    def part_codes(self, query) -> List[str]:
        """Lightweight active part_no list for toolbar-scoped business_code facets without batch/operation joins."""
        where_sql, params = _part_where(query)
        rows = self.fetchall(
            f"""SELECT p.part_no
                FROM Parts p
                CROSS JOIN WorkbenchEntityRefs r
                  ON r.kind='part' AND r.entity_key=p.part_no AND r.active=1
                {where_sql}""",
            tuple(params),
        )
        return [row["part_no"] for row in rows]

    def parts(self):
        return self.fetchall(_PART_SELECT + "ORDER BY p.part_no")

    def operations(self):
        return self.fetchall(_OPERATION_SELECT + "ORDER BY o.part_no,o.seq,o.id")

    def groups(self):
        return self.fetchall(_GROUP_SELECT + "ORDER BY eg.part_no,eg.start_seq,eg.group_id")

    def part_closure(self, codes: Sequence[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Parts, operations and external groups of ``codes``; an absent code adds no row."""
        targets = (json.dumps(codes),)
        in_parts = "WHERE {0}.part_no IN (SELECT value FROM json_each(?)) "
        parts = self.fetchall(_PART_SELECT + in_parts.format("p") + "ORDER BY p.part_no", targets)
        operations = self.fetchall(_OPERATION_SELECT + in_parts.format("o") + "ORDER BY o.part_no,o.seq,o.id", targets)
        groups = self.fetchall(_GROUP_SELECT + in_parts.format("eg") + "ORDER BY eg.part_no,eg.start_seq,eg.group_id", targets)
        return parts, operations, groups

    def op_type_catalog(self):
        """The OpTypes rows, keyed like the other reference catalogs, and the active identity rows naming op types."""
        return ({"OpTypes": self.fetchall('SELECT * FROM "OpTypes" ORDER BY rowid')},
                self.fetchall(_SHARED_IDENTITY_SELECT + "kind='op_type' ORDER BY ref"))

    def outsourcing_catalog(self):
        """The supplier and outsourcing-policy catalogs by table, and the active identity rows naming suppliers."""
        return ({table: self.fetchall('SELECT * FROM "' + table + '" ORDER BY rowid') for table in _OUTSOURCING_CATALOGS},
                self.fetchall(_SHARED_IDENTITY_SELECT + "kind='supplier' ORDER BY ref"))

    def references_by_ids(self, op_type_ids: Collection[str], supplier_ids: Collection[str]):
        """The catalog rows of these op types and suppliers, keyed like ``catalog_references``, and the active
        identity rows naming them; an absent code adds no row."""
        types_json = json.dumps(list(op_type_ids)) if op_type_ids else "[]"
        suppliers_json = json.dumps(list(supplier_ids)) if supplier_ids else "[]"
        references: Dict[str, List[Dict[str, Any]]] = {
            "OpTypes": (
                self.fetchall(
                    'SELECT * FROM "OpTypes" WHERE op_type_id IN (SELECT value FROM json_each(?))',
                    (types_json,),
                )
                if op_type_ids
                else []
            )
        }
        for table in ("Suppliers", "WorkbenchSupplierProfiles", "WorkbenchSupplierOpTypes"):
            references[table] = (
                self.fetchall(
                    f'SELECT * FROM "{table}" WHERE supplier_id IN (SELECT value FROM json_each(?))',
                    (suppliers_json,),
                )
                if supplier_ids
                else []
            )
        if not op_type_ids and not supplier_ids:
            return references, []
        identities = self.fetchall(
            """WITH requested(kind, entity_key) AS (
                   SELECT 'op_type', value FROM json_each(?)
                   UNION ALL
                   SELECT 'supplier', value FROM json_each(?)
               )
               SELECT r.ref, r.kind, r.entity_key, r.revision, r.active
               FROM requested
               CROSS JOIN "WorkbenchEntityRefs" AS r INDEXED BY idx_workbench_refs_active_key
                 ON r.kind = requested.kind AND r.entity_key = requested.entity_key AND r.active = 1""",
            (types_json, suppliers_json),
        )
        return references, identities
