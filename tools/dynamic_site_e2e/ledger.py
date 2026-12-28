"""Final reconciliation of all persisted tables and decision process read models, read only via a single
``database.as_uri() + "?mode=ro"`` connection after the site has stopped (safe for ``#`` in directory paths)."""

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from core.models.content import read_stored_json
from core.models.duration import admit_work_us
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_template_lineage import operation_code
from core.models.workbench_terms import SCOPE_MEMBER_KIND_LABELS, SEARCH_STAGE_LABELS
from data.repositories.schedule_repo import stored_instants
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from web.sample_suite.sample_constraint_checks import require
from web.sample_suite.sample_exports import boolean_str

from .facts import FieldChanges
from .invariants import MergedGroupKey
from .readouts import SOURCE_KINDS, norm_cell
from .report import Summary

_EPOCH = datetime(1970, 1, 1)
#: Schedule 41 列中除自增 id、内部 op_id、写入时间戳 created_at 外的全部 38 个可映射业务列。
_SCHEDULE_BUSINESS_COLUMNS: Tuple[str, ...] = (
    "version",
    "task_ref",
    "operation_ref",
    "op_code",
    "batch_id",
    "batch_priority",
    "seq",
    "op_type_name",
    "op_type_ref",
    "op_type_label",
    "source",
    "start_time",
    "end_time",
    "start_us",
    "end_us",
    "is_point_event",
    "setup_us",
    "unit_us",
    "quantity",
    "remaining_quantity",
    "batch_quantity",
    "quantity_basis",
    "machine_id",
    "machine_ref",
    "machine_label",
    "operator_id",
    "operator_ref",
    "operator_label",
    "supplier_id",
    "supplier_ref",
    "supplier_label",
    "retention_reason",
    "basis_kind",
    "entry_report_ref",
    "exit_report_ref",
    "pause_ref",
    "continuation_report_ref",
    "first_actual_start_us",
)


def open_readonly_db(database: Path) -> sqlite3.Connection:
    """Open ``database`` read-only via percent-encoded ``file://`` URI so ``#`` or ``?`` in paths never breaks."""
    return sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)


def _scalar(conn: sqlite3.Connection, sql: str, *args: Any) -> Any:
    return conn.execute(sql, args).fetchone()[0]


def _microseconds(moment: datetime) -> int:
    return (moment - _EPOCH) // timedelta(microseconds=1)


def _versions(conn: sqlite3.Connection, plans: Sequence[Dict[str, Any]], counts: List[int]) -> None:
    history = conn.execute("SELECT version, plan_ref, source_kind, op_count FROM ScheduleHistory ORDER BY version")
    require(
        history.fetchall()
        == [
            (index + 1, plan["plan"]["plan_ref"], kind, count)
            for index, (plan, kind, count) in enumerate(zip(plans, SOURCE_KINDS, counts))
        ],
        "ScheduleHistory 的版本、来源或工序数与三次采用对不上。",
    )
    rows = dict(conn.execute("SELECT version, count(*) FROM Schedule GROUP BY version").fetchall())
    require(rows == {index + 1: count for index, count in enumerate(counts)}, f"Schedule 各版本行数不符：{rows}")


