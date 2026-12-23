"""Final reconciliation of the persisted tables, read only (``mode=ro``) after the site has stopped."""

import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from web.bootstrap.sample_constraint_checks import require

from .facts import FieldChanges
from .readouts import SOURCE_KINDS
from .report import Summary

_EPOCH = datetime(1970, 1, 1)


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


def _batches(
    conn: sqlite3.Connection, built: Mapping[str, int], blueprint: Mapping[str, Any], urgent: Mapping[str, Any]
) -> Counter:
    """v3's batch scope is the sample's batches plus the urgent one, a critical batch of the part the probe chose."""
    batch_total = built["Batches"] + 1
    require(
        (_scalar(conn, "SELECT count(*) FROM Batches"), _scalar(conn, "SELECT count(*) FROM BatchOperations"))
        == (batch_total, built["BatchOperations"] + len(urgent["operation_refs"])),
        "批次或工序总数不是样板数加急件。",
    )
    part_no = _scalar(
        conn,
        "SELECT entity_key FROM WorkbenchEntityRefs WHERE ref = ? AND kind = 'part' AND active = 1",
        urgent["part_ref"],
    )
    scope = conn.execute(
        "SELECT batch_ref, batch_id, part_no, priority FROM ScheduleVersionBatches WHERE version = 3"
    ).fetchall()
    priorities = Counter(row[3] for row in scope)
    expected = Counter(row["fields"]["priority"] for row in blueprint["batches"]) + Counter(critical=1)
    require(
        len(scope) == batch_total
        and priorities == expected
        and (urgent["batch_ref"], urgent["business_code"], part_no, "critical") in scope,
        f"v3 的批次范围不是样板批次加急件：{len(scope)} 批 {dict(priorities)}",
    )
    return priorities


def _reports(conn: sqlite3.Connection, changes: FieldChanges, v1_plan_ref: str) -> int:
    """The four reports as submitted, each recorded against its v1 task and plan with its operator."""
    reports = sorted(
        conn.execute(
            "SELECT operation_ref, recorded_against_task_ref, recorded_against_plan_ref, completed_quantity, actual_start,"
            " actual_end, actual_machine_ref, actual_operator_ref FROM WorkbenchProductionReports WHERE voided = 0"
        ).fetchall()
    )
    require(
        reports
        == sorted(
            (
                fact.operation_ref,
                fact.task_ref,
                v1_plan_ref,
                fact.quantity,
                fact.actual_start.isoformat(),
                fact.actual_end.isoformat(),
                fact.machine_ref,
                fact.operator_ref,
            )
            for fact in changes.facts
        ),
        f"报工台账与提交的 4 笔报工对不上：{reports}",
    )
    wip = changes.fact("continuation")
    paused = changes.fact("paused")
    estimates = conn.execute("SELECT operation_ref, estimated_finish_at FROM OperationFinishEstimates").fetchall()
    pauses = conn.execute(
        "SELECT operation_ref, paused_at FROM OperationExecutionPauses WHERE closed_kind IS NULL"
    ).fetchall()
    require(
        estimates == [(wip.operation_ref, changes.finish_estimate.isoformat())]
        and pauses == [(paused.operation_ref, changes.paused_at.isoformat())],
        f"预计完工或未关闭暂停台账不符：{estimates} / {pauses}",
    )
    return len(reports)


def _downtimes(conn: sqlite3.Connection, blueprint: Mapping[str, Any], downtime: Mapping[str, Any]) -> int:
    """The new downtime, found by the ref its creation returned: active, on its machine, over its exact interval."""
    active = _scalar(conn, "SELECT count(*) FROM MachineDowntimes WHERE status = 'active'")
    sample = len(blueprint["machine_downtimes"])
    require(active == sample + 1, f"生效停机不是样板 {sample} 条 + 新增 1 条：{active}")
    created = conn.execute(
        "SELECT r.active, d.status, e.ref, d.start_us, d.end_us FROM WorkbenchDashboardDowntimeRefs r"
        " JOIN MachineDowntimes d ON d.id = r.source_id"
        " JOIN WorkbenchEntityRefs e ON e.kind = 'machine' AND e.entity_key = d.machine_id AND e.active = 1"
        " WHERE r.ref = ?",
        (downtime["downtime_ref"],),
    ).fetchall()
    require(
        created
        == [(1, "active", downtime["machine_ref"], _microseconds(downtime["start"]), _microseconds(downtime["end"]))],
        f"新增停机 {downtime['downtime_ref']} 的设备、起止或状态与登记不符：{created}",
    )
    return active


def reconcile_ledger(
    summary: Summary,
    database: Path,
    built: Mapping[str, int],
    blueprint: Mapping[str, Any],
    plans: Sequence[Dict[str, Any]],
    changes: FieldChanges,
) -> None:
    """``built`` holds the sample database's table counts as delivered and ``blueprint`` the sample it was built from;
    ``plans`` are v1, v2 and v3 as adopted."""
    with summary.step("对账", "只读核验持久化表不变量") as facts:
        counts = [plan["document"]["data"]["task_count"] for plan in plans]
        v1, _v2, v3 = plans
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
            _versions(conn, plans, counts)
            priorities = _batches(conn, built, blueprint, changes.urgent)
            reports = _reports(conn, changes, v1["plan"]["plan_ref"])
            downtimes = _downtimes(conn, blueprint, changes.downtime)
            runs = conn.execute("SELECT run_ref, state FROM WorkbenchRunJobs ORDER BY accepted_at").fetchall()
            require(
                [ref for ref, _state in runs] == [v1["run"]["run_ref"], v3["run"]["run_ref"]]
                and all(state in ("complete", "partial") for _ref, state in runs),
                f"排产运行记录不符：{runs}",
            )
        facts.append("版本 1/2/3 排程行 {}".format("/".join(str(count) for count in counts)))
        facts.append("v3 批次{} 其中 critical {}".format(sum(priorities.values()), priorities["critical"]))
        facts.append(f"报工{reports} 预计完工1 暂停1 停机{downtimes} 运行{len(runs)}")
