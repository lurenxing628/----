"""Bounded, SELECT-only execution facts; mutations live in the report repository.

Judgement (missing schema, unknown refs, row caps, ref syntax) belongs to
core.services.execution.ledger_reader; this module only returns what is stored.
"""

import json
from typing import FrozenSet, Iterable, List

from core.models.content import read_stored_json
from core.models.workbench_resource_status import is_recordable_now
from data.repositories.base_repo import BaseRepository
from data.repositories.schedule_version_archive_repo import ACTIVE_CHASSIS_BATCH_IDS_SQL, withdrawn_schedule_row_sql
from data.repositories.sqlite_rows import batch_execution_summary_sql, sql_order


def in_use_schedule_row_sql(alias: str) -> str:
    """排程行 ``alias`` 仍是它那一版在用的任务行：工序身份有效（有效标记只作过滤，身份按工序编号主键点查），所在批次
    没有在那一版登记撤出（``withdrawn_schedule_row_sql``）。当前任务、报工安排与值班台的现场告警都只认这些行；
    已连到活表工序的查询按同一条规则直接写在连接与条件里。"""
    return (
        f"EXISTS (SELECT 1 FROM WorkbenchPlanSourceRefs iu WHERE iu.ref = {alias}.operation_ref AND +iu.active = 1)"
        f" AND NOT {withdrawn_schedule_row_sql(alias)}"
    )


# 给定工序在 plan_ref 这一版里仍在用的任务行（一版每道工序至多一行，``UNIQUE(version, operation_ref)``）；参数 (plan_ref, 工序编号 JSON)。
_IN_USE_TASK_ROWS_SQL = """SELECT s.task_ref, h.plan_ref, s.operation_ref,
    s.op_id, s.version, s.id AS schedule_id, s.start_time, s.end_time, s.start_us, s.end_us,
    s.machine_id, s.machine_ref, s.operator_id, s.operator_ref,
    s.first_actual_start_us, s.pause_ref, s.continuation_report_ref, s.retention_reason
    FROM Schedule s
    JOIN ScheduleHistory h ON h.version=s.version
    WHERE h.plan_ref=? AND s.operation_ref IN (SELECT value FROM json_each(?)) AND """ + in_use_schedule_row_sql("s")


def closed_out_batches_sql(batch_where: str) -> str:
    """``batch_where`` 限定的批次里已结案退出当前正式计划的 ``batch_id``：整批台账完工，且这批不在当前正式计划的在用
    底盘里（整批结案的批次整批离开后续正式计划），与 ``plan_closeout.exited_plan_batch_ids`` 同一条规则。参数依次是
    ``batch_where`` 的参数、当前正式计划版本。

    在用底盘按 ``(版本, 批次号)`` 逐批点查：这一版有这批的批次头、批次头的批次身份仍有效、这批没有在这一版登记撤出。
    删掉后同号重建的批次是另一个身份，不会顶替原批次头留在底盘里。是否曾排入此前的正式计划，由调用方按历史 ``Schedule``
    记录核对。"""
    return (
        "SELECT sm.batch_id FROM (" + batch_execution_summary_sql(batch_where) + ") sm"
        " WHERE sm.op_cnt = sm.done_cnt AND NOT EXISTS ("
        + ACTIVE_CHASSIS_BATCH_IDS_SQL
        + " AND v.batch_id = sm.batch_id)"
    )


# 给定工序里已结案退出当前正式计划 V 的有效工序编号；参数 (工序编号 JSON, V, V)。
# active 前的一元 + 只作过滤：工序身份按 ref 主键逐个点查，不走有效工序部分索引。
_CLOSED_OUT_OPERATIONS_SQL = (
    "WITH target AS (SELECT r.ref AS operation_ref, bo.batch_id FROM WorkbenchPlanSourceRefs r"
    " JOIN BatchOperations bo ON bo.id = CAST(r.source_key AS INTEGER)"
    " WHERE +r.active = 1 AND r.ref IN (SELECT value FROM json_each(?)))"
    " SELECT target.operation_ref FROM target"
    " WHERE EXISTS (SELECT 1 FROM Schedule s WHERE s.operation_ref = target.operation_ref AND s.version < ?)"
    " AND target.batch_id IN (" + closed_out_batches_sql("o.batch_id IN (SELECT batch_id FROM target)") + ")"
)