def _v3_schedule_rows(
    conn: sqlite3.Connection,
    v3: Mapping[str, Any],
    blueprint: Mapping[str, Any],
    changes: FieldChanges,
) -> int:
    """Reconcile all 38 business columns of every v3 ``Schedule`` row (including withdrawn batch) against pre-withdrawal
    snapshots, blueprint standards, and field facts."""
    ddl_cols = [row[1] for row in conn.execute("PRAGMA table_info(Schedule)").fetchall()]
    require(
        len(ddl_cols) == 41 and set(ddl_cols) - {"id", "op_id", "created_at"} == set(_SCHEDULE_BUSINESS_COLUMNS),
        f"Schedule DDL 列集与对账白名单不一致：{len(ddl_cols)} 列",
    )
    v3_doc = v3["document"]["data"]
    v3_tasks = v3_doc["tasks"]
    cand_by_op = {row["operation_ref"]: row for row in v3["candidate"]["workspace"]["data"]["tasks"]}
    res_code = {(r["kind"], r["ref"]): r["business_code"] for r in v3_doc["resources"]}
    batch_priority = {b["business_code"]: b["fields"]["priority"] for b in blueprint["batches"]}
    batch_priority[changes.urgent["business_code"]] = "critical"
    batch_part = {b["business_code"]: b["part_code"] for b in blueprint["batches"]}
    batch_part[changes.urgent["business_code"]] = changes.urgent["part_code"]
    part_ops = {(p["business_code"], op["seq"]): op for p in blueprint["parts"] for op in p["operations"]}
    closed_by_op = {fact.operation_ref: fact for fact in changes.closed_facts}
    open_tail = changes.open_tail_fact

    expected_by_op: Dict[str, Tuple[Any, ...]] = {}
    for task in v3_tasks:
        op_ref = task["operation_ref"]
        cand = cand_by_op[op_ref]
        bp_op = part_ops[batch_part[task["batch_id"]], task["sequence"]]
        start_time, end_time, start_us, end_us, is_point = stored_instants(
            datetime.fromisoformat(task["start"]), datetime.fromisoformat(task["end"])
        )
        if bp_op["source"] == "internal":
            setup_us: Optional[int] = admit_work_us(bp_op["setup_hours"], field="setup_hours", label="准备工时")
            unit_us: Optional[int] = admit_work_us(bp_op["unit_hours"], field="unit_hours", label="单件工时")
        else:
            setup_us, unit_us = None, None
        fact = closed_by_op.get(op_ref)
        if fact is None:
            basis_kind, entry_ref, exit_ref, pause_ref, continuation_ref, first_actual_us = (
                "planned",
                None,
                None,
                None,
                None,
                None,
            )
        elif fact.kind in ("complete", "other_machine"):
            basis_kind = "execution_seed"
            entry_ref = fact.report_ref
            exit_ref = fact.report_ref
            pause_ref = None
            continuation_ref = None
            first_actual_us = None
        elif fact.kind == "continuation":
            basis_kind = "planned"
            entry_ref = None
            exit_ref = None
            pause_ref = None
            continuation_ref = open_tail.report_ref
            first_actual_us = _microseconds(fact.actual_start)
        else:
            basis_kind = "planned"
            entry_ref = None
            exit_ref = None
            pause_ref = changes.pause_ref
            continuation_ref = None
            first_actual_us = _microseconds(fact.actual_start)
        m_ref, o_ref, s_ref = task["machine_ref"], task["operator_ref"], task["supplier_ref"]
        expected_by_op[op_ref] = (
            3,
            task["task_ref"],
            op_ref,
            operation_code(task["batch_id"], task["sequence"]),
            task["batch_id"],
            batch_priority[task["batch_id"]],
            task["sequence"],
            task["process_label"],
            cand["process_type_ref"],
            cand["process_type_label"],
            task["source"],
            start_time,
            end_time,
            start_us,
            end_us,
            is_point,
            setup_us,
            unit_us,
            task["quantity"],
            task["remaining_quantity"],
            task["batch_quantity"],
            task["quantity_basis"],
            None if m_ref is None else res_code["machine", m_ref],
            m_ref,
            task["machine_label"],
            None if o_ref is None else res_code["operator", o_ref],
            o_ref,
            task["operator_label"],
            None if s_ref is None else res_code["supplier", s_ref],
            s_ref,
            task["supplier_label"],
            task["retention_reason"],
            basis_kind,
            entry_ref,
            exit_ref,
            pause_ref,
            continuation_ref,
            first_actual_us,
        )

    sql = "SELECT " + ", ".join(_SCHEDULE_BUSINESS_COLUMNS) + " FROM Schedule WHERE version = 3"
    actual_rows = conn.execute(sql).fetchall()
    actual_by_op = {row[2]: row for row in actual_rows}
    require(
        len(actual_rows) == len(actual_by_op) == len(expected_by_op) and actual_by_op.keys() == expected_by_op.keys(),
        f"v3 Schedule 历史行全集或唯一数不符：库 {len(actual_rows)} / 唯一 {len(actual_by_op)} / 应 {len(expected_by_op)}",
    )
    for op_ref, exp_row in expected_by_op.items():
        act_row = actual_by_op[op_ref]
        if act_row != exp_row:
            diffs = [
                f"{col}: 库={a!r} != 应={e!r}"
                for col, a, e in zip(_SCHEDULE_BUSINESS_COLUMNS, act_row, exp_row)
                if a != e
            ]
            require(False, f"v3 Schedule 工序 {op_ref} 历史业务字段差异：{'；'.join(diffs)}")
    return len(actual_rows)


