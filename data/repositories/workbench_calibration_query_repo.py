"""Bounded original template/instance reads. This repository cannot write lineage or rule on it."""

import json

from .base_repo import BaseRepository


def _template_where(*, part_no=None, source=None, search=""):
    clauses = ["o.status='active'"]
    params = []
    if part_no is not None:
        clauses.append("o.part_no=?")
        params.append(part_no)
    if source in ("internal", "external"):
        clauses.append("o.source=?")
        params.append(source)
    elif source == "unknown":
        clauses.append("o.source IS NULL")
    if search:
        clauses.append(
            "instr(aps_casefold("
            "o.part_no || ' ' || p.part_name || ' ' || o.op_type_name || ' ' || CAST(o.seq AS TEXT)"
            "), ?) > 0"
        )
        params.append(search.casefold())
    return " AND ".join(clauses), tuple(params)


class WorkbenchCalibrationQueryRepository(BaseRepository):
    def part_identity(self, part_ref):
        """Active part identity's stored entity key, or None when the ref is no longer live."""
        return self.fetchone(
            "SELECT entity_key FROM WorkbenchEntityRefs WHERE ref=? AND kind='part' AND active=1",
            (part_ref,),
        )

    def template_rows(self, part_no, limit, *, source=None, search=""):
        """Active templates matching pushed-down filters; reads at most limit+1 rows."""
        where_sql, params = _template_where(part_no=part_no, source=source, search=search)
        return self.fetchall(
            """SELECT o.*, r.ref AS operation_ref, r.revision, p.part_name,
                      pr.ref AS part_ref
               FROM PartOperations o
               CROSS JOIN Parts p ON p.part_no=o.part_no
               CROSS JOIN WorkbenchEntityRefs r ON r.kind='template_operation' AND r.active=1
                   AND r.entity_key=CAST(o.id AS TEXT)
               CROSS JOIN WorkbenchEntityRefs pr ON pr.kind='part' AND pr.active=1
                   AND pr.entity_key=o.part_no
               WHERE """
            + where_sql
            + " ORDER BY o.part_no,o.seq,o.id LIMIT ?",
            params + (limit + 1,),
        )

    def template_row(self, template_ref, *, part_no=None, source=None, search=""):
        """Point lookup for one active template by permanent ref with optional toolbar filters."""
        where_sql, params = _template_where(part_no=part_no, source=source, search=search)
        return self.fetchone(
            """SELECT o.*, r.ref AS operation_ref, r.revision, p.part_name,
                      pr.ref AS part_ref
               FROM WorkbenchEntityRefs r
               CROSS JOIN PartOperations o ON o.id=CAST(r.entity_key AS INTEGER)
               CROSS JOIN Parts p ON p.part_no=o.part_no
               CROSS JOIN WorkbenchEntityRefs pr ON pr.kind='part' AND pr.active=1
                   AND pr.entity_key=o.part_no
               WHERE r.ref=? AND r.kind='template_operation' AND r.active=1 AND """
            + where_sql,
            (template_ref,) + params,
        )

    def iter_candidate_instance_chunks(self, part_numbers, template_refs, *, chunk_size: int = 4000):
        """Stream same-part candidate narrow rows with non-correlated effective pause lookup, no 20001 cap."""
        # 没有模板就没有候选：下面的 lineage_ref IS NULL 分支本会放进同零件的未绑定实例。
        if not template_refs:
            return
        cur = self.execute(
            """SELECT bo.piece_id, bo.source,
                      b.part_no, b.quantity AS batch_quantity,
                      r.ref AS operation_ref,
                      lo.lineage_ref, lo.template_operation_ref, lo.template_revision,
                      lo.source_eligible, lo.instance_modified,
                      COALESCE(oes.active_report_count, 0) AS active_report_count,
                      COALESCE(oes.known_completed_quantity, 0) AS known_completed_quantity,
                      COALESCE(oes.unknown_quantity_count, 0) AS unknown_quantity_count,
                      COALESCE(oes.internal_complete_flag, 0) AS internal_complete_flag,
                      COALESCE(oes.external_complete_flag, 0) AS external_complete_flag,
                      COALESCE(oes.any_actual_end, 0) AS any_actual_end,
                      oes.max_actual_end,
                      oes.known_effective_hours_text,
                      COALESCE(oes.unknown_hour_count, 0) AS unknown_hour_count,
                      (r.ref IN (
                          SELECT p.operation_ref
                          FROM OperationExecutionPauses p
                          WHERE p.closed_kind IS NULL
                             OR p.closed_kind != 'cancelled'
                      )) AS has_effective_pause
               FROM Batches b
               CROSS JOIN BatchOperations bo ON bo.batch_id=b.batch_id
               CROSS JOIN WorkbenchPlanSourceRefs r ON r.active=1
                   AND r.source_key=CAST(bo.id AS TEXT)
               LEFT JOIN WorkbenchTemplateLineageOrigins lo ON lo.operation_ref=r.ref
               LEFT JOIN OperationExecutionStates oes ON oes.operation_ref=r.ref
               WHERE b.part_no IN (SELECT value FROM json_each(?))
                 AND (lo.lineage_ref IS NULL OR lo.template_operation_ref IN (SELECT value FROM json_each(?)))""",
            (json.dumps(part_numbers), json.dumps(template_refs)),
        )
        try:
            while True:
                chunk = cur.fetchmany(chunk_size)
                if not chunk:
                    break
                yield [dict(row) for row in chunk]
        finally:
            cur.close()

    def iter_template_candidate_chunks(self, part_no, template_ref, *, order_by: str = "bo_id", chunk_size: int = 4000):
        """Stream one template's linked and same-part unbound candidate narrow rows in deterministic order."""
        if order_by == "bo_id":
            order_sql = "ORDER BY bo.id"
        elif order_by == "ref":
            order_sql = "ORDER BY r.ref"
        else:
            raise ValueError("Unsupported candidate order: " + order_by)
        cur = self.execute(
            """SELECT bo.piece_id, bo.source,
                      b.part_no, b.quantity AS batch_quantity,
                      r.ref AS operation_ref,
                      lo.lineage_ref, lo.template_operation_ref, lo.template_revision,
                      lo.source_eligible, lo.instance_modified,
                      COALESCE(oes.active_report_count, 0) AS active_report_count,
                      COALESCE(oes.known_completed_quantity, 0) AS known_completed_quantity,
                      COALESCE(oes.unknown_quantity_count, 0) AS unknown_quantity_count,
                      COALESCE(oes.internal_complete_flag, 0) AS internal_complete_flag,
                      COALESCE(oes.external_complete_flag, 0) AS external_complete_flag,
                      COALESCE(oes.any_actual_end, 0) AS any_actual_end,
                      oes.max_actual_end,
                      oes.known_effective_hours_text,
                      COALESCE(oes.unknown_hour_count, 0) AS unknown_hour_count,
                      (r.ref IN (
                          SELECT p.operation_ref
                          FROM OperationExecutionPauses p
                          WHERE p.closed_kind IS NULL
                             OR p.closed_kind != 'cancelled'
                      )) AS has_effective_pause
               FROM Batches b
               CROSS JOIN BatchOperations bo ON bo.batch_id=b.batch_id
               CROSS JOIN WorkbenchPlanSourceRefs r ON r.active=1
                   AND r.source_key=CAST(bo.id AS TEXT)
               LEFT JOIN WorkbenchTemplateLineageOrigins lo ON lo.operation_ref=r.ref
               LEFT JOIN OperationExecutionStates oes ON oes.operation_ref=r.ref
               WHERE b.part_no=? AND (lo.template_operation_ref=? OR lo.lineage_ref IS NULL)
               """
            + order_sql,
            (part_no, template_ref),
        )
        try:
            while True:
                chunk = cur.fetchmany(chunk_size)
                if not chunk:
                    break
                yield [dict(row) for row in chunk]
        finally:
            cur.close()

    def template_candidate_rows_by_refs(self, part_no, template_ref, operation_refs):
        """Point lookup of full candidate rows for a bounded subset of refs belonging to template_ref or unbound."""
        if not operation_refs:
            return []
        return self.fetchall(
            """SELECT bo.*, b.quantity AS batch_quantity,
                      r.ref AS operation_ref, 1 AS identity_active,
                      lo.lineage_ref, lo.template_operation_ref, lo.template_revision,
                      lo.source_eligible, lo.instance_modified
               FROM WorkbenchPlanSourceRefs r
               CROSS JOIN BatchOperations bo ON bo.id=CAST(r.source_key AS INTEGER)
               CROSS JOIN Batches b ON b.batch_id=bo.batch_id
               LEFT JOIN WorkbenchTemplateLineageOrigins lo ON lo.operation_ref=r.ref
               WHERE r.active=1
                 AND r.ref IN (SELECT value FROM json_each(?))
                 AND b.part_no=?
                 AND (lo.template_operation_ref=? OR lo.lineage_ref IS NULL)
               ORDER BY bo.id""",
            (json.dumps(list(operation_refs)), part_no, template_ref),
        )

    def candidate_report_revisions(self, operation_refs):
        """Narrow report identity, current revision and void flag for a chunk of candidate operations."""
        if not operation_refs:
            return {}
        rows = self.fetchall(
            """SELECT operation_ref, report_ref, current_revision_ref, voided
               FROM WorkbenchProductionReports
               WHERE operation_ref IN (SELECT value FROM json_each(?))
               ORDER BY operation_ref, report_ref""",
            (json.dumps(list(operation_refs)),),
        )
        grouped = {}
        for row in rows:
            grouped.setdefault(row["operation_ref"], []).append(
                (row["report_ref"], row["current_revision_ref"], row["voided"])
            )
        return grouped
