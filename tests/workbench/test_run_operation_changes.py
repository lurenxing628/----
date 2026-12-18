"""锁外内存影响账单与决策读侧工序比较的差分对账（D-P2-04）。

同一次真实重排：正式基线、策略卡多候选、缺料未排、整批结案退出与 M1→M2→M1 多段实占换回同时在场。
``RunOperationChanges`` 从内存读模型算出的每批工序变化、落库的影响账单，都必须与落库后读侧 ``_OP_CMP_CTE``
聚合及工序钻取逐批全等。
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import date, datetime
from types import SimpleNamespace
from typing import Dict

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.enums import PlanImpactReferenceKind, PlanImpactTargetKind
from core.models.workbench_batch_material import normalize_material_changes
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.plan_impacts import BatchOperationChangeSummary
from core.services.workbench.facts.run_impacts import RunOperationChanges
from core.services.workbench.run import result_preparation
from core.services.workbench.run.decision_queries import normalize_filters
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
from data.repositories.workbench_run_repo import (
    _ACTIVE_OP_CMP_SQL,
    _MACHINE_CHANGED_SQL,
    _OP_CMP_CTE,
    WorkbenchRunRepository,
)
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import INTENT, preview
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_decision_support import add_pair
from tests.workbench.terminal_tx_observer import (
    assert_terminal_writes_hold_no_json,
    observe_transactions,
    terminal_stamps,
)
from tests.workbench.test_version_frozen_segments_and_reads import _op_ref, _register_pause, _report

_NO_CHANGES = BatchOperationChangeSummary(op_total=0, op_changed=0, machine_change_count=0)


def _read_side_summaries(conn, run_ref: str, ref_side: str, sel_side: str) -> Dict[str, BatchOperationChangeSummary]:
    """读侧口径：落库后的 ``_OP_CMP_CTE`` 在有效工序（``_ACTIVE_OP_CMP_SQL``）上按批聚合工序数、调整数与换设备数。"""
    rows = conn.execute(
        _OP_CMP_CTE
        + " SELECT batch_ref, COUNT(*), SUM(adjusted),"
        f" SUM(CASE WHEN {_MACHINE_CHANGED_SQL} THEN 1 ELSE 0 END)"
        f" FROM op_cmp WHERE {_ACTIVE_OP_CMP_SQL} GROUP BY batch_ref",
        {"run_ref": run_ref, "ref_side": ref_side, "sel_side": sel_side, "ref_avail": 1},
    )
    return {
        batch_ref: BatchOperationChangeSummary(op_total=total, op_changed=changed, machine_change_count=machines)
        for batch_ref, total, changed, machines in rows
    }


def _short_material(case, batch_code: str, op_id: int) -> None:
    """给一道工序登记缺料（需 3 件、到 0 件、无到货）：分期排料时它整道暂缓。"""
    batch_ref = case.ref("batch", batch_code)
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=batch_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{
                "row_key": None,
                "material_ref": case.ref("material", "STEEL"),
                "required_quantity": 3,
                "available_quantity": 0,
                "operation_ref": _op_ref(case.conn, op_id),
                "arrivals": [],
            }],
        }))


def _switch_back_replan(case, monkeypatch):
    """正式基线 v1（09-10 起，B1～B5 各一道依次排在 M1）采用后：B1-1 先在 M1、再在 M2 报工后暂停，余量本次回到
    它固定的 M1；B2 在 09-09 报工完工，整批结案、实绩早于起排日而整批退出；B3 改为次日到期的急单（插单卡原位保留，
    其余卡前移）；B5-1 缺料暂缓、新增的 B5-2 随之未排；再新增 B1-2。以 09-10 起分期排料重排，记下结果准备拿到的
    内存读模型。"""
    add_pair(case)
    conn = case.conn
    conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (HOUR_US, case.op_id))
    case.batch("B2")
    b2_op = case.operation("B2", unit_us=HOUR_US)
    case.batch("B3")
    case.operation("B3", unit_us=HOUR_US)
    case.batch("B4")
    case.operation("B4", unit_us=HOUR_US)
    case.batch("B5")
    b5_op = case.operation("B5", unit_us=HOUR_US)
    conn.commit()
    _, v1_refs = compute(case, case.settings("B1", "B2", "B3", "B4", "B5", start_date="2026-09-10"))
    adopted = adoption_service(conn).adopt(v1_refs[0], preview(case, v1_refs[0]), "run-op-changes-adopt-v1", INTENT)
    official_plan = adopted["data"]["official_plan"]

    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")
    version = official_plan["version"]
    _report(case, version, case.op_id, "2026-09-09T08:00:00", m1, o1, end="2026-09-09T09:00:00", qty=1, hours=1.0)
    _report(case, version, case.op_id, "2026-09-09T09:00:00", m2, o2, end="2026-09-09T10:00:00", qty=1, hours=1.0)
    _register_pause(conn, _op_ref(conn, case.op_id), now=datetime(2026, 9, 9, 10, 30), key="run-op-changes-pause-01")
    _report(case, version, b2_op, "2026-09-09T11:00:00", m1, o1, end="2026-09-09T14:00:00", qty=3, hours=3.0)
    _short_material(case, "B5", b5_op)
    case.operation("B5", seq=2, unit_us=HOUR_US)
    case.operation("B1", seq=2, unit_us=HOUR_US)
    conn.execute("UPDATE Batches SET due_date='2026-09-10', priority='urgent' WHERE batch_id='B3'")
    conn.commit()

    captured = []
    real_build = result_preparation.build_decision_read_models

    def record_read_models(*args, **kwargs):
        models = real_build(*args, **kwargs)
        captured.append(models)
        return models

    monkeypatch.setattr(result_preparation, "build_decision_read_models", record_read_models)
    accepted = case.accept(key="run-op-changes-run-v2", settings=case.settings(
        "B1", "B2", "B3", "B4", "B5", start_date="2026-09-10", material_strategy="stage"))
    out = WorkbenchRunWorker(conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert out["state"] == "partial", out
    models, = captured
    return SimpleNamespace(
        run_ref=out["run_ref"],
        plan_ref=official_plan["plan_ref"],
        candidate_refs=[row["candidate_ref"] for row in out["candidates"]],
        models=models,
        switched_op_ref=_op_ref(conn, case.op_id),
        b1_ref=case.ref("batch", "B1"),
        machines=(m1, m2),
    )


def test_run_operation_changes_equal_read_side_comparison_for_every_side_pair(candidate_case, monkeypatch):
    run = _switch_back_replan(candidate_case, monkeypatch)
    conn = candidate_case.conn
    changes = RunOperationChanges(run.models["operation_catalog"], run.models["side_operations"])
    assert len(run.candidate_refs) >= 2
    sides = ["official", *run.candidate_refs]

    # 命中集：正式→每个候选的读侧比较行同时含“双侧已排换设备”“单侧新增与移除”“结案排除”三类工序，
    # 另有两侧都未排的有效工序；至少一个候选里有同机挪动时间的工序，候选之间也互有不同。
    m1, m2 = run.machines
    identities = {(row["side_key"], row["operation_ref"]): row["machine_identity"] for row in run.models["side_operations"]}
    repo = WorkbenchRunRepository(conn)
    moved_on_same_machine = []
    for cand_ref in run.candidate_refs:
        assert identities["official", run.switched_op_ref] == m1
        assert identities[cand_ref, run.switched_op_ref] == ",".join((m1, m2, m1))
        rows = repo.side_operation_rows(run.run_ref, "official", cand_ref, ref_avail=True,
                                        filters=normalize_filters("operations"))
        closed_out = {row["operation_ref"] for row in rows
                      if (row["a_arr"] == 0 and row["a_alloc"] == "completed")
                      or (row["b_arr"] == 0 and row["b_alloc"] == "completed")}
        active = [row for row in rows if row["operation_ref"] not in closed_out]
        assert closed_out
        assert {row["operation_ref"] for row in active if row["b_arr"] == row["a_arr"] == 1 and row["m_chg"] == 1} == {
            run.switched_op_ref}
        assert any(row["b_arr"] == 0 and row["a_arr"] == 1 for row in active)
        assert any(row["b_arr"] == 1 and row["a_arr"] == 0 for row in active)
        assert any(row["b_arr"] == row["a_arr"] == 0 for row in active)
        moved_on_same_machine += [row for row in active
                                  if row["b_arr"] == row["a_arr"] == 1 and row["adjusted"] == 1 and row["m_chg"] == 0]
    assert moved_on_same_machine
    assert any(summary.op_changed for ref_side in run.candidate_refs for sel_side in run.candidate_refs
               for summary in _read_side_summaries(conn, run.run_ref, ref_side, sel_side).values())

    # 每个有序侧对都与读侧逐批全等（两个方向分别由读侧独立算出）；一侧对自己只数有效工序、没有变化。
    for ref_side in sides:
        for sel_side in sides:
            expected = _read_side_summaries(conn, run.run_ref, ref_side, sel_side)
            assert expected
            assert changes.batch_summaries(ref_side, sel_side) == expected, (ref_side, sel_side)
        assert not any(summary.op_changed or summary.machine_change_count
                       for summary in changes.batch_summaries(ref_side, ref_side).values())

    # M1→M2→M1 换回：同一道工序只记一次换设备，整轮也只这一道换设备。
    for cand_ref in run.candidate_refs:
        official_to_candidate = changes.batch_summaries("official", cand_ref)
        assert official_to_candidate[run.b1_ref].machine_change_count == 1
        assert sum(summary.machine_change_count for summary in official_to_candidate.values()) == 1


def test_published_run_impacts_equal_read_side_operation_drill_down(candidate_case, monkeypatch):
    run = _switch_back_replan(candidate_case, monkeypatch)
    conn = candidate_case.conn
    repo = WorkbenchRunRepository(conn)
    impacts = WorkbenchPlanImpactsRepository(conn)
    admitted_refs = run.models["impact_context"].admitted_batch_refs
    references = [(PlanImpactReferenceKind.OFFICIAL_PLAN.value, run.plan_ref, "official")]
    references += [(PlanImpactReferenceKind.RUN_CANDIDATE.value, ref, ref) for ref in run.candidate_refs]

    def drilled(ref_side, sel_side, batch_ref, change_kind):
        _rows, total = repo.page_side_operations(
            run.run_ref, ref_side, sel_side, ref_avail=True,
            filters=normalize_filters("operations", batch_ref=batch_ref, change_kind=change_kind), offset=0, limit=1)
        return total

    switched_rows = []
    for target_ref in run.candidate_refs:
        for reference_kind, reference_ref, ref_side in references:
            rows = impacts.list_impacts(
                target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value, target_ref=target_ref,
                reference_kind=reference_kind, reference_ref=reference_ref,
            )
            assert {row["batch_ref"] for row in rows} == admitted_refs
            expected = _read_side_summaries(conn, run.run_ref, ref_side, target_ref)
            for row in rows:
                summary = expected.get(row["batch_ref"], _NO_CHANGES)
                assert (row["details"]["op_total"], row["details"]["op_changed"], row["machine_change_count"]) == (
                    summary.op_total, summary.op_changed, summary.machine_change_count), (ref_side, target_ref, row)
                assert drilled(ref_side, target_ref, row["batch_ref"], "changed") == summary.op_changed
                assert drilled(ref_side, target_ref, row["batch_ref"], "machine_changed") == summary.machine_change_count
                if ref_side == "official" and row["batch_ref"] == run.b1_ref:
                    switched_rows.append(row)

    assert len(switched_rows) == len(run.candidate_refs)
    assert all(row["machine_change_count"] == 1 for row in switched_rows)
    assert all(row["details"]["op_changes_state"] == "complete" for row in switched_rows)


def test_rush_card_machine_change_count_is_the_impact_bill_count(candidate_case, monkeypatch):
    """推荐区 B 卡的换设备工序数与影响账单、读侧工序差异同源：M1→M2→M1 换回的那道工序只算一次；回执与读模型表头
    保存的是同一份回填后的选择结果。"""
    run = _switch_back_replan(candidate_case, monkeypatch)
    conn = candidate_case.conn
    receipt = json.loads(conn.execute(
        "SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (run.run_ref,)).fetchone()[0])
    header = json.loads(conn.execute(
        "SELECT header_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run.run_ref,)).fetchone()[0])
    rush_ref = next(row["candidate_ref"] for row in receipt["candidates"] if row["strategy_role"] == "rush_minimal_shift")
    rush = receipt["selection"]["strategy_cards"]["rush_minimal_shift"]
    assert rush["available"] is True
    assert header["selection"] == receipt["selection"]
    bill = WorkbenchPlanImpactsRepository(conn).list_impacts(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value, target_ref=rush_ref,
        reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value, reference_ref=run.plan_ref,
    )
    assert bill
    read_side = _read_side_summaries(conn, run.run_ref, "official", rush_ref)
    assert rush["machine_change_count"] == sum(row["machine_change_count"] for row in bill) == sum(
        summary.machine_change_count for summary in read_side.values()) == 1


def test_completion_transaction_only_inserts_rows_prepared_outside_the_lock(candidate_case, monkeypatch):
    """完成写事务内只插入锁外备好的行：影响账单不再在锁内查工序比较（``op_cmp``），认领与完成两段写事务内标准库
    JSON 编解码都是 0 次（正式基线那次与本次重排各看一遍），三处终态时刻逐字相等。"""
    observed = []
    original_execute = WorkbenchRunWorker.execute

    def traced_execute(worker, run_ref, **kwargs):
        with observe_transactions(worker.conn) as log:
            outcome = original_execute(worker, run_ref, **kwargs)
        observed.append((outcome, log))
        return outcome

    monkeypatch.setattr(WorkbenchRunWorker, "execute", traced_execute)
    run = _switch_back_replan(candidate_case, monkeypatch)
    assert [outcome["run_ref"] for outcome, _log in observed][-1] == run.run_ref and len(observed) == 2
    for outcome, log in observed:
        (end,) = assert_terminal_writes_hold_no_json(log, ends=1)
        assert end.runs("INSERT INTO WorkbenchPlanImpacts"), end.statements
        assert not [sql for sql in end.statements if "op_cmp" in sql]
        finished_at, recorded_at, entry_finished_at = terminal_stamps(candidate_case.conn, outcome["run_ref"])
        assert finished_at == recorded_at == entry_finished_at == outcome["finished_at"]