def _batches_and_quantities(
    conn: sqlite3.Connection,
    built: Mapping[str, int],
    seed: Mapping[str, Any],
    urgent: Mapping[str, Any],
) -> Tuple[Counter, List[int]]:
    """Verify Batches, BatchOperations, and all 9 columns of ScheduleVersionBatches across v1/v2/v3."""
    blueprint = seed["blueprint"]
    batch_refs = seed["refs"]["batch"]
    parts_by_code = {part["business_code"]: part for part in blueprint["parts"]}
    batch_total = built["Batches"] + 1
    require(
        (_scalar(conn, "SELECT count(*) FROM Batches"), _scalar(conn, "SELECT count(*) FROM BatchOperations"))
        == (batch_total, built["BatchOperations"] + len(urgent["operation_refs"])),
        "批次或工序总数不是样板数加急件。",
    )
    bp_qty = {row["business_code"]: row["fields"]["quantity"] for row in blueprint["batches"]}
    v3_qty = {**bp_qty, urgent["business_code"]: urgent["quantity"]}
    db_batches = dict(conn.execute("SELECT batch_id, quantity FROM Batches").fetchall())
    require(db_batches == v3_qty, "Batches 表逐批件数与蓝图加急件不一致。")

    bp_heads = {
        row["business_code"]: (
            batch_refs[row["business_code"]],
            row["business_code"],
            None,
            row["part_code"],
            parts_by_code[row["part_code"]]["label"],
            row["fields"]["quantity"],
            row["fields"]["due_date"],
            row["fields"]["priority"],
        )
        for row in blueprint["batches"]
    }
    v3_heads = {
        **bp_heads,
        urgent["business_code"]: (
            urgent["batch_ref"],
            urgent["business_code"],
            None,
            urgent["part_code"],
            parts_by_code[urgent["part_code"]]["label"],
            urgent["quantity"],
            urgent["due_date"],
            "critical",
        ),
    }

    version_pieces: List[int] = []
    for version, heads in ((1, bp_heads), (2, bp_heads), (3, v3_heads)):
        rows = conn.execute(
            "SELECT version, batch_ref, batch_id, plan_code, part_no, part_name, quantity, due_date, priority "
            "FROM ScheduleVersionBatches WHERE version = ?",
            (version,),
        ).fetchall()
        actual = {row[2]: row for row in rows}
        expected = {batch_id: (version, *vals) for batch_id, vals in heads.items()}
        require(
            len(rows) == len(actual) == len(expected) and actual == expected,
            f"v{version} ScheduleVersionBatches 全部 9 列归档核对不符：库 {len(rows)} / 应 {len(expected)}",
        )
        version_pieces.append(sum(row[6] for row in rows))

    priorities = Counter(vals[7] for vals in v3_heads.values())
    return priorities, version_pieces


def _frozen_segments(conn: sqlite3.Connection, seed: Mapping[str, Any], changes: FieldChanges) -> List[int]:
    """ScheduleFrozenSegments holds only reported actual history segments with segment_index and frozen labels: v1=0, v2=4, v3=4."""
    blueprint = seed["blueprint"]
    refs = seed["refs"]
    machine_labels = {refs["machine"][m["business_code"]]: m["label"] for m in blueprint["resources"]["machines"]}
    operator_labels = {refs["operator"][o["business_code"]]: o["label"] for o in blueprint["resources"]["operators"]}
    expected_rows = sorted(
        (
            fact.operation_ref,
            0,
            _microseconds(fact.actual_start),
            _microseconds(fact.actual_end),
            fact.machine_ref,
            machine_labels[fact.machine_ref],
            fact.operator_ref,
            operator_labels[fact.operator_ref],
            fact.report_ref,
        )
        for fact in changes.closed_facts
    )
    counts: List[int] = []
    for version in (1, 2, 3):
        rows = sorted(
            conn.execute(
                "SELECT operation_ref, segment_index, start_us, end_us, machine_ref, machine_label, "
                "operator_ref, operator_label, report_ref "
                "FROM ScheduleFrozenSegments WHERE version = ?",
                (version,),
            ).fetchall()
        )
        counts.append(len(rows))
        if version == 1:
            require(rows == [], f"v1 不应有冻结实绩段：{rows}")
        else:
            require(rows == expected_rows, f"v{version} ScheduleFrozenSegments 完整字段与 4 笔报工历史段不符：{rows}")
    return counts


