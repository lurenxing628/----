"""Connection-bound run journal. No implicit transaction, commit, schema repair or ruling."""

import json
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from core.models.content import read_stored_json
from core.models.enums import RUN_UNFINISHED_STATE_VALUES, RunState, enum_predicate
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json

_HEAD_COLUMNS = "run_ref,request_key,input_ref,accepted_at,state,executor_ref,started_at,finished_at,error_json"
# A run's decision read model row: admission writes these columns once; its end fills ``_FINISHED_MODEL_FIELDS`` once.
DECISION_BASELINE_FIELDS = ("context", "memberships", "calendar", "official", "official_arrangements")
ADMISSION_MODEL_FIELDS = ("scope",) + DECISION_BASELINE_FIELDS
_FINISHED_MODEL_FIELDS = ("header", "context", "memberships", "official", "process")
_CANDIDATE_MODEL_FIELDS = ("summary", "preparation", "completion", "arrangements")
_SIDE_BATCH_INSERT_SQL = ("INSERT INTO WorkbenchRunSideBatches(run_ref,side_key,batch_ref,batch_label,is_overdue,delay_hours,"
    "finish_us,status,deferred_count,unplanned_count,detail_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)")
_OP_CATALOG_INSERT_SQL = ("INSERT INTO WorkbenchRunOperationCatalog(run_ref,operation_ref,batch_ref,batch_label,sequence,"
    "saved_machine_ref,label_json) VALUES (?,?,?,?,?,?,?)")