# 报工实际用到的设备、人员各在一列，各有一个只含未撤销报工的部分索引（列, operation_ref）。
ACTUAL_RESOURCE_COLUMNS = {"machine": "actual_machine_ref", "operator": "actual_operator_ref"}

_ACTIVE_REPORT_COLUMNS = (
    "report_ref, report_no, operation_ref, recorded_against_task_ref,"
    " recorded_against_plan_ref, source, recorded_at,"
    " current_revision_ref, revision_count,"
    " actual_start, actual_end, completed_quantity, effective_processing_hours,"
    " actual_machine_ref, actual_operator_ref, remark, temporary_cover,"
    " current_local_operator, current_declared_operator"
)


class WorkbenchExecutionRepository(BaseRepository):
    def operation_rows(self, refs):
        """Operation identity rows keyed by ref for the given unique refs; unknown refs are absent."""
        rows = self.fetchall(
            """SELECT o.ref AS operation_ref, o.active AS identity_active,
                bo.*, b.quantity AS batch_quantity FROM WorkbenchPlanSourceRefs o
                LEFT JOIN BatchOperations bo ON o.active=1 AND bo.id=CAST(o.source_key AS INTEGER)
                LEFT JOIN Batches b ON b.batch_id=bo.batch_id
                WHERE o.ref IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(refs)),),
        )
        return {row["operation_ref"]: row for row in rows}

    def operation_identities(self, refs: List[str]):
        """``refs`` 的工序身份行（``operation_ref``、``identity_active``），只读工序身份表，不连批次工序与活表批次；
        未知编号不在结果里。回看历史版本时（实际甘特、现场列表与普通导出）工作量取这一版排程行冻结的列，只从工序行
        读身份是否有效。"""
        return self.fetchall(
            "SELECT ref AS operation_ref, active AS identity_active FROM WorkbenchPlanSourceRefs"
            " WHERE ref IN (SELECT value FROM json_each(?))",
            (json.dumps(refs),),
        )

    def task_headers(self, refs):
        if not refs:
            return {}
        rows = self.fetchall(
            """SELECT s.task_ref, h.plan_ref, s.operation_ref, s.op_id, s.version, s.id AS schedule_id
            FROM Schedule s
            JOIN ScheduleHistory h ON h.version=s.version
            WHERE s.task_ref IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(refs)),),
        )
        return {row["task_ref"]: row for row in rows}

    def closed_out_operation_refs(self, operation_refs, version) -> FrozenSet[str]:
        """``operation_refs`` 里已结案退出当前正式计划 ``version`` 的有效工序编号集合。"""
        rows = self.fetchall(_CLOSED_OUT_OPERATIONS_SQL, (json.dumps(list(operation_refs)), version, version))
        return frozenset(row["operation_ref"] for row in rows)

    def in_use_task_rows(self, operation_refs, plan_ref):
        """``operation_refs`` 在 ``plan_ref`` 这一版里仍在用的任务行：工序身份有效、所在批次没有在这一版登记撤出。
        当前任务、报工安排与执行范围都只认这些行。"""
        return self.fetchall(_IN_USE_TASK_ROWS_SQL, (plan_ref, json.dumps(list(operation_refs))))

    def active_reports(self, refs, limit):
        """Active (non-voided) inline report rows grouped by operation_ref, ordered by (recorded_at, report_no)."""
        rows = self.fetchall(
            f"SELECT {_ACTIVE_REPORT_COLUMNS}"
            " FROM WorkbenchProductionReports"
            " WHERE voided = 0 AND operation_ref IN (SELECT value FROM json_each(?))"
            " LIMIT ?",
            (json.dumps(list(refs)), limit + 1),
        )
        count = len(rows)
        if count > limit:
            return {}, count
        result = {}
        for row in rows:
            result.setdefault(row["operation_ref"], []).append(row)
        for group in result.values():
            group.sort(key=lambda item: (item["recorded_at"], item["report_no"]))
        return result, count

    def active_reports_by_refs(self, report_refs):
        """Active (non-voided) inline report rows fetched directly by report_ref primary keys."""
        return self.fetchall(
            f"SELECT {_ACTIVE_REPORT_COLUMNS}"
            " FROM WorkbenchProductionReports"
            " WHERE voided = 0 AND report_ref IN (SELECT value FROM json_each(?))",
            (json.dumps(list(report_refs)),),
        )

    def reports(self, refs, limit):
        """Every stored revision of the reports of ``refs``, grouped by operation, then report in sequence order.

        A report and its first revision are written in one command transaction and revisions are never deleted,
        so every report has its history here. Returns (revisions, count); count > limit means the cap was exceeded
        and revisions is empty. Each revision row carries its own ``values`` and ``temporary_cover``, not the
        report's current ones.
        """
        rows = self.fetchall(
            """SELECT p.report_ref, p.report_no, p.operation_ref, p.recorded_against_task_ref,
                p.recorded_against_plan_ref, p.source, p.recorded_at,
                v.revision_ref, v.sequence, v.previous_revision_ref,
                v.action, v.values_json, v.reason, v.local_operator, v.declared_operator,
                v.temporary_cover AS revision_temporary_cover,
                v.recorded_at AS revision_at, v.request_key, v.receipt_ref
                FROM WorkbenchProductionReports p
                JOIN WorkbenchProductionReportRevisions v ON v.report_ref=p.report_ref
                WHERE p.operation_ref IN (SELECT value FROM json_each(?)) LIMIT ?""",
            (json.dumps(list(refs)), limit + 1),
        )
        count = len(rows)
        if count > limit:
            return {}, count
        rows.sort(key=lambda row: (sql_order(row["report_ref"]), sql_order(row["sequence"])))
        result = {}
        for row in rows:
            row["values"] = read_stored_json(row.pop("values_json"), dict)
            row["temporary_cover"] = bool(row.pop("revision_temporary_cover"))
            result.setdefault(row["operation_ref"], {}).setdefault(row["report_ref"], []).append(row)
        return result, count

    def report_voids(self, refs, limit):
        """Void facts keyed by report_ref; (result, count) with the same cap semantics as reports."""
        rows = self.fetchall(
            """SELECT v.* FROM WorkbenchProductionReportVoids v
                JOIN WorkbenchProductionReports p ON p.report_ref=v.report_ref
                WHERE p.operation_ref IN (SELECT value FROM json_each(?)) LIMIT ?""",
            (json.dumps(list(refs)), limit + 1),
        )
        count = len(rows)
        if count > limit:
            return {}, count
        return {row["report_ref"]: row for row in rows}, count

    def operations_recording_resource(self, kind, resource_ref, operation_refs):
        """Those of ``operation_refs`` with an effective report recording ``resource_ref`` as its actual machine
        (``kind`` machine) or operator, read through that column's partial index of effective reports."""
        column = ACTUAL_RESOURCE_COLUMNS[kind]
        rows = self.fetchall(
            f"""SELECT DISTINCT operation_ref FROM WorkbenchProductionReports
               WHERE voided = 0 AND {column} = ? AND operation_ref IN (SELECT value FROM json_each(?))""",
            (resource_ref, json.dumps(list(operation_refs))),
        )
        return {row["operation_ref"] for row in rows}

    def actual_resource_refs(self, operation_refs):
        """Every machine and operator ref the effective reports of ``operation_refs`` record, distinct."""
        refs = json.dumps(list(operation_refs))
        rows = self.fetchall(
            """SELECT actual_machine_ref AS ref FROM WorkbenchProductionReports
               WHERE voided = 0 AND actual_machine_ref IS NOT NULL AND operation_ref IN (SELECT value FROM json_each(?))
               UNION
               SELECT actual_operator_ref FROM WorkbenchProductionReports
               WHERE voided = 0 AND actual_operator_ref IS NOT NULL AND operation_ref IN (SELECT value FROM json_each(?))""",
            (refs, refs),
        )
        return {row["ref"] for row in rows}

    def internal_operations_reported_since(self, since: str, *, exclude_refs: Iterable[str], limit: int) -> List[str]:
        """有效报工里实际完工为空或晚于 ``since``、且非外协的工序永久编号，按编号排序最多取 ``limit`` 条。

        两条子查询均走 ``idx_wb_exec_reports_active_end`` 部分覆盖索引；有报工的工序受外键与停用保护不可删除，
        按有效永久引用内连接 ``BatchOperations`` 过滤外协工序。"""
        excluded = list(exclude_refs)
        params: List[object] = [since]
        exclude_clause = ""
        if excluded:
            exclude_clause = " AND cand.operation_ref NOT IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(excluded))
        params.append(limit)
        rows = self.fetchall(
            """WITH cand AS (
                   SELECT operation_ref FROM WorkbenchProductionReports
                   WHERE voided = 0 AND actual_end IS NULL
                   UNION
                   SELECT operation_ref FROM WorkbenchProductionReports
                   WHERE voided = 0 AND actual_end > ?
               )
               SELECT cand.operation_ref
               FROM cand
               JOIN WorkbenchPlanSourceRefs psr
                 ON psr.ref = cand.operation_ref AND +psr.active = 1
               JOIN BatchOperations bo
                 ON bo.id = CAST(psr.source_key AS INTEGER)
               WHERE bo.source != 'external'"""
            + exclude_clause
            + "\n               ORDER BY cand.operation_ref LIMIT ?",
            tuple(params),
        )
        return [row["operation_ref"] for row in rows]

    def report_header(self, *, report_ref):
        return self.fetchone("SELECT operation_ref FROM WorkbenchProductionReports WHERE report_ref=?", (report_ref,))

    def report_headers(self, report_nos):
        if not report_nos:
            return {}
        rows = self.fetchall(
            "SELECT report_no, operation_ref, report_ref, voided FROM WorkbenchProductionReports WHERE report_no IN (SELECT value FROM json_each(?))",
            (json.dumps(list(report_nos)),),
        )
        return {row["report_no"]: row for row in rows}

    def resources(self, refs):
        rows = self.fetchall(
            """SELECT e.ref, e.kind, e.entity_key AS business_code, e.active,
                CASE WHEN e.active=0 THEN NULL WHEN e.kind='machine' THEN m.name
                     WHEN e.kind='operator' THEN o.name END AS label,
                CASE WHEN e.active=0 THEN NULL WHEN e.kind='machine' THEN m.status
                     WHEN e.kind='operator' THEN o.status END AS stored_status
                FROM WorkbenchEntityRefs e
                LEFT JOIN Machines m ON e.kind='machine' AND e.active=1 AND m.machine_id=e.entity_key
                LEFT JOIN Operators o ON e.kind='operator' AND e.active=1 AND o.operator_id=e.entity_key
                WHERE e.ref IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(refs)),),
        )
        return [
            {
                "kind": row["kind"],
                "ref": row["ref"],
                "business_code": row["business_code"],
                "label": row["label"] or row["business_code"],
                "available": bool(row["active"]),
                "recordable_now": is_recordable_now(bool(row["active"]), row["stored_status"]),
            }
            for row in rows
        ]