def _critical_chains(conn: sqlite3.Connection, gantt_graph: Mapping[str, Any]) -> int:
    """ScheduleCriticalChain has 3 frozen versions and v3 matches the Gantt API critical tasks & edges."""
    rows = conn.execute(
        "SELECT version, critical_task_refs_json, critical_edges_json FROM ScheduleCriticalChain ORDER BY version"
    ).fetchall()
    require([row[0] for row in rows] == [1, 2, 3], f"ScheduleCriticalChain 版本不完整：{[row[0] for row in rows]}")
    _v3, task_refs_json, edges_json = rows[-1]
    require(
        json.loads(task_refs_json) == gantt_graph["critical_task_refs"]
        and json.loads(edges_json) == gantt_graph["critical_edges"],
        "v3 ScheduleCriticalChain 冻结 JSON 与甘特接口关键链不一致。",
    )
    return len(rows)


def _external_contexts(
    conn: sqlite3.Connection,
    merged_external_groups: Mapping[MergedGroupKey, str],
) -> int:
    """BatchExternalContexts merged rows match the blueprint's 12 merged group instances (27 members)."""
    rows = conn.execute(
        "SELECT o.batch_id, r.ref, c.group_ref, c.merge_mode "
        "FROM BatchExternalContexts c "
        "JOIN BatchOperations o ON o.id = c.operation_id "
        "JOIN WorkbenchPlanSourceRefs r ON r.source_key = CAST(o.id AS TEXT) AND r.active = 1"
    ).fetchall()
    db_groups: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    for batch_id, op_ref, group_ref, merge_mode in rows:
        if merge_mode == "merged":
            require(group_ref is not None, f"合并外协上下文缺少 group_ref：{op_ref}")
            db_groups[batch_id, group_ref].add(op_ref)
        else:
            require(group_ref is None, f"单道外协上下文不应带 group_ref：{op_ref} ({merge_mode})")
    expected_groups: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    for (batch_id, op_ref), gkey in merged_external_groups.items():
        expected_groups[batch_id, gkey].add(op_ref)
    db_partition = {(b, frozenset(ops)) for (b, _), ops in db_groups.items()}
    exp_partition = {(b, frozenset(ops)) for (b, _), ops in expected_groups.items()}
    require(
        db_partition == exp_partition,
        f"BatchExternalContexts 合并外协组与蓝图不一致：库 {len(db_partition)} 组 / 蓝图 {len(exp_partition)} 组",
    )
    return sum(len(ops) for ops in db_groups.values())


def _reports(conn: sqlite3.Connection, changes: FieldChanges, v1_plan_ref: str) -> int:
    """The five reports as submitted (four closed plus one open continuation tail), reconciling ``report_ref``
    and exact Decimal ``effective_processing_hours``."""
    raw_rows = conn.execute(
        "SELECT report_ref, operation_ref, recorded_against_task_ref, recorded_against_plan_ref, completed_quantity,"
        " effective_processing_hours, actual_start, actual_end, actual_machine_ref, actual_operator_ref"
        " FROM WorkbenchProductionReports WHERE voided = 0"
    ).fetchall()
    actual = sorted(
        (
            r[0],
            r[1],
            r[2],
            r[3],
            r[4],
            None if r[5] is None else Decimal(r[5]),
            r[6],
            r[7],
            r[8],
            r[9],
        )
        for r in raw_rows
    )
    expected = sorted(
        (
            fact.report_ref,
            fact.operation_ref,
            fact.task_ref,
            v1_plan_ref,
            fact.quantity,
            fact.effective_hours,
            fact.actual_start.isoformat(),
            None if fact.actual_end is None else fact.actual_end.isoformat(),
            fact.machine_ref,
            fact.operator_ref,
        )
        for fact in changes.facts
    )
    require(actual == expected, f"报工台账与提交的 5 笔报工（含开放尾单、report_ref 与两位小数工时）对不上：{actual}")
    wip = changes.fact("continuation")
    paused = changes.fact("paused")
    estimates = conn.execute("SELECT operation_ref, estimated_finish_at FROM OperationFinishEstimates").fetchall()
    pauses = conn.execute(
        "SELECT pause_ref, operation_ref, paused_at FROM OperationExecutionPauses WHERE closed_kind IS NULL"
    ).fetchall()
    require(
        estimates == [(wip.operation_ref, changes.finish_estimate.isoformat())]
        and pauses == [(changes.pause_ref, paused.operation_ref, changes.paused_at.isoformat())],
        f"预计完工或未关闭暂停台账不符：{estimates} / {pauses}",
    )
    return len(actual)


