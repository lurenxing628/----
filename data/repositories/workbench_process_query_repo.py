"""Batch-read original templates and paginated part lists, never allocating identity on GET."""

from __future__ import annotations

import json
from typing import Any, Collection, Dict, List, Sequence, Tuple

from core.models.workbench_process_table_query import PROCESS_STAGES

from .base_repo import BaseRepository

# Part rows carry the part's own process facts and identity alone: how many batches use a part is shown apart
# (``batch_counts``), so a ticket that binds these rows never goes stale because a batch was created.
_PART_SELECT = """SELECT p.*, r.ref, r.revision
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
_SHARED_IDENTITY_SELECT = "SELECT ref,kind,entity_key,revision,active FROM WorkbenchEntityRefs WHERE active=1 AND "

# The reference catalogs only outsourced work reads: who can take which op type, and how its segments merge.
_OUTSOURCING_CATALOGS = (
    "Suppliers",
    "WorkbenchSupplierOpTypes",
    "WorkbenchOpTypePolicies",
)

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


def _op_count_sql(include_op_count: bool) -> str:
    return (
        ", (SELECT COUNT(*) FROM PartOperations o WHERE o.part_no = p.part_no AND o.status = 'active') AS op_count"
        if include_op_count
        else ""
    )


def _order_terms(ordering) -> List[str]:
    terms = [f"{_SORT_SQL_MAP[item['field']]} {'DESC' if item['direction'] == 'desc' else 'ASC'}" for item in ordering]
    if not any(item["field"] == "business_code" for item in ordering):
        terms.append("aps_text_sort_key(f.part_no) ASC")
    terms.append("f.ref ASC")
    return terms


class WorkbenchProcessQueryRepository(BaseRepository):
    def page_parts(self, query) -> Tuple[Dict[str, int], List[Dict[str, Any]]]:
        """SQLite B-Tree / index-backed pagination for process part list."""
        where_sql, filter_params = _part_where(query)
        ordering = query.ordering()
        need_op_sort = any(item["field"] == "operation_count" for item in ordering)
        cte = f"""WITH filtered AS (
            SELECT p.*, r.ref, r.revision, {_STAGE_IDX_SQL} AS stage_idx{_op_count_sql(need_op_sort)}
            FROM Parts p
            CROSS JOIN WorkbenchEntityRefs r
              ON r.kind='part' AND r.entity_key=p.part_no AND r.active=1
            {where_sql}
        )"""
        counts_row = self.fetchall(
            cte
            + """
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(stage_idx = 0), 0) AS route,
                   COALESCE(SUM(stage_idx = 1), 0) AS source,
                   COALESCE(SUM(stage_idx = 2), 0) AS hours,
                   COALESCE(SUM(stage_idx = 3), 0) AS ready
            FROM filtered""",
            tuple(filter_params),
        )[0]
        total = counts_row["total"]
        counts: Dict[str, int] = {stage: counts_row[stage] for stage in PROCESS_STAGES}
        counts["total"] = total
        offset = (query.number - 1) * query.size
        if total == 0 or offset >= total:
            return counts, []
        page_rows = self.fetchall(
            cte + f" SELECT * FROM filtered f ORDER BY {', '.join(_order_terms(ordering))} LIMIT ? OFFSET ?",
            (*filter_params, query.size, offset),
        )
        return counts, page_rows

    def part_table_summaries(self, query) -> List[Dict[str, Any]]:
        """The part rows matching ``query``'s search and stage, for column filters, facets and filtered exports."""
        where_sql, params = _part_where(query)
        return self.fetchall(
            f"""SELECT p.*, r.ref, r.revision
                FROM Parts p
                CROSS JOIN WorkbenchEntityRefs r
                  ON r.kind='part' AND r.entity_key=p.part_no AND r.active=1
                {where_sql}""",
            tuple(params),
        )

    def batch_counts(self, part_nos: Sequence[str]) -> Dict[str, int]:
        """How many batches use each of ``part_nos``; a part no batch uses has no key."""
        if not part_nos:
            return {}
        return {
            row["part_no"]: row["batch_count"]
            for row in self.fetchall(
                """SELECT part_no, COUNT(*) AS batch_count FROM Batches
                   WHERE part_no IN (SELECT value FROM json_each(?)) GROUP BY part_no""",
                (json.dumps(list(part_nos)),),
            )
        }

    def active_operation_choices(self, part_nos: Sequence[str]) -> List[Dict[str, Any]]:
        """The op type, source and supplier of each active operation of ``part_nos``, which a list row counts."""
        return self.fetchall(
            """SELECT part_no, op_type_id, source, supplier_id FROM PartOperations
               WHERE status = 'active' AND part_no IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(part_nos)),),
        )

    def part_codes_with_unbound_ops(self, part_nos: Sequence[str]) -> List[str]:
        """The subset of ``part_nos`` that currently have at least one active operation with ``op_type_id IS NULL``."""
        if not part_nos:
            return []
        rows = self.fetchall(
            """SELECT DISTINCT part_no FROM PartOperations
               WHERE status = 'active' AND op_type_id IS NULL
                 AND part_no IN (SELECT value FROM json_each(?))
               ORDER BY part_no""",
            (json.dumps(list(part_nos)),),
        )
        return [row["part_no"] for row in rows]

    def part_codes(self, query) -> List[str]:
        """Lightweight active part_no list for toolbar-scoped facets and bulk matching without batch/operation joins."""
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

    def part_identity_rows(self, query, *, include_op_count: bool) -> List[Dict[str, Any]]:
        """Lightweight identity rows for column-filtered code selection and exports without batch or outsourcing joins."""
        where_sql, params = _part_where(query)
        return self.fetchall(
            f"""SELECT p.part_no, p.part_name, r.ref, {_STAGE_IDX_SQL} AS stage_idx{_op_count_sql(include_op_count)}
                FROM Parts p
                CROSS JOIN WorkbenchEntityRefs r
                  ON r.kind='part' AND r.entity_key=p.part_no AND r.active=1
                {where_sql}""",
            tuple(params),
        )

    def ordered_part_identities(self, query) -> List[Dict[str, Any]]:
        """Ordered ``(part_no, ref)`` rows matching ``query``'s toolbar filters in SQL, loading ``op_count`` only when sorted by it."""
        where_sql, params = _part_where(query)
        ordering = query.ordering()
        need_op_sort = any(item["field"] == "operation_count" for item in ordering)
        cte = f"""WITH filtered AS (
            SELECT p.part_no, p.part_name, r.ref, {_STAGE_IDX_SQL} AS stage_idx{_op_count_sql(need_op_sort)}
            FROM Parts p
            CROSS JOIN WorkbenchEntityRefs r
              ON r.kind='part' AND r.entity_key=p.part_no AND r.active=1
            {where_sql}
        )"""
        return self.fetchall(
            cte + f" SELECT f.part_no, f.ref FROM filtered f ORDER BY {', '.join(_order_terms(ordering))}",
            tuple(params),
        )

    def parts(self):
        return self.fetchall(_PART_SELECT + "ORDER BY p.part_no")

    def operations(self):
        return self.fetchall(_OPERATION_SELECT + "ORDER BY o.part_no,o.seq,o.id")

    def groups(self):
        return self.fetchall(_GROUP_SELECT + "ORDER BY eg.part_no,eg.start_seq,eg.group_id")

    def part_closure(
        self, codes: Sequence[str]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Parts, operations and external groups of ``codes``; an absent code adds no row."""
        targets = (json.dumps(codes),)
        in_parts = "WHERE {0}.part_no IN (SELECT value FROM json_each(?)) "
        parts = self.fetchall(_PART_SELECT + in_parts.format("p") + "ORDER BY p.part_no", targets)
        operations = self.fetchall(_OPERATION_SELECT + in_parts.format("o") + "ORDER BY o.part_no,o.seq,o.id", targets)
        groups = self.fetchall(
            _GROUP_SELECT + in_parts.format("eg") + "ORDER BY eg.part_no,eg.start_seq,eg.group_id", targets
        )
        return parts, operations, groups

    def op_type_catalog(self):
        """The OpTypes rows, keyed like the other reference catalogs, and the active identity rows naming op types."""
        return (
            {"OpTypes": self.fetchall('SELECT * FROM "OpTypes" ORDER BY rowid')},
            self.fetchall(_SHARED_IDENTITY_SELECT + "kind='op_type' ORDER BY ref"),
        )

    def outsourcing_catalog(self):
        """The supplier and outsourcing-policy catalogs by table, and the active identity rows naming suppliers."""
        return (
            {table: self.fetchall('SELECT * FROM "' + table + '" ORDER BY rowid') for table in _OUTSOURCING_CATALOGS},
            self.fetchall(_SHARED_IDENTITY_SELECT + "kind='supplier' ORDER BY ref"),
        )

    def op_type_names_by_ids(self, op_type_ids: Collection[str]) -> Dict[str, str]:
        """Batch-read current effective op-type names for bound ``op_type_ids`` inside the caller's read snapshot."""
        if not op_type_ids:
            return {}
        return {
            row["op_type_id"]: row["name"]
            for row in self.fetchall(
                'SELECT op_type_id, name FROM "OpTypes" WHERE op_type_id IN (SELECT value FROM json_each(?))',
                (json.dumps(list(op_type_ids)),),
            )
        }

    def catalog_rows_by_ids(
        self, op_type_ids: Collection[str], supplier_ids: Collection[str]
    ) -> Dict[str, List[Dict[str, Any]]]:
        """The OpTypes rows of these op types and the Suppliers and WorkbenchSupplierOpTypes rows of these suppliers,
        by table; an absent code adds no row, and an empty collection reads none of its tables."""
        types_json = json.dumps(list(op_type_ids))
        suppliers_json = json.dumps(list(supplier_ids))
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
        for table in ("Suppliers", "WorkbenchSupplierOpTypes"):
            references[table] = (
                self.fetchall(
                    f'SELECT * FROM "{table}" WHERE supplier_id IN (SELECT value FROM json_each(?))',
                    (suppliers_json,),
                )
                if supplier_ids
                else []
            )
        return references