_SIDE_OP_INSERT_SQL = ("INSERT INTO WorkbenchRunSideOperations(run_ref,side_key,operation_ref,arranged,deferred,allocation_state,"
    "is_remaining,start_us,end_us,machine_identity,operator_identity,supplier_identity,source,resource_refs_json,setup_hours,"
    "required_hours,arrangement_json,preparation_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
_SIDE_RESOURCE_INSERT_SQL = ("INSERT INTO WorkbenchRunSideResources(run_ref,side_key,resource_view,"
    "window_rows_json,day_filter_summaries_json,drill_bounds_json) VALUES (?,?,?,?,?,?)")
_SIDE_RESOURCE_DAY_INSERT_SQL = ("INSERT INTO WorkbenchRunSideResourceDays(run_ref,side_key,resource_view,"
    "resource_ref,group_key,period_json) VALUES (?,?,?,?,?,?)")
_CATALOG_MACHINE_INSERT_SQL = "INSERT INTO WorkbenchRunCatalogMachines(run_ref,machine_ref,label) VALUES (?,?,?)"


_SIDE_STATUS_SQL = ("CASE WHEN {0}.arranged=1 THEN 'arranged' WHEN {0}.allocation_state='completed' THEN 'closed_out' "
                    "WHEN {0}.deferred=1 THEN 'deferred' ELSE 'missing' END")
# One side arranged: its arrangement appearing or leaving changes the field; neither or an unavailable reference: unknown.
_UNCOMPARED_SQL = "WHEN :ref_avail=0 OR b.arranged+a.arranged=0 THEN NULL WHEN b.arranged+a.arranged=1 THEN"


def _identity_change_sql(column: str) -> str:
    """A resource identity (``resource_identity_token``: every arranged side records one, ``''`` without such a
    resource): one-sided, a change when that side has a resource; both arranged, whether they differ."""
    return f"CASE {_UNCOMPARED_SQL} COALESCE(b.{column},a.{column})!='' ELSE b.{column}!=a.{column} END"


def _arranged_change_sql(column: str) -> str:
    """A value every arranged side holds (start, end, source)."""
    return f"CASE {_UNCOMPARED_SQL} 1 ELSE b.{column}!=a.{column} END"


def _op_cmp_cte(scope_sql: str) -> str:
    """Each operation's two sides compared once; ``*_chg`` say whether that field differs, ``arr_changes_raw`` lists
    the confirmed arrangement changes (``,moved,machine_changed…``, empty when none) and ``change_kinds_csv`` names
    the change. A side's resource and source changes are named only between two arrangements. ``scope_sql`` narrows
    the compared operations (``""``: every operation of the run)."""
    return f"""WITH op_raw AS (
    SELECT *,
        (CASE WHEN start_chg=1 OR end_chg=1 THEN ',moved' ELSE '' END)
        || (CASE WHEN m_chg=1 THEN ',machine_changed' ELSE '' END)
        || (CASE WHEN o_chg=1 THEN ',operator_changed' ELSE '' END)
        || (CASE WHEN s_chg=1 THEN ',supplier_changed' ELSE '' END)
        || (CASE WHEN src_chg=1 THEN ',source_changed' ELSE '' END) AS arr_changes_raw
    FROM (
        SELECT cat.operation_ref, cat.batch_ref, cat.batch_label, cat.sequence, cat.label_json,
            b.arranged AS b_arr, b.allocation_state AS b_alloc, b.resource_refs_json AS b_res_json,
            b.arrangement_json AS b_arr_json, b.preparation_json AS b_prep_json,
            a.arranged AS a_arr, a.allocation_state AS a_alloc, a.resource_refs_json AS a_res_json,
            a.arrangement_json AS a_arr_json, a.preparation_json AS a_prep_json,
            CASE WHEN :ref_avail=0 THEN 'unavailable' ELSE {_SIDE_STATUS_SQL.format("b")} END AS b_status,
            {_SIDE_STATUS_SQL.format("a")} AS a_status,
            CASE WHEN b.arranged=1 AND a.arranged=1 THEN (a.start_us - b.start_us) / 3600000000.0 END AS start_delta_hours,
            CASE WHEN b.arranged=1 AND a.arranged=1 THEN (a.end_us - b.end_us) / 3600000000.0 END AS end_delta_hours,
            {_arranged_change_sql("start_us")} AS start_chg, {_arranged_change_sql("end_us")} AS end_chg,
            {_identity_change_sql("machine_identity")} AS m_chg, {_identity_change_sql("operator_identity")} AS o_chg,
            {_identity_change_sql("supplier_identity")} AS s_chg, {_arranged_change_sql("source")} AS src_chg
        FROM WorkbenchRunOperationCatalog cat
        CROSS JOIN WorkbenchRunSideOperations b ON b.run_ref=cat.run_ref AND b.side_key=:ref_side AND b.operation_ref=cat.operation_ref
        CROSS JOIN WorkbenchRunSideOperations a ON a.run_ref=cat.run_ref AND a.side_key=:sel_side AND a.operation_ref=cat.operation_ref
        WHERE cat.run_ref=:run_ref{scope_sql}
    )
), op_cmp AS (
    SELECT *,
        CASE WHEN b_status='unavailable' THEN NULL ELSE b_status!=a_status END AS status_chg,
        CASE WHEN b_status='unavailable' OR b_arr+a_arr=0 THEN 0
             WHEN b_arr!=a_arr OR arr_changes_raw!='' THEN 1 ELSE 0 END AS adjusted,
        CASE WHEN b_status='unavailable' THEN 'unknown'
             WHEN b_arr=0 AND a_arr=1 THEN 'added,status_changed'
             WHEN b_arr=1 AND a_arr=0 THEN 'removed,status_changed'
             WHEN b_arr=0 THEN CASE WHEN b_status!=a_status THEN 'status_changed' ELSE 'unchanged' END
             WHEN arr_changes_raw='' THEN 'unchanged'
             ELSE substr(arr_changes_raw, 2) END AS change_kinds_csv
    FROM op_raw
)"""


_OP_CMP_CTE = _op_cmp_cte("")

_B_DELIVERY_SOURCE_SQL = "json_extract(b.detail_json,'$.delivery.delivery_source')"
_A_DELIVERY_SOURCE_SQL = "json_extract(a.detail_json,'$.delivery.delivery_source')"
_PAIR_COMPARABLE_SQL = (
    f"({_B_DELIVERY_SOURCE_SQL} = {_A_DELIVERY_SOURCE_SQL} "
    f"AND ({_B_DELIVERY_SOURCE_SQL} NOT IN ('closed_out_actual', 'completed_actual') "
    f"OR (b.finish_us IS a.finish_us AND b.delay_hours IS a.delay_hours)))"
)

_ACTIVE_OP_CMP_SQL = "NOT ((a_arr=0 AND a_alloc='completed') OR (b_arr=0 AND b_alloc='completed'))"
# A machine change is one between two arrangements; an arrangement appearing or leaving is an addition or removal.
_MACHINE_CHANGED_SQL = "b_arr=1 AND a_arr=1 AND m_chg=1"


def _batch_cmp_tail(scope_sql: str) -> str:
    """Each admitted batch's two sides compared once, over ``_op_cmp_cte``'s operations of the same scope."""
    return f""", op_by_batch AS (
    SELECT batch_ref, COUNT(*) AS op_total, SUM(adjusted) AS op_changed
    FROM op_cmp WHERE {_ACTIVE_OP_CMP_SQL} GROUP BY batch_ref
), batch_raw AS (
    SELECT a.batch_ref, a.batch_label, a.is_overdue AS a_overdue, a.delay_hours AS a_delay,
        a.deferred_count AS a_def_cnt, a.unplanned_count AS a_unp_cnt,
        a.detail_json AS a_detail_json, b.detail_json AS b_detail_json,
        COALESCE(ob.op_total,0) AS op_total, COALESCE(ob.op_changed,0) AS op_changed,
        CASE WHEN :ref_avail=1 AND {_PAIR_COMPARABLE_SQL} AND b.delay_hours IS NOT NULL AND a.delay_hours IS NOT NULL
             THEN a.delay_hours - b.delay_hours END AS delay_delta_hours,
        CASE WHEN :ref_avail=1 AND {_PAIR_COMPARABLE_SQL} AND b.finish_us IS NOT NULL AND a.finish_us IS NOT NULL
             THEN (a.finish_us - b.finish_us) / 3600000000.0 END AS finish_delta_hours,
        CASE WHEN :ref_avail=1 AND {_PAIR_COMPARABLE_SQL} THEN
             (CASE WHEN b.finish_us IS NOT NULL AND a.finish_us IS NOT NULL AND a.finish_us < b.finish_us THEN ',earlier'
                   WHEN b.finish_us IS NOT NULL AND a.finish_us IS NOT NULL AND a.finish_us > b.finish_us THEN ',later' ELSE '' END)
             || (CASE WHEN b.is_overdue=0 AND a.is_overdue=1 THEN ',new_overdue'
                      WHEN b.is_overdue=1 AND a.is_overdue=0 THEN ',relieved_overdue' ELSE '' END)
             || (CASE WHEN b.status!='unknown' AND a.status!='unknown' AND b.status!='complete' AND a.status='complete' THEN ',completion_improved'
                      WHEN b.status!='unknown' AND a.status!='unknown' AND b.status='complete' AND a.status!='complete' THEN ',completion_worsened' ELSE '' END)
        ELSE '' END AS base_changes_raw,
        CASE WHEN json_extract(b.detail_json,'$.delivery.due_state')='invalid'
               OR json_extract(a.detail_json,'$.delivery.due_state')='invalid' THEN 1 ELSE 0 END AS due_invalid
    FROM WorkbenchRunSideBatches a
    CROSS JOIN WorkbenchRunSideBatches b ON b.run_ref=a.run_ref AND b.side_key=:ref_side AND b.batch_ref=a.batch_ref
    LEFT JOIN op_by_batch ob ON ob.batch_ref=a.batch_ref
    WHERE a.run_ref=:run_ref AND a.side_key=:sel_side{scope_sql}
), batch_cmp AS (
    SELECT *,
        CASE WHEN :ref_avail=0 THEN 'unknown'
             WHEN base_changes_raw!='' THEN substr(base_changes_raw || (CASE WHEN op_changed>0 THEN ',operation_changed' ELSE '' END), 2)
             WHEN finish_delta_hours IS NULL OR due_invalid=1 THEN CASE WHEN op_changed>0 THEN 'unknown,operation_changed' ELSE 'unknown' END
             ELSE CASE WHEN op_changed>0 THEN 'operation_changed' ELSE 'unchanged' END END AS change_kinds_csv,
        CASE WHEN a_overdue=1 THEN 0 WHEN a_def_cnt>0 THEN 1 WHEN a_unp_cnt>0 THEN 2 ELSE 3 END AS prio_rank,
        -COALESCE(a_delay, 0.0) AS neg_after_delay
    FROM batch_raw
)"""


_BATCH_CMP_CTE = _OP_CMP_CTE + _batch_cmp_tail("")
_ONE_BATCH_OP_CMP_CTE = _op_cmp_cte(" AND cat.batch_ref=:batch_scope")
# One batch's comparison row: its operations and both side rows are read by ``(run_ref, side_key, batch_ref)``.
_ONE_BATCH_CMP_CTE = _ONE_BATCH_OP_CMP_CTE + _batch_cmp_tail(" AND a.batch_ref=:batch_scope")


def encode_admission_read_model(model: Mapping[str, Any]) -> Tuple[str, ...]:
    """Encode the admission columns once, outside the admission write lock."""
    return tuple(canonical_json(model[name]) for name in ADMISSION_MODEL_FIELDS)


def encode_result(result):
    """Encode the receipt body and its separately stored small state fields."""
    return {"state": result["state"], "result_json": canonical_json(result), "error_json": canonical_json(result["error"])}


def encode_decision_read_models(read_models):
    """Convert the fixed physical columns and pagination rows once; the storage packet holds strings."""
    model = read_models["run_model"]
    run = {name + "_json": None if name == "process" and model[name] is None else canonical_json(model[name])
           for name in _FINISHED_MODEL_FIELDS}
    candidates = [{"candidate_ref": cand["candidate_ref"], **{name + "_json": canonical_json(cand[name]) for name in _CANDIDATE_MODEL_FIELDS}}
                  for cand in read_models["candidate_models"]]
    side_batches = [{**{k: v for k, v in row.items() if k != "detail"}, "detail_json": canonical_json(row["detail"])}
                    for row in read_models["side_batches"]]
    operation_catalog = [{**{k: v for k, v in row.items() if k != "label"}, "label_json": canonical_json(row["label"])}
                         for row in read_models["operation_catalog"]]
    side_operations = [{**{k: v for k, v in row.items() if k not in ("resource_refs", "arrangement", "preparation")},
         "resource_refs_json": canonical_json(row["resource_refs"]),
         "arrangement_json": None if row["arrangement"] is None else canonical_json(row["arrangement"]),
         "preparation_json": canonical_json(row["preparation"])} for row in read_models["side_operations"]]
    side_resources = [{
        "side_key": row["side_key"],
        "resource_view": row["resource_view"],
        "window_rows_json": canonical_json(row["window_rows"]),
        "day_filter_summaries_json": canonical_json(row["day_filter_summaries"]),
        "drill_bounds_json": canonical_json(row["drill_bounds"]),
    } for row in read_models["side_resources"]]
    side_resource_days = [{
        "side_key": row["side_key"],
        "resource_view": row["resource_view"],
        "resource_ref": row["resource_ref"],
        "group_key": row["group_key"],
        "period_json": canonical_json(row["period"]),
    } for row in read_models["side_resource_days"]]
    catalog_machines = read_models["catalog_machines"]
    return {"run_model": run, "candidate_models": candidates, "side_batches": side_batches,
            "operation_catalog": operation_catalog, "side_operations": side_operations,
            "side_resources": side_resources, "side_resource_days": side_resource_days,
            "catalog_machines": catalog_machines}


def _side_params(run_ref, ref_side_key, sel_side_key, ref_avail) -> Dict[str, Any]:
    return {"run_ref": run_ref, "ref_side": ref_side_key, "sel_side": sel_side_key, "ref_avail": int(ref_avail)}


def _batch_where_sql(filters, params) -> str:
    clauses = []
    change = filters["change_kind"]
    if change == "changed":
        clauses.append("(INSTR(change_kinds_csv, ',') > 0 OR change_kinds_csv NOT IN ('unchanged', 'unknown'))")
    elif change != "all":
        clauses.append("INSTR(','||change_kinds_csv||',', ','||:change_kind||',') > 0")
        params["change_kind"] = change
    delivery_clauses = {"attention": "(a_overdue=1 OR a_def_cnt>0 OR a_unp_cnt>0)", "on_time": "a_overdue=0",
                        "overdue": "a_overdue=1", "deferred": "a_def_cnt>0", "unplanned": "a_unp_cnt>0"}
    delivery = filters["delivery_filter"]
    if delivery in delivery_clauses:
        clauses.append(delivery_clauses[delivery])
    return (" WHERE " + " AND ".join(clauses)) if clauses else ""


def _batch_order_sql(sort: str, direction: str) -> str:
    if sort == "current_priority":
        return f"prio_rank {direction}, neg_after_delay {direction}, batch_ref ASC"
    if sort in ("worsened", "improved"):
        ranks = ("',completion_worsened,'", "',new_overdue,'", "',later,'") if sort == "worsened" else (
            "',completion_improved,'", "',relieved_overdue,'", "',earlier,'")
        sign = "" if sort == "worsened" else "-"
        rank_expr = (f"(CASE WHEN INSTR(','||change_kinds_csv||',', {ranks[0]})>0 THEN 3 "
                     f"WHEN INSTR(','||change_kinds_csv||',', {ranks[1]})>0 THEN 2 "
                     f"WHEN INSTR(','||change_kinds_csv||',', {ranks[2]})>0 THEN 1 ELSE 0 END)")
        return (f"(change_kinds_csv='unknown') ASC, {rank_expr} {direction}, "
                f"({sign}COALESCE(delay_delta_hours, 0.0)) {direction}, "
                f"({sign}COALESCE(finish_delta_hours, 0.0)) {direction}, batch_ref ASC")
    col = {"after_delay_hours": "a_delay", "delay_delta_hours": "delay_delta_hours",
           "finish_delta_hours": "finish_delta_hours", "batch_id": "batch_label"}[sort]
    return f"({col} IS NULL) ASC, {col} {direction}, batch_ref ASC"


def _direction(filters) -> str:
    return "DESC" if filters["order"] == "desc" else "ASC"


def _op_where_sql(filters, params) -> str:
    clauses = []
    change = filters["change_kind"]
    if change == "changed":
        # 与调整计数、批次调整数和推荐支撑工序同一口径：整批结案退出的工序不进“有明确变化”；对照有安排时只在
        # “移除安排”“排产状态变化”与“全部”明细里出现，两侧都已结案（候选对比）时归“持平”。
        clauses.append(f"({_ACTIVE_OP_CMP_SQL}) AND adjusted = 1")
    elif change != "all":
        clauses.append("INSTR(','||change_kinds_csv||',', ','||:change_kind||',') > 0")
        params["change_kind"] = change
    if filters["resource_ref"] is not None:
        clauses.append("(:res_ref IN (SELECT value FROM json_each(b_res_json)) "
                       "OR :res_ref IN (SELECT value FROM json_each(a_res_json)))")
        params["res_ref"] = filters["resource_ref"]
    return (" WHERE " + " AND ".join(clauses)) if clauses else ""


def _prep_join_where_sql(filters, params) -> str:
    clauses = ["cat.run_ref = :run_ref"]
    if filters["work_scope"] == "remaining":
        clauses.append("a.is_remaining = 1")
    if filters["batch_ref"] is not None:
        clauses.append("cat.batch_ref = :batch_ref")
        params["batch_ref"] = filters["batch_ref"]
    if filters["allocation_state"] != "all":
        clauses.append("a.allocation_state = :alloc")
        params["alloc"] = filters["allocation_state"]
    if filters["machine_ref"] is not None:
        clauses.append(
            "((a.arranged=1 AND :m_ref IN (SELECT value FROM json_each(a.resource_refs_json))) "
            "OR (a.arranged=0 AND cat.saved_machine_ref=:m_ref) "
            "OR (b.arranged=1 AND :m_ref IN (SELECT value FROM json_each(b.resource_refs_json))) "
            "OR (:ref_side!='official' AND b.arranged=0 AND cat.saved_machine_ref=:m_ref))")
        params["m_ref"] = filters["machine_ref"]
    return (" FROM WorkbenchRunOperationCatalog cat "
            "JOIN WorkbenchRunSideOperations b ON b.run_ref=cat.run_ref AND b.side_key=:ref_side AND b.operation_ref=cat.operation_ref "
            "JOIN WorkbenchRunSideOperations a ON a.run_ref=cat.run_ref AND a.side_key=:sel_side AND a.operation_ref=cat.operation_ref "
            "WHERE " + " AND ".join(clauses))


_PREP_SELECT_SQL = ("SELECT cat.label_json, b.arrangement_json AS b_arr_json, b.preparation_json AS b_prep_json, "
                    "a.arrangement_json AS a_arr_json, a.preparation_json AS a_prep_json")
_PAGE_SQL = " LIMIT :limit OFFSET :offset"


def _op_order_sql(sort: str, direction: str) -> str:
    if sort == "sequence":
        return f"sequence {direction}, operation_ref ASC"
    col = {"start_delta_hours": "start_delta_hours", "end_delta_hours": "end_delta_hours",
           "batch_id": "batch_label", "change_kind": "change_kinds_csv"}[sort]
    return f"({col} IS NULL) ASC, {col} {direction}, operation_ref ASC"


def _prep_order_sql(sort: str, direction: str) -> str:
    if sort == "sequence":
        return f"cat.sequence {direction}, cat.operation_ref ASC"
    if sort == "setup_delta_hours":
        return f"((a.setup_hours - b.setup_hours) IS NULL) ASC, (a.setup_hours - b.setup_hours) {direction}, cat.operation_ref ASC"
    col = {"batch_id": "cat.batch_label", "after_setup_hours": "a.setup_hours", "after_required_hours": "a.required_hours"}[sort]
    return f"({col} IS NULL) ASC, {col} {direction}, cat.operation_ref ASC"


class WorkbenchRunRepository:
    def __init__(self, conn): self.conn = conn

    def get(self, run_ref):
        row = self.conn.execute("SELECT * FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)).fetchone()
        return dict(row) if row else None
    def head(self, run_ref):
        row = self.conn.execute("SELECT " + _HEAD_COLUMNS + " FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)).fetchone()
        return dict(row) if row else None
    def run_version(self, run_ref: str) -> Optional[Tuple[Any, ...]]:
        row = self.conn.execute(
            "SELECT state, accepted_at, started_at, finished_at, error_json "
            "FROM WorkbenchRunJobs WHERE run_ref=?",
            (run_ref,),
        ).fetchone()
        if row is None:
            return None
        return (run_ref, row[0], row[1], row[2], row[3], row[4])
    def status(self, run_ref):
        columns = ",".join("j." + column for column in _HEAD_COLUMNS.split(","))
        row = self.conn.execute("SELECT " + columns + ",d.scope_json,d.header_json,r.receipt_ref FROM WorkbenchRunJobs j "
            "LEFT JOIN WorkbenchRunDecisionReadModels d ON d.run_ref=j.run_ref "
            "LEFT JOIN WorkbenchRunReceipts r ON r.run_ref=j.run_ref WHERE j.run_ref=?", (run_ref,)).fetchone()
        return dict(row) if row else None
    def next_queued(self) -> Optional[str]:
        row = self.conn.execute(
            f"SELECT run_ref FROM WorkbenchRunJobs WHERE state='{RunState.QUEUED.value}' "
            "ORDER BY accepted_at, run_ref LIMIT 1"
        ).fetchone()
        return row[0] if row is not None else None
    def job_dispositions(self, run_ref: str) -> Optional[Tuple[str, int]]:
        row = self.conn.execute(
            "SELECT dispositions_json, length(CAST(dispositions_json AS BLOB)) "
            "FROM WorkbenchRunJobs WHERE run_ref=?",
            (run_ref,),
        ).fetchone()
        return (row[0], row[1]) if row is not None else None
    def input_admitted(self, input_ref):
        return self.conn.execute("SELECT 1 FROM WorkbenchRunJobs WHERE input_ref=? LIMIT 1", (input_ref,)).fetchone() is not None
    def decision_read_model(self, run_ref, fields):
        row = self.conn.execute("SELECT run_ref," + self._read_columns(fields) +
                                " FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)).fetchone()
        return dict(row) if row else None
    def candidate_read_models(self, run_ref, fields=("summary",)):
        columns = self._read_columns(fields, prefix="m.")
        return [dict(row) for row in self.conn.execute("SELECT m.candidate_ref,m.run_ref," + columns +
            " FROM WorkbenchRunCandidateReadModels m JOIN WorkbenchRunCandidates c ON c.candidate_ref=m.candidate_ref "
            "WHERE m.run_ref=? ORDER BY c.sequence", (run_ref,))]
    def candidate_read_model(self, candidate_ref, fields):
        row = self.conn.execute("SELECT candidate_ref,run_ref," + self._read_columns(fields) +
                                " FROM WorkbenchRunCandidateReadModels WHERE candidate_ref=?", (candidate_ref,)).fetchone()
        return dict(row) if row else None
    @staticmethod
    def _read_columns(fields, prefix=""): return ",".join(prefix + field + "_json" for field in fields)

    def side_batch_labels(self, run_ref: str, side_key: str) -> Dict[str, str]:
        """One side's saved batch number (``batch_label`` is the batch's ``batch_id``) by admitted batch ref, in
        permanent batch-ref order, without reading detail_json."""
        return {batch_ref: batch_label for batch_ref, batch_label in self.conn.execute(
            "SELECT batch_ref, batch_label FROM WorkbenchRunSideBatches WHERE run_ref=? AND side_key=? ORDER BY batch_ref",
            (run_ref, side_key))}

    def side_batch_details(self, run_ref: str, side_key: str) -> Iterator[Tuple[str, str]]:
        """One side's saved batch details, ``(batch_ref, detail_json)`` per admitted batch in permanent batch-ref order,
        yielded as the cursor steps so the caller decodes each row without an intermediate list."""
        return ((batch_ref, raw) for batch_ref, raw in self.conn.execute(
            "SELECT batch_ref, detail_json FROM WorkbenchRunSideBatches WHERE run_ref=? AND side_key=? ORDER BY batch_ref",
            (run_ref, side_key)))

    def side_batch_detail(self, run_ref: str, side_key: str, batch_ref: str) -> str:
        """The saved batch detail ``side_key`` holds for one admitted batch; every side saved a row per admitted batch."""
        return self.conn.execute("SELECT detail_json FROM WorkbenchRunSideBatches WHERE run_ref=? AND side_key=? AND batch_ref=?",
                                 (run_ref, side_key, batch_ref)).fetchone()[0]

    def page_completion_batches(
        self,
        run_ref: str,
        side_key: str,
        *,
        batch_refs: Optional[Sequence[str]],
        order: str,
        offset: int,
        limit: int,
    ) -> Tuple[List[Tuple[str, str]], int]:
        """One page of ``side_key``'s ``(batch_ref, detail_json)`` rows in completion order, and filtered total."""
        if batch_refs is not None and not batch_refs:
            return [], 0
        direction = "DESC" if order == "desc" else "ASC"
        where_sql = "run_ref = :run_ref AND side_key = :side_key"
        params: Dict[str, Any] = {"run_ref": run_ref, "side_key": side_key}
        if batch_refs is not None:
            where_sql += " AND batch_ref IN (SELECT value FROM json_each(:batch_refs))"
            params["batch_refs"] = json.dumps(list(batch_refs))
        total = self.conn.execute(
            f"SELECT COUNT(*) FROM WorkbenchRunSideBatches WHERE {where_sql}",
            params,
        ).fetchone()[0]
        if total == 0 or offset >= total:
            return [], total
        inner_order = f"(batch_label IS NULL) ASC, batch_label {direction}, batch_ref ASC"
        outer_order = f"(b.batch_label IS NULL) ASC, b.batch_label {direction}, b.batch_ref ASC"
        sql = (
            f"WITH paged AS ("
            f"SELECT batch_ref FROM WorkbenchRunSideBatches WHERE {where_sql} "
            f"ORDER BY {inner_order} LIMIT :limit OFFSET :offset"
            f") "
            f"SELECT b.batch_ref, b.detail_json "
            f"FROM paged p "
            f"CROSS JOIN WorkbenchRunSideBatches b "
            f"ON b.run_ref = :run_ref AND b.side_key = :side_key AND b.batch_ref = p.batch_ref "
            f"ORDER BY {outer_order}"
        )
        rows = [
            (batch_ref, detail_json)
            for batch_ref, detail_json in self.conn.execute(
                sql, {**params, "limit": limit, "offset": offset}
            )
        ]
        return rows, total

    def side_resource_detail(
        self, run_ref: str, side_key: str, resource_view: str
    ) -> Optional[Tuple[str, str, str]]:
        row = self.conn.execute(
            "SELECT window_rows_json, day_filter_summaries_json, drill_bounds_json "
            "FROM WorkbenchRunSideResources WHERE run_ref=? AND side_key=? AND resource_view=?",
            (run_ref, side_key, resource_view),
        ).fetchone()
        return (row[0], row[1], row[2]) if row is not None else None

    def side_resource_day_periods(
        self,
        run_ref: str,
        side_key: str,
        resource_view: str,
        resource_refs: Sequence[str],
        group_keys: Sequence[str],
    ) -> Iterator[Tuple[str, str, str]]:
        return (
            (resource_ref, group_key, period_json)
            for resource_ref, group_key, period_json in self.conn.execute(
                "SELECT resource_ref, group_key, period_json FROM WorkbenchRunSideResourceDays "
                "WHERE run_ref=? AND side_key=? AND resource_view=? "
                "AND resource_ref IN (SELECT value FROM json_each(?)) "
                "AND group_key IN (SELECT value FROM json_each(?))",
                (run_ref, side_key, resource_view, json.dumps(resource_refs), json.dumps(group_keys)),
            )
        )

    def insert_admission_read_model(self, run_ref: str, encoded_row: Tuple[str, ...]) -> None:
        """``encoded_row`` is ``encode_admission_read_model``' output; header and process stay empty until the run ends."""
        self.conn.execute("INSERT INTO WorkbenchRunDecisionReadModels(run_ref," + self._read_columns(ADMISSION_MODEL_FIELDS) +
                          ") VALUES (?" + ",?" * len(ADMISSION_MODEL_FIELDS) + ")", (run_ref, *encoded_row))

    def finish_failed_decision_read_model(self, run_ref, header):
        """A run that saved no results only records its header; its admission columns stay as admitted."""
        self.conn.execute("UPDATE WorkbenchRunDecisionReadModels SET header_json=? WHERE run_ref=?", (canonical_json(header), run_ref))

    def finish_prepared_decision_read_models(self, run_ref, prepared):
        """``prepared`` is ``encode_decision_read_models``' packet: the run row's one finishing update, then the
        candidate and pagination rows."""
        run_read_model = prepared["run_model"]
        self.conn.execute("UPDATE WorkbenchRunDecisionReadModels SET " +
                          ",".join(name + "_json=?" for name in _FINISHED_MODEL_FIELDS) + " WHERE run_ref=?",
                          (*(run_read_model[name + "_json"] for name in _FINISHED_MODEL_FIELDS), run_ref))
        side_batches, operation_catalog = prepared["side_batches"], prepared["operation_catalog"]
        side_operations, side_resources = prepared["side_operations"], prepared["side_resources"]
        side_resource_days, catalog_machines = prepared["side_resource_days"], prepared["catalog_machines"]
        for candidate in prepared["candidate_models"]:
            self.conn.execute("INSERT INTO WorkbenchRunCandidateReadModels(candidate_ref,run_ref," +
                self._read_columns(_CANDIDATE_MODEL_FIELDS) + ") VALUES (?,?" + ",?" * len(_CANDIDATE_MODEL_FIELDS) + ")",
                (candidate["candidate_ref"], run_ref, *(candidate[name + "_json"] for name in _CANDIDATE_MODEL_FIELDS)))
        if side_batches:
            self.conn.executemany(_SIDE_BATCH_INSERT_SQL, [(run_ref, r["side_key"], r["batch_ref"], r["batch_label"],
                r["is_overdue"], r["delay_hours"], r["finish_us"], r["status"],
                r["deferred_count"], r["unplanned_count"], r["detail_json"]) for r in side_batches])
        if operation_catalog:
            self.conn.executemany(_OP_CATALOG_INSERT_SQL, [(run_ref, r["operation_ref"], r["batch_ref"], r["batch_label"],
                r["sequence"], r["saved_machine_ref"], r["label_json"]) for r in operation_catalog])
        if side_operations:
            self.conn.executemany(_SIDE_OP_INSERT_SQL, [(run_ref, r["side_key"], r["operation_ref"], r["arranged"], r["deferred"],
                r["allocation_state"], r["is_remaining"], r["start_us"], r["end_us"], r["machine_identity"], r["operator_identity"],
                r["supplier_identity"], r["source"], r["resource_refs_json"], r["setup_hours"], r["required_hours"],
                r["arrangement_json"], r["preparation_json"]) for r in side_operations])
        if side_resources:
            self.conn.executemany(_SIDE_RESOURCE_INSERT_SQL, [(run_ref, r["side_key"], r["resource_view"],
                r["window_rows_json"], r["day_filter_summaries_json"], r["drill_bounds_json"]) for r in side_resources])
        self.conn.executemany(_SIDE_RESOURCE_DAY_INSERT_SQL, ((run_ref, r["side_key"], r["resource_view"],
            r["resource_ref"], r["group_key"], r["period_json"]) for r in side_resource_days))
        self.conn.executemany(_CATALOG_MACHINE_INSERT_SQL, ((run_ref, r["machine_ref"], r["label"])
            for r in catalog_machines))

    def insert(self, *, request_key, input_ref, normalized_input_json, revisions_json, conditions_archive_json,
               execution_json, dispositions_json, now, run_ref):
        self.conn.execute(
            "INSERT INTO WorkbenchRunJobs(run_ref,request_key,input_ref,normalized_input_json,revisions_json,"
            "conditions_archive_json,execution_json,dispositions_json,accepted_at,state)"
            f" VALUES (?,?,?,?,?,?,?,?,?,'{RunState.QUEUED.value}')",
            (run_ref, request_key, input_ref, normalized_input_json, revisions_json, conditions_archive_json,
             execution_json, dispositions_json, now))
        return run_ref

    def claim(self, run_ref, executor_ref, now) -> None:
        """The caller's write transaction has already read this run queued."""
        self.conn.execute(
            f"UPDATE WorkbenchRunJobs SET state='{RunState.RUNNING.value}',executor_ref=?,"
            "started_at=? WHERE run_ref=?", (executor_ref, now, run_ref))

    def finish_prepared(self, run_ref, result, now):
        """``result`` is the encoded receipt (``encode_result``)."""
        state, receipt_ref = result["state"], new_ref()
        self.conn.execute("INSERT INTO WorkbenchRunReceipts(receipt_ref,run_ref,state,result_json,recorded_at) VALUES (?,?,?,?,?)",
                          (receipt_ref, run_ref, state, result["result_json"], now))
        self.conn.execute(
            "UPDATE WorkbenchRunJobs SET state=?,finished_at=?,error_json=? WHERE run_ref=?",
            (state, now, result["error_json"], run_ref),
        )
        return {"state": state, "finished_at": now, "error_json": result["error_json"], "receipt_ref": receipt_ref}

    def unfinished(self, run_ref):
        where, params = ("", ()) if run_ref is None else (" AND run_ref=?", (run_ref,))
        return [dict(row) for row in self.conn.execute("SELECT " + _HEAD_COLUMNS + " FROM WorkbenchRunJobs "
            "WHERE " + enum_predicate("state", RUN_UNFINISHED_STATE_VALUES) + where + " ORDER BY accepted_at,run_ref", params)]

    def saved_catalog_machines(self, run_ref):
        return [dict(row) for row in self.conn.execute(
            "SELECT machine_ref AS ref, label FROM WorkbenchRunCatalogMachines WHERE run_ref=?", (run_ref,))]

    def unarranged_batch_operation_refs(self, run_ref: str, side_key: str, *,
                                        batch_refs: Sequence[str]) -> Dict[str, Dict[str, List[str]]]:
        grouped: Dict[str, Dict[str, List[str]]] = {}
        for batch_ref, op_ref, deferred in self.conn.execute(
            "SELECT cat.batch_ref, cat.operation_ref, s.deferred FROM WorkbenchRunOperationCatalog cat "
            "JOIN WorkbenchRunSideOperations s ON s.run_ref=cat.run_ref AND s.side_key=? AND s.operation_ref=cat.operation_ref "
            "WHERE cat.run_ref=? AND s.arranged=0 AND s.allocation_state!='completed' AND cat.batch_ref IN (SELECT value FROM json_each(?)) "
            "ORDER BY cat.batch_ref ASC, cat.operation_ref ASC", (side_key, run_ref, json.dumps(list(batch_refs)))):
            grouped.setdefault(batch_ref, {"deferred": [], "unplanned": []})["deferred" if deferred else "unplanned"].append(op_ref)
        return grouped

    def operation_catalog_labels(self, run_ref: str, operation_refs) -> Dict[str, Dict[str, Any]]:
        return {op_ref: read_stored_json(raw, dict) for op_ref, raw in self.conn.execute(
            "SELECT operation_ref, label_json FROM WorkbenchRunOperationCatalog "
            "WHERE run_ref=? AND operation_ref IN (SELECT value FROM json_each(?))", (run_ref, json.dumps(list(operation_refs))))}

    def operation_change_counts(self, run_ref, ref_side_key, sel_side_key):
        """Counts against an available reference, where every compared field is known; the caller reports an
        unavailable one without comparing."""
        row = self.conn.execute(_OP_CMP_CTE + " SELECT COUNT(*) AS total, COALESCE(SUM(adjusted),0) AS changed,"
            f" COALESCE(SUM(CASE WHEN {_MACHINE_CHANGED_SQL} THEN 1 ELSE 0 END),0) AS machines"
            f" FROM op_cmp WHERE {_ACTIVE_OP_CMP_SQL}",
            {"run_ref": run_ref, "ref_side": ref_side_key, "sel_side": sel_side_key, "ref_avail": 1}).fetchone()
        return dict(row)

    def supporting_operation_refs(
        self, run_ref: str, ref_side_key: str, sel_side_key: str, *, metric: str
    ) -> List[Tuple[str, bool, str]]:
        """Up to 3 operations, in permanent-ref order, backing ``operation_change_counts``' ``metric`` against an
        available reference: each counted change arranged on at least one side, with whether the selected side holds
        that arrangement (else the reference does), plus that side's arrangement JSON."""
        machine = " AND " + _MACHINE_CHANGED_SQL if metric == "machine_change_count" else ""
        return [
            (ref, selected == 1, arr_json)
            for ref, selected, arr_json in self.conn.execute(
                _OP_CMP_CTE
                + " SELECT operation_ref, a_arr,"
                " CASE WHEN a_arr=1 THEN a_arr_json ELSE b_arr_json END"
                f" FROM op_cmp WHERE {_ACTIVE_OP_CMP_SQL} AND adjusted=1{machine}"
                " ORDER BY operation_ref LIMIT 3",
                {"run_ref": run_ref, "ref_side": ref_side_key, "sel_side": sel_side_key, "ref_avail": 1},
            )
        ]

    def side_operation_bounds_us(
        self, run_ref: str, side_key: str, operation_refs: List[str]
    ) -> Dict[str, Tuple[int, int]]:
        """Point lookup of arranged interval bounds in microseconds by ``(run_ref, side_key, operation_ref)``."""
        return {
            op_ref: (start_us, end_us)
            for op_ref, start_us, end_us in self.conn.execute(
                "SELECT operation_ref, start_us, end_us FROM WorkbenchRunSideOperations "
                "WHERE run_ref=? AND side_key=? AND operation_ref IN (SELECT value FROM json_each(?))",
                (run_ref, side_key, json.dumps(operation_refs)),
            )
        }

    def _rows(self, sql, params) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.conn.execute(sql, params)]

    def _page(self, select_sql, count_sql, params, *, offset: int, limit: int) -> Tuple[List[Dict[str, Any]], int]:
        total = self.conn.execute(count_sql, params).fetchone()[0]
        if total == 0 or offset >= total:
            return [], total
        return self._rows(select_sql + _PAGE_SQL, {**params, "limit": limit, "offset": offset}), total

    @staticmethod
    def _batch_cmp_query(filters, params) -> Tuple[str, str]:
        batch_ref = filters["batch_ref"]
        if batch_ref is not None:
            params["batch_scope"] = batch_ref
            cte = _ONE_BATCH_CMP_CTE
        else:
            cte = _BATCH_CMP_CTE
        return cte, _batch_where_sql(filters, params)

    @staticmethod
    def _op_cmp_query(filters, params) -> Tuple[str, str]:
        batch_ref = filters["batch_ref"]
        if batch_ref is not None:
            params["batch_scope"] = batch_ref
            cte = _ONE_BATCH_OP_CMP_CTE
        else:
            cte = _OP_CMP_CTE
        return cte, _op_where_sql(filters, params)

    def page_side_batches(self, run_ref, ref_side_key, sel_side_key, *, ref_avail: bool, filters, offset: int, limit: int):
        """One page of the batch comparison in ``filters``, in their order, and the filtered total."""
        params = _side_params(run_ref, ref_side_key, sel_side_key, ref_avail)
        cte, where_sql = self._batch_cmp_query(filters, params)
        order_sql = " ORDER BY " + _batch_order_sql(filters["sort"], _direction(filters))
        return self._page(cte + " SELECT * FROM batch_cmp" + where_sql + order_sql,
                          cte + " SELECT COUNT(*) FROM batch_cmp" + where_sql, params, offset=offset, limit=limit)

    def side_batch_rows(self, run_ref, ref_side_key, sel_side_key, *, ref_avail: bool, filters) -> List[Dict[str, Any]]:
        """Every batch comparison row in ``filters``, in their order: what an export writes, without counting them."""
        params = _side_params(run_ref, ref_side_key, sel_side_key, ref_avail)
        cte, where_sql = self._batch_cmp_query(filters, params)
        return self._rows(cte + " SELECT * FROM batch_cmp" + where_sql
                          + " ORDER BY " + _batch_order_sql(filters["sort"], _direction(filters)), params)

    def side_batch_comparison(self, run_ref, ref_side_key, sel_side_key, *, ref_avail: bool, batch_ref: str) -> Dict[str, Any]:
        """One admitted batch's comparison row (``page_side_batches``' row), its operations and both side rows read by
        ``(run_ref, side_key, batch_ref)``; every side saved a row per admitted batch."""
        params = {**_side_params(run_ref, ref_side_key, sel_side_key, ref_avail), "batch_scope": batch_ref}
        return dict(self.conn.execute(_ONE_BATCH_CMP_CTE + " SELECT * FROM batch_cmp", params).fetchone())

    def page_side_operations(self, run_ref, ref_side_key, sel_side_key, *, ref_avail: bool, filters, offset: int, limit: int):
        """One page of the operation comparison in ``filters``, in their order, and the filtered total."""
        params = _side_params(run_ref, ref_side_key, sel_side_key, ref_avail)
        cte, where_sql = self._op_cmp_query(filters, params)
        order_sql = " ORDER BY " + _op_order_sql(filters["sort"], _direction(filters))
        return self._page(cte + " SELECT * FROM op_cmp" + where_sql + order_sql,
                          cte + " SELECT COUNT(*) FROM op_cmp" + where_sql, params, offset=offset, limit=limit)

    def side_operation_rows(self, run_ref, ref_side_key, sel_side_key, *, ref_avail: bool, filters) -> List[Dict[str, Any]]:
        """Every operation comparison row in ``filters``, in their order: what an export writes, without counting them."""
        params = _side_params(run_ref, ref_side_key, sel_side_key, ref_avail)
        cte, where_sql = self._op_cmp_query(filters, params)
        return self._rows(cte + " SELECT * FROM op_cmp" + where_sql
                          + " ORDER BY " + _op_order_sql(filters["sort"], _direction(filters)), params)

    def page_preparation_operations(self, run_ref, ref_side_key, sel_side_key, *, filters, offset: int, limit: int):
        """One page of the preparation requirements in ``filters``, in their order, and the filtered total."""
        params = {"run_ref": run_ref, "ref_side": ref_side_key, "sel_side": sel_side_key}
        join_where = _prep_join_where_sql(filters, params)
        order_sql = " ORDER BY " + _prep_order_sql(filters["sort"], _direction(filters))
        return self._page(_PREP_SELECT_SQL + join_where + order_sql, "SELECT COUNT(*)" + join_where, params,
                          offset=offset, limit=limit)

    def preparation_operation_rows(self, run_ref, ref_side_key, sel_side_key, *, filters) -> List[Dict[str, Any]]:
        """Every preparation requirement in ``filters``, in their order: what an export writes, without counting them."""
        params = {"run_ref": run_ref, "ref_side": ref_side_key, "sel_side": sel_side_key}
        join_where = _prep_join_where_sql(filters, params)
        return self._rows(_PREP_SELECT_SQL + join_where + " ORDER BY " + _prep_order_sql(filters["sort"], _direction(filters)),
                          params)