def _downtimes_and_active_clearance(
    conn: sqlite3.Connection,
    blueprint: Mapping[str, Any],
    downtimes: Sequence[Mapping[str, Any]],
    withdrawn_batch_id: str,
) -> int:
    """Verify 4 blueprint + 2 new = 6 active downtimes, and zero overlap on currently active (non-withdrawn) v3 rows."""
    active_rows = conn.execute(
        "SELECT machine_id, start_us, end_us FROM MachineDowntimes WHERE status = 'active'"
    ).fetchall()
    sample = len(blueprint["machine_downtimes"])
    require(
        len(active_rows) == sample + len(downtimes),
        f"生效停机不是样板 {sample} 条 + 新增 {len(downtimes)} 条：{len(active_rows)}",
    )
    for dt in downtimes:
        created = conn.execute(
            "SELECT d.status, e.ref, d.start_us, d.end_us FROM MachineDowntimes d"
            " JOIN WorkbenchEntityRefs e ON e.kind = 'machine' AND e.entity_key = d.machine_id AND e.active = 1"
            " WHERE d.downtime_ref = ?",
            (dt["downtime_ref"],),
        ).fetchall()
        require(
            created == [("active", dt["machine_ref"], _microseconds(dt["start"]), _microseconds(dt["end"]))],
            f"新增停机 {dt['downtime_ref']} 的设备、起止或状态与登记不符：{created}",
        )
    # 停服零冲突限定当前在用范围：排除已撤出批次的 v3 历史行（v3 历史保留其与停机 #2 的原碰撞）。
    by_machine: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    for m_id, s_us, e_us in active_rows:
        by_machine[m_id].append((s_us, e_us))
    v3_active_planned = conn.execute(
        "SELECT batch_id, seq, machine_id, start_us, end_us FROM Schedule "
        "WHERE version = 3 AND source = 'internal' AND basis_kind = 'planned' AND is_point_event = 0 "
        "AND batch_id != ?",
        (withdrawn_batch_id,),
    ).fetchall()
    for batch_id, seq, m_id, s_us, e_us in v3_active_planned:
        for dt_s, dt_e in by_machine.get(m_id, ()):
            require(
                e_us <= dt_s or s_us >= dt_e,
                f"当前在用 v3 计划行与有效停机仍有碰撞：{batch_id}#{seq} on {m_id} ({s_us}~{e_us} vs {dt_s}~{dt_e})",
            )
    return len(active_rows)


def _outsourcing_and_withdrawal(
    conn: sqlite3.Connection,
    outsourcing: Mapping[str, Any],
    withdrawal: Mapping[str, Any],
) -> None:
    """Verify Outsourcing 1/1/1 rows and ScheduleBatchWithdrawals 1 row."""
    receipts = conn.execute(
        "SELECT outsourcing_ref, target_kind, batch_ref, supplier_ref, confirmed_state, sent, planned "
        "FROM WorkbenchOutsourcingReceipts"
    ).fetchall()
    members = conn.execute("SELECT outsourcing_ref, operation_ref FROM WorkbenchOutsourcingMembers").fetchall()
    facts = conn.execute("SELECT outsourcing_ref, sequence, confirmed_state FROM WorkbenchOutsourcingFacts").fetchall()
    require(
        receipts
        == [
            (
                outsourcing["outsourcing_ref"],
                "single",
                outsourcing["batch_ref"],
                outsourcing["supplier_ref"],
                "in_transit",
                outsourcing["sent"],
                outsourcing["planned"],
            )
        ]
        and members == [(outsourcing["outsourcing_ref"], outsourcing["operation_ref"])]
        and facts == [(outsourcing["outsourcing_ref"], 1, "in_transit")],
        f"外协持久化台账不是 1/1/1 或内容不符：{receipts} / {members} / {facts}",
    )
    withdrawals = conn.execute("SELECT version, batch_ref, batch_id FROM ScheduleBatchWithdrawals").fetchall()
    require(
        withdrawals == [(3, withdrawal["batch_ref"], withdrawal["batch_id"])],
        f"ScheduleBatchWithdrawals 撤出记录不符：{withdrawals}",
    )


