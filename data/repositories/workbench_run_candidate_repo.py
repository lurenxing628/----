"""永久候选读模型：按 run_ref / candidate_ref 读排产作业、回执、候选与工序明细的有界事实。

只返回原始行及实际读取的字节数；容量上限、损坏判定与 404 裁决归 facts/candidate_store。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterator, Optional, Sequence, Tuple

from core.shared.local_datetime import LocalWindow

from .base_repo import BaseRepository
from .schedule_plan_query_repo import official_adoption_entry
from .workbench_run_repo import JOB_CAPTURE_COLUMNS

_TASK_COLUMNS = "row_ref,operation_ref,ordinal,op_id,source,machine_id,operator_id,start_us,end_us,retention_reason"


def _task_window_overlap_sql(prefix: str = "") -> str:
    return (
        f"(({prefix}start_us < {prefix}end_us AND {prefix}start_us < ? AND {prefix}end_us > ?) "
        f"OR ({prefix}start_us = {prefix}end_us AND {prefix}start_us >= ? AND {prefix}start_us < ?))"
    )


class WorkbenchRunCandidateRepository(BaseRepository):
    def job_head(self, run_ref: str) -> Optional[Tuple[Any, ...]]:
        """(run_ref,state,accepted_at,finished_at)，不读取生产归档。"""
        row = self.execute(
            """SELECT run_ref,state,accepted_at,finished_at
            FROM WorkbenchRunJobs WHERE run_ref=?""",
            (run_ref,),
        ).fetchone()
        return tuple(row) if row is not None else None

    def receipt_state_and_result(self, run_ref: str) -> Optional[Tuple[Any, ...]]:
        row = self.execute(
            "SELECT state,result_json,length(CAST(result_json AS BLOB)) FROM WorkbenchRunReceipts WHERE run_ref=?",
            (run_ref,),
        ).fetchone()
        return tuple(row) if row is not None else None

    def candidate_manifest_rows(self, run_ref: str, limit: int) -> Iterator[Tuple[Any, ...]]:
        """候选标量清单和 artifact 字节数（不读 artifact_json 正文），按 sequence 有界逐行读取。"""
        rows = self.execute(
            """SELECT candidate_ref,run_ref,task_count,sequence,strategy_role,
            length(CAST(artifact_json AS BLOB)) FROM WorkbenchRunCandidates
            WHERE run_ref=? ORDER BY sequence LIMIT ?""",
            (run_ref, limit),
        )
        return (tuple(row) for row in rows)

    def candidate_row(self, candidate_ref: str) -> Optional[Tuple[Any, ...]]:
        """只取这份永久候选的原件与字节数。"""
        row = self.execute(
            """SELECT candidate_ref,run_ref,task_count,sequence,artifact_json,
            length(CAST(artifact_json AS BLOB)),strategy_role FROM WorkbenchRunCandidates
            WHERE candidate_ref=?""",
            (candidate_ref,),
        ).fetchone()
        return tuple(row) if row is not None else None

    def candidate_run_ref(self, candidate_ref: str) -> Optional[str]:
        row = self.execute(
            "SELECT run_ref FROM WorkbenchRunCandidates WHERE candidate_ref=?", (candidate_ref,)
        ).fetchone()
        return row[0] if row is not None else None

    def candidate_identity(self, candidate_ref: str, max_bytes: int):
        """永久 PK 与已保存 summary 小头：先验类型与字节上限，json_valid 门只判一次，门内点取 label 与目录状态。

        ``OFFSET`` 让 SQLite 不把内层子查询展平进外层（``AS MATERIALIZED`` 在 3.35.5 拦不住单次引用的展平），
        外层两个 CASE 读的是内层算好的 ``summary_valid`` 列，而不是各自再展开一遍 json_valid。
        """
        return self.fetchone(
            """SELECT
                candidate_ref,
                run_ref,
                summary_typeof,
                summary_bytes,
                summary_valid,
                CASE WHEN summary_valid THEN json_extract(summary_json, '$.label') END AS label,
                CASE WHEN summary_valid THEN json_extract(summary_json, '$.catalog.status') END AS status
            FROM (
                SELECT
                    c.candidate_ref,
                    c.run_ref,
                    m.summary_json,
                    typeof(m.summary_json) AS summary_typeof,
                    CASE WHEN typeof(m.summary_json) = 'text' THEN length(CAST(m.summary_json AS BLOB)) END AS summary_bytes,
                    CASE
                        WHEN typeof(m.summary_json) = 'text' AND length(CAST(m.summary_json AS BLOB)) <= ?
                        THEN json_valid(m.summary_json)
                        ELSE 0
                    END AS summary_valid
                FROM WorkbenchRunCandidates c
                LEFT JOIN WorkbenchRunCandidateReadModels m
                    ON m.candidate_ref = c.candidate_ref AND m.run_ref = c.run_ref
                WHERE c.candidate_ref = ?
                LIMIT 1 OFFSET 0
            )""",
            (max_bytes, candidate_ref),
        )

    def job_capture(self, run_ref: str) -> Optional[Dict[str, Any]]:
        """四份生产原件及各原件实际字节数。"""
        return self.fetchone("SELECT " + JOB_CAPTURE_COLUMNS + " FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,))

    def job_batch_membership(self, run_ref: str, batch_ref: str, max_bytes: int) -> Optional[Dict[str, Any]]:
        """窄标量探查：仅验 normalized_input_json 类型、字节上限、有效 JSON 数组及 batch_ref 是否属于 $.batch_refs。"""
        return self.fetchone(
            """SELECT
                input_typeof,
                input_bytes,
                input_valid,
                CASE WHEN input_valid THEN json_type(normalized_input_json, '$.batch_refs') END AS batch_refs_type,
                CASE
                    WHEN input_valid AND json_type(normalized_input_json, '$.batch_refs') = 'array'
                    THEN EXISTS (
                        SELECT 1 FROM json_each(normalized_input_json, '$.batch_refs')
                        WHERE type = 'text' AND value = ?
                    )
                    ELSE 0
                END AS in_batches
            FROM (
                SELECT
                    normalized_input_json,
                    typeof(normalized_input_json) AS input_typeof,
                    CASE
                        WHEN typeof(normalized_input_json) = 'text'
                        THEN length(CAST(normalized_input_json AS BLOB))
                    END AS input_bytes,
                    CASE
                        WHEN typeof(normalized_input_json) = 'text'
                             AND length(CAST(normalized_input_json AS BLOB)) <= ?
                        THEN json_valid(normalized_input_json)
                        ELSE 0
                    END AS input_valid
                FROM WorkbenchRunJobs
                WHERE run_ref = ?
                LIMIT 1 OFFSET 0
            )""",
            (batch_ref, max_bytes, run_ref),
        )

    def task_rows(self, candidate_ref: str, limit: int) -> Iterator[Dict[str, Any]]:
        """结构化任务原件，按 ordinal 有界逐行读取。"""
        return self.iter_rows(
            f"""SELECT {_TASK_COLUMNS}
                FROM WorkbenchRunCandidateTasks
                WHERE candidate_ref=? ORDER BY ordinal LIMIT ?""",
            (candidate_ref, limit),
        )

    def task_rows_for_operations(
        self,
        candidate_ref: str,
        operation_refs: Sequence[str],
        *,
        window: Optional[LocalWindow] = None,
        extra_operation_refs: Sequence[str] = (),
    ) -> Iterator[Dict[str, Any]]:
        """按 ``UNIQUE(candidate_ref, operation_ref)`` 点查单批工序在候选中的任务行（可选叠加半开时间窗及历史段命中工序）。"""
        where_sql = ""
        params: Tuple[Any, ...] = (json.dumps(operation_refs), candidate_ref)
        if window is not None:
            start_us, end_us = window.bounds_us
            if extra_operation_refs:
                where_sql = (
                    f"WHERE ({_task_window_overlap_sql('t.')} OR t.operation_ref IN (SELECT value FROM json_each(?)))"
                )
                params = (*params, end_us, start_us, start_us, end_us, json.dumps(list(extra_operation_refs)))
            else:
                where_sql = f"WHERE {_task_window_overlap_sql('t.')}"
                params = (*params, end_us, start_us, start_us, end_us)
        return self.iter_rows(
            f"""SELECT {_TASK_COLUMNS}
                FROM json_each(?) AS ops
                CROSS JOIN WorkbenchRunCandidateTasks t
                ON t.candidate_ref = ? AND t.operation_ref = ops.value
                {where_sql}""",
            params,
        )

    def task_rows_in_window(
        self,
        candidate_ref: str,
        window: LocalWindow,
        limit: int,
        *,
        extra_operation_refs: Sequence[str] = (),
    ) -> Iterator[Dict[str, Any]]:
        """按 ``UNIQUE(candidate_ref, ordinal)`` 扫描候选在半开时间窗内（含历史实占段命中）的任务行，去重后再应用 LIMIT。"""
        start_us, end_us = window.bounds_us
        if extra_operation_refs:
            return self.iter_rows(
                f"""SELECT {_TASK_COLUMNS}
                    FROM WorkbenchRunCandidateTasks
                    WHERE candidate_ref = ?
                      AND ({_task_window_overlap_sql()}
                           OR operation_ref IN (SELECT value FROM json_each(?)))
                    ORDER BY ordinal ASC LIMIT ?""",
                (candidate_ref, end_us, start_us, start_us, end_us, json.dumps(list(extra_operation_refs)), limit),
            )
        return self.iter_rows(
            f"""SELECT {_TASK_COLUMNS}
                FROM WorkbenchRunCandidateTasks
                WHERE candidate_ref = ?
                  AND {_task_window_overlap_sql()}
                ORDER BY ordinal ASC LIMIT ?""",
            (candidate_ref, end_us, start_us, start_us, end_us, limit),
        )

    def adoption_entry(self, candidate_ref: str) -> Optional[Dict[str, Any]]:
        """Official candidate-adoption entry joined directly to ScheduleHistory via plan_version FK and receipt commit fields."""
        return official_adoption_entry(
            self.conn,
            source_kind="candidate_adoption",
            ref_value=candidate_ref,
        )