def _decision_process_model(
    conn: sqlite3.Connection,
    run_ref: str,
    readout: Mapping[str, Any],
) -> int:
    """Reconcile exported ``目标预算``, ``搜索阶段``, ``进步事件``, ``评价范围`` and ``范围成员`` sheets directly
    against DB ``process_json`` and catalog labels."""
    conn.row_factory = sqlite3.Row
    repo = WorkbenchRunRepository(conn)
    model = repo.decision_read_model(run_ref, ("process",))
    require(model is not None and model["process_json"] is not None, f"只读库缺少决策过程模型：{run_ref}")
    assert model is not None
    process = read_stored_json(model["process_json"], dict)
    scopes = process["scopes"]
    targets = process["targets"]
    expected_budgets: Dict[str, Tuple[Any, ...]] = {}
    expected_stages: Dict[Tuple[str, str], Tuple[Any, ...]] = {}
    expected_progress: Dict[str, List[Tuple[Any, ...]]] = {}
    for name in process["target_objectives"]:
        spec = OBJECTIVE_SPECS[name]
        dir_label = spec.process_label
        target = targets[name]
        expected_budgets[dir_label] = (
            target["allotted_decodes"],
            target["consumed_decodes"],
            target["first_improvement_seq"],
            target["last_improvement_seq"],
            target["event_total_count"],
        )
        require(
            sum(st["decodes"] for st in target["stages"]) == target["consumed_decodes"],
            f"只读库 process_json 方向 {name} 阶段尝试次数之和不等于 consumed_decodes。",
        )
        for st in target["stages"]:
            key = (dir_label, SEARCH_STAGE_LABELS[st["phase"]])
            require(key not in expected_stages, f"只读库 process_json 存在重复阶段：{key}")
            expected_stages[key] = (st["first_seq"], st["last_seq"], st["decodes"], st["improvements"])
        primary_idx = target["field_order"].index(spec.metric_keys[0])
        expected_progress[dir_label] = [
            tuple(
                norm_cell(v)
                for v in (
                    dir_label,
                    pt["seq"],
                    SEARCH_STAGE_LABELS[pt["phase"]],
                    pt["scope_ref"],
                    pt["score"][primary_idx] if scopes[pt["scope_ref"]]["components_known"] else None,
                    *(pt["score"][i] if i < len(pt["score"]) else None for i in range(6)),
                )
            )
            for pt in target["points"]
        ]
    require(
        readout["exported_budgets"] == expected_budgets,
        "决策 XLSX “目标预算”与只读库 process_json.targets 不一致。",
    )
    require(
        readout["exported_stages"] == expected_stages,
        "决策 XLSX “搜索阶段”与只读库 process_json.targets.stages 不一致。",
    )
    require(
        readout["exported_progress"] == expected_progress,
        "决策 XLSX “进步事件”与只读库 process_json.targets.points 不一致。",
    )

    scope_op_refs = {ref for scope in scopes.values() for ref in scope["scheduled_operation_refs"]}
    op_labels = repo.operation_catalog_labels(run_ref, scope_op_refs) if scope_op_refs else {}
    require(
        set(op_labels.keys()) == scope_op_refs,
        f"只读库工序目录缺少评价范围成员标签：{len(op_labels)} / {len(scope_op_refs)}",
    )
    batch_labels = repo.side_batch_labels(run_ref, readout["selected_candidate_ref"])

    expected_scopes = sorted(
        (
            scope_ref,
            boolean_str(sc["components_known"]),
            boolean_str(sc["is_complete"]),
            len(sc["scheduled_operation_refs"]),
            len(sc["complete_batch_refs"]),
        )
        for scope_ref, sc in scopes.items()
    )
    require(
        sorted(readout["exported_scopes"]) == expected_scopes,
        "决策 XLSX “评价范围”与只读库 process_json 不一致。",
    )
    expected_members: List[Tuple[Any, ...]] = []
    for scope_ref, sc in scopes.items():
        for index, member in enumerate(sc["scheduled_operation_refs"], 1):
            label = op_labels[member]
            expected_members.append(
                (
                    scope_ref,
                    SCOPE_MEMBER_KIND_LABELS["scheduled_operation"],
                    index,
                    label["batch_label"],
                    label["sequence"],
                    label["process_label"],
                )
            )
        for index, member in enumerate(sc["complete_batch_refs"], 1):
            expected_members.append(
                (
                    scope_ref,
                    SCOPE_MEMBER_KIND_LABELS["complete_batch"],
                    index,
                    batch_labels[member],
                    None,
                    None,
                )
            )
    require(
        sorted(readout["exported_members"], key=lambda r: (r[0], r[1], r[2]))
        == sorted(expected_members, key=lambda r: (r[0], r[1], r[2])),
        f"决策 XLSX “范围成员”与只读库 process_json 不一致：{len(readout['exported_members'])} / {len(expected_members)}",
    )
    return len(expected_members)


def reconcile_ledger(
    summary: Summary,
    database: Path,
    built: Mapping[str, int],
    seed: Mapping[str, Any],
    plans: Sequence[Dict[str, Any]],
    changes: FieldChanges,
    downtimes: Sequence[Mapping[str, Any]],
    merged_external_groups: Mapping[MergedGroupKey, str],
    readout: Mapping[str, Any],
    closure: Mapping[str, Any],
) -> None:
    """Reconcile all persisted tables + decision process read model via one read-only SQLite connection."""
    blueprint = seed["blueprint"]
    with summary.step("对账", "停服只读核验全表账本 + 决策过程模型") as facts:
        counts = [plan["document"]["data"]["task_count"] for plan in plans]
        v1, _v2, v3 = plans
        with closing(open_readonly_db(database)) as conn:
            _versions(conn, plans, counts)
            v3_full_rows = _v3_schedule_rows(conn, v3, blueprint, changes)
            priorities, version_pieces = _batches_and_quantities(conn, built, seed, changes.urgent)
            frozen_counts = _frozen_segments(conn, seed, changes)
            chain_count = _critical_chains(conn, readout["gantt_graph"])
            ext_members = _external_contexts(conn, merged_external_groups)
            reports = _reports(conn, changes, v1["plan"]["plan_ref"])
            active_dts = _downtimes_and_active_clearance(conn, blueprint, downtimes, closure["withdrawal"]["batch_id"])
            _outsourcing_and_withdrawal(conn, closure["outsourcing"], closure["withdrawal"])
            runs = conn.execute("SELECT run_ref, state, run_seq FROM WorkbenchRunJobs ORDER BY run_seq").fetchall()
            require(
                [ref for ref, _state, _seq in runs] == [v1["run"]["run_ref"], v3["run"]["run_ref"]]
                and [seq for _ref, _state, seq in runs] == [1, 2]
                and all(state in ("complete", "partial") for _ref, state, _seq in runs),
                f"排产运行记录不符：{runs}",
            )
            scope_members = _decision_process_model(conn, v3["run"]["run_ref"], readout)
        facts.append(
            "排程行 {}(v3全38列{}行) 件数 {}".format(
                "/".join(map(str, counts)), v3_full_rows, "/".join(map(str, version_pieces))
            )
        )
        facts.append(
            "冻结段 {} 关键链{} 外协成员{} 范围成员{}".format(
                "/".join(map(str, frozen_counts)), chain_count, ext_members, scope_members
            )
        )
        facts.append(
            "v3批次{}(critical {}) 报工{} 停机{} 外协1/1/1 撤批1 运行{}".format(
                sum(priorities.values()), priorities["critical"], reports, active_dts, len(runs)
            )
        )
