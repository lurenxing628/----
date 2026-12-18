"""影响账单计算器、发布落库、颜色筛选、多端一致读取与 T6-2 / 第八节清创回归。"""

from __future__ import annotations

import csv
import io
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Dict, Optional

from openpyxl import load_workbook

from core.models.batch import parse_stored_due_date
from core.models.duration import HOUR_US, MINUTE_US
from core.models.enums import (
    PlanImpactAttributionKind,
    PlanImpactColorTier,
    PlanImpactReasonCode,
    PlanImpactReferenceKind,
    PlanImpactTargetKind,
)
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryRequest,
    DeliveryTask,
)
from core.services.workbench.facts.plan_impacts import (
    BatchImpactHeader,
    BatchOperationChangeSummary,
    bind_plan_impact_rows,
    classify_plan_impacts,
    impact_attribution,
)
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidate_comparison import read_candidate_comparison
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
from tests.workbench.run_candidate_support import BASE, api, compute, compute_two_objectives
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import FIRST_READ, read_view
from tests.workbench.test_run_decision_api import decision_summary
from tests.workbench.test_run_decision_impact_api import detail


def _delivery(
    batch_ref: str,
    *,
    batch_id: str = "B1",
    due_date: Optional[str] = "2026-10-13",
    finish: Optional[str] = "2026-10-13T18:00:00",
    priority: str = "normal",
    complete: bool = True,
    actual: bool = False,
    closed_out: bool = False,
) -> Dict[str, Any]:
    head = {
        "batch_id": batch_id,
        "part_no": "P1",
        "part_name": "零件一",
        "quantity": 10,
        "priority": priority,
        "due_date": due_date,
    }
    expected = frozenset({"op-1"})
    tasks = () if not complete or finish is None else (
        DeliveryTask("op-1", datetime_to_us(datetime.fromisoformat(finish))),)
    request = DeliveryRequest()
    index = request.batch(
        DeliveryBatch(
            head,
            parse_stored_due_date(due_date),
            batch_ref,
            expected,
            tasks,
            incomplete=False,
            batch_issues=(),
            closed_out_operation_refs=expected if closed_out else frozenset(),
            actual_operation_refs=expected if actual else frozenset(),
        ),
        deferred_operation_refs=frozenset(),
    )
    row = request.project().row(index)
    assert "task_count" not in row
    return row


def _delivery_impacts(before_by_ref, after_by_ref):
    """Each target batch's delivery impact paired with its reference row where the reference holds it."""
    request, registered = DeliveryRequest(), {}
    for ref, row in after_by_ref.items():
        after = request.saved(row)
        registered[ref] = after, request.pair(request.saved(before_by_ref[ref]), after) if ref in before_by_ref else None
    projected = request.project()
    return {ref: projected.impact(after, pair) for ref, (after, pair) in registered.items()}


def _head(
    *,
    batch_id: str = "B1",
    plan_code: Optional[str] = "PL-01",
    pinned: bool = False,
    due_date_changed: bool = False,
) -> BatchImpactHeader:
    return BatchImpactHeader(
        batch_id=batch_id,
        plan_code=plan_code,
        part_no="P1",
        part_name="零件一",
        is_pinned=pinned,
        due_date_changed=due_date_changed,
    )


def test_plan_impacts_five_color_tiers_and_exact_midnight_boundary():
    """T4 测试 1：五色逐档规则（含次日零点超期、换副机减拖期仍超期记黄、原超期持平记绿带仍超期、新插批次记中性保留急件与超期）。"""
    b_red_exact = "1" * 48
    b_orange = "2" * 48
    b_yellow_shift = "3" * 48
    b_yellow_machine = "4" * 48
    b_green_still_overdue = "5" * 48
    b_green_improved = "6" * 48
    b_neutral_new = "7" * 48
    b_neutral_unspec = "8" * 48
    b_neutral_incomplete = "9" * 48
    b_neutral_ref_only = "a" * 48

    before_by_ref = {
        # 原按期（10-13 18:00），新恰在交期次日零点（10-14 00:00）完工 -> 超期 -> red
        b_red_exact: _delivery(b_red_exact, batch_id="B-RED", finish="2026-10-13T18:00:00"),
        # 原已超期（10-14 02:00），新更晚（10-14 04:00） -> orange
        b_orange: _delivery(b_orange, batch_id="B-ORA", finish="2026-10-14T02:00:00"),
        # 原按期，新按期但往后挪 1 分钟（不设门槛） -> yellow
        b_yellow_shift: _delivery(b_yellow_shift, batch_id="B-YEL-S", finish="2026-10-13T18:00:00"),
        # 原超期 5h，换副机后拖期降到 2h 仍超期 -> yellow + still_overdue=True
        b_yellow_machine: _delivery(b_yellow_machine, batch_id="B-YEL-M", finish="2026-10-14T05:00:00"),
        # 原超期 3h，持平未改机 -> green + still_overdue=True
        b_green_still_overdue: _delivery(b_green_still_overdue, batch_id="B-GRN-O", finish="2026-10-14T03:00:00"),
        # 原超期 2h，提前到按期且未改机 -> green + still_overdue=False
        b_green_improved: _delivery(b_green_improved, batch_id="B-GRN-I", finish="2026-10-14T02:00:00"),
        # 交期未指定 -> neutral
        b_neutral_unspec: _delivery(b_neutral_unspec, batch_id="B-NEU-U", due_date="9999-12-31", finish="2026-10-13T18:00:00"),
        # 原侧未排齐 -> neutral
        b_neutral_incomplete: _delivery(b_neutral_incomplete, batch_id="B-NEU-I", complete=False, finish=None),
        # 仅对照版有的已撤出/删除批 -> neutral (reference_only)
        b_neutral_ref_only: _delivery(b_neutral_ref_only, batch_id="B-REF-ONLY", finish="2026-10-13T12:00:00"),
    }
    after_by_ref = {
        b_red_exact: _delivery(b_red_exact, batch_id="B-RED", finish="2026-10-14T00:00:00"),
        b_orange: _delivery(b_orange, batch_id="B-ORA", finish="2026-10-14T04:00:00"),
        b_yellow_shift: _delivery(b_yellow_shift, batch_id="B-YEL-S", finish="2026-10-13T18:01:00"),
        b_yellow_machine: _delivery(b_yellow_machine, batch_id="B-YEL-M", finish="2026-10-14T02:00:00"),
        b_green_still_overdue: _delivery(b_green_still_overdue, batch_id="B-GRN-O", finish="2026-10-14T03:00:00"),
        b_green_improved: _delivery(b_green_improved, batch_id="B-GRN-I", finish="2026-10-13T20:00:00"),
        # 新插急件批，本身超期 3h -> neutral，但同行保留急件、超期与 slack_us=-3h
        b_neutral_new: _delivery(b_neutral_new, batch_id="B-NEW", priority="urgent", finish="2026-10-14T03:00:00"),
        b_neutral_unspec: _delivery(b_neutral_unspec, batch_id="B-NEU-U", due_date="9999-12-31", finish="2026-10-13T20:00:00"),
        b_neutral_incomplete: _delivery(b_neutral_incomplete, batch_id="B-NEU-I", finish="2026-10-13T18:00:00"),
    }
    heads = {
        b_red_exact: _head(batch_id="B-RED", due_date_changed=True),
        b_orange: _head(batch_id="B-ORA", pinned=True),
        b_yellow_shift: _head(batch_id="B-YEL-S"),
        b_yellow_machine: _head(batch_id="B-YEL-M"),
        b_green_still_overdue: _head(batch_id="B-GRN-O"),
        b_green_improved: _head(batch_id="B-GRN-I"),
        b_neutral_new: _head(batch_id="B-NEW"),
        b_neutral_unspec: _head(batch_id="B-NEU-U"),
        b_neutral_incomplete: _head(batch_id="B-NEU-I"),
        b_neutral_ref_only: _head(batch_id="B-REF-ONLY"),
    }
    op_summaries = {
        b_red_exact: BatchOperationChangeSummary(op_total=1, op_changed=1, machine_change_count=0),
        b_orange: BatchOperationChangeSummary(op_total=1, op_changed=1, machine_change_count=0),
        b_yellow_shift: BatchOperationChangeSummary(op_total=1, op_changed=1, machine_change_count=0),
        b_yellow_machine: BatchOperationChangeSummary(op_total=1, op_changed=1, machine_change_count=1),
        b_green_still_overdue: BatchOperationChangeSummary(op_total=1, op_changed=0, machine_change_count=0),
        b_green_improved: BatchOperationChangeSummary(op_total=1, op_changed=1, machine_change_count=0),
        b_neutral_new: BatchOperationChangeSummary(op_total=1, op_changed=1, machine_change_count=0),
        b_neutral_unspec: BatchOperationChangeSummary(op_total=1, op_changed=1, machine_change_count=0),
        b_neutral_incomplete: BatchOperationChangeSummary(op_total=1, op_changed=1, machine_change_count=0),
    }
    rows = bind_plan_impact_rows(
        classify_plan_impacts(
            reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
            before_by_ref=before_by_ref,
            after_by_ref=after_by_ref,
            delivery_impacts_by_ref=_delivery_impacts(before_by_ref, after_by_ref),
            headers_by_ref=heads,
            op_summaries_by_ref=op_summaries,
            reference_member_refs=frozenset(before_by_ref),
            target_member_refs=frozenset(after_by_ref),
            target_bounds_by_ref={},
            reference_bounds_by_ref={},
            attribution_kind=PlanImpactAttributionKind.SITE_DEVIATION.value,
            original_infeasible_batch_refs=frozenset({b_yellow_machine}),
        ),
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref="c" * 48,
        reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
        reference_ref="p" * 48,
    )
    by_ref = {row["batch_ref"]: row for row in rows}
    assert set(by_ref) == set(heads)

    # 1. red: 次日零点恰超期，slack_us == 0，due_date_changed == True
    r_red = by_ref[b_red_exact]
    assert r_red["color_tier"] == PlanImpactColorTier.RED.value
    assert r_red["shift_us"] == 6 * HOUR_US
    assert r_red["slack_us"] == 0
    assert r_red["attribution_kind"] == PlanImpactAttributionKind.SITE_DEVIATION.value
    assert r_red["reason_code"] is None
    assert r_red["details"]["due_date_changed"] is True
    assert r_red["details"]["still_overdue"] is False

    # 2. orange: 原超期新更晚 + pinned（账单不再存有损 is_rush，三值 priority 由冻结交付行给出）
    r_ora = by_ref[b_orange]
    assert r_ora["color_tier"] == PlanImpactColorTier.ORANGE.value
    assert "is_rush" not in r_ora and r_ora["is_pinned"] == 1
    assert r_ora["shift_us"] == 2 * HOUR_US and r_ora["slack_us"] == -4 * HOUR_US
    assert r_ora["details"]["still_overdue"] is True

    # 3. yellow: 往后挪 1 分钟即记黄（无分钟门槛）
    r_ys = by_ref[b_yellow_shift]
    assert r_ys["color_tier"] == PlanImpactColorTier.YELLOW.value
    assert r_ys["shift_us"] == MINUTE_US
    assert r_ys["machine_change_count"] == 0

    # 4. yellow: 换副机后拖期 5h -> 2h 仍超期记黄，带仍超期标识与 original_infeasible 原因码
    r_ym = by_ref[b_yellow_machine]
    assert r_ym["color_tier"] == PlanImpactColorTier.YELLOW.value
    assert r_ym["shift_us"] == -3 * HOUR_US
    assert r_ym["slack_us"] == -2 * HOUR_US
    assert r_ym["machine_change_count"] == 1
    assert r_ym["reason_code"] == PlanImpactReasonCode.ORIGINAL_INFEASIBLE.value
    assert r_ym["details"]["still_overdue"] is True

    # 5. green: 原超期持平记绿，保留仍超期标识
    r_go = by_ref[b_green_still_overdue]
    assert r_go["color_tier"] == PlanImpactColorTier.GREEN.value
    assert r_go["shift_us"] == 0 and r_go["slack_us"] == -3 * HOUR_US
    assert r_go["details"]["still_overdue"] is True

    # 6. green: 提前解超期且未改机
    r_gi = by_ref[b_green_improved]
    assert r_gi["color_tier"] == PlanImpactColorTier.GREEN.value
    assert r_gi["shift_us"] == -6 * HOUR_US and r_gi["slack_us"] == 4 * HOUR_US
    assert r_gi["details"]["still_overdue"] is False

    # 7. neutral: 新插急件批，保留自身 slack_us=-3h（无冗余 is_rush）
    r_new = by_ref[b_neutral_new]
    assert r_new["color_tier"] == PlanImpactColorTier.NEUTRAL.value
    assert "is_rush" not in r_new
    assert r_new["slack_us"] == -3 * HOUR_US
    assert r_new["shift_us"] is None
    assert r_new["details"]["membership_state"] == "target_only"
    assert r_new["details"]["target_is_overdue"] is True

    # 8. neutral: 交期未指定 / 原侧未排齐 / 仅原版有
    assert by_ref[b_neutral_unspec]["color_tier"] == PlanImpactColorTier.NEUTRAL.value
    assert by_ref[b_neutral_unspec]["slack_us"] is None
    assert by_ref[b_neutral_incomplete]["color_tier"] == PlanImpactColorTier.NEUTRAL.value
    r_ref = by_ref[b_neutral_ref_only]
    assert r_ref["color_tier"] == PlanImpactColorTier.NEUTRAL.value
    assert r_ref["new_finish_at"] is None and r_ref["old_finish_at"] == "2026-10-13T12:00:00"
    assert r_ref["details"]["membership_state"] == "reference_only"


def test_first_run_writes_none_and_all_candidate_pair_impacts_and_supports_color_filter(candidate_case):
    """T4 测试 3 + 颜色筛选准入：首次排产写 X-none 与全部 X-Y（含自比），决策页与导出支持 color_tier 筛选。"""
    case = candidate_case
    case.batch("B2", priority="urgent", due_date="2026-09-25")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")

    repo = WorkbenchPlanImpactsRepository(case.conn)
    for cand_ref in refs:
        none_rows = repo.list_impacts(
            target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
            target_ref=cand_ref,
            reference_kind=PlanImpactReferenceKind.NONE.value,
            reference_ref="",
        )
        assert {r["batch_ref"] for r in none_rows} == {b1_ref, b2_ref}
        assert all(r["color_tier"] == PlanImpactColorTier.NEUTRAL.value for r in none_rows)
        assert all(r["attribution_kind"] is None for r in none_rows)
        b2_row = next(r for r in none_rows if r["batch_ref"] == b2_ref)
        assert "is_rush" not in b2_row
        assert b2_row["slack_us"] is not None

        for other_ref in refs:
            pair_rows = repo.list_impacts(
                target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
                target_ref=cand_ref,
                reference_kind=PlanImpactReferenceKind.RUN_CANDIDATE.value,
                reference_ref=other_ref,
            )
            assert {r["batch_ref"] for r in pair_rows} == {b1_ref, b2_ref}
            if cand_ref == other_ref:
                assert all(r["color_tier"] == PlanImpactColorTier.GREEN.value for r in pair_rows)
                assert all(r["attribution_kind"] is None for r in pair_rows)
            else:
                assert all(r["attribution_kind"] == PlanImpactAttributionKind.PLAN_DIFFERENCE.value for r in pair_rows)

    client = api(case)
    # 首次排产相对正式版（none）-> 全中性；单次聚合返回五档 impact_summary 且不受 color_tier 筛选缩窄
    official_neutral = detail(
        client, run_ref, "batches",
        selected_candidate_ref=refs[0], comparison_mode="admission_official", color_tier="neutral",
    )["data"]
    assert {r["batch_ref"] for r in official_neutral["items"]} == {b1_ref, b2_ref}
    assert all(r["color_tier"] == "neutral" for r in official_neutral["items"])
    assert all(r["operation_changes_state"] == "unavailable" and r["machine_change_count"] is None for r in official_neutral["items"])
    assert official_neutral["impact_summary"] == {"red": 0, "orange": 0, "yellow": 0, "green": 0, "neutral": 2}
    assert official_neutral["page"]["total"] == 2
    assert official_neutral["summary"]["scope"] == "full_admission"
    official_red = detail(
        client, run_ref, "batches",
        selected_candidate_ref=refs[0], comparison_mode="admission_official", color_tier="red",
    )["data"]
    assert official_red["items"] == []
    assert official_red["page"]["total"] == 0
    assert official_red["impact_summary"] == {"red": 0, "orange": 0, "yellow": 0, "green": 0, "neutral": 2}
    official_b1 = detail(
        client, run_ref, "batches",
        selected_candidate_ref=refs[0], comparison_mode="admission_official", batch_ref=b1_ref, color_tier="red",
    )["data"]
    assert official_b1["items"] == []
    assert official_b1["page"]["total"] == 0
    assert official_b1["impact_summary"] == {"red": 0, "orange": 0, "yellow": 0, "green": 0, "neutral": 1}

    # 候选自比 -> 全绿；color_tier=all 归一化为 None
    self_green_doc = detail(
        client, run_ref, "batches",
        selected_candidate_ref=refs[0], reference_candidate_ref=refs[0], color_tier="green",
    )
    assert {r["batch_ref"] for r in self_green_doc["data"]["items"]} == {b1_ref, b2_ref}
    assert all(r["operation_changes_state"] == "complete" and r["machine_change_count"] == 0 for r in self_green_doc["data"]["items"])
    assert self_green_doc["data"]["filters"]["color_tier"] == "green"
    assert self_green_doc["data"]["impact_summary"] == {"red": 0, "orange": 0, "yellow": 0, "green": 2, "neutral": 0}

    all_doc = detail(
        client, run_ref, "batches",
        selected_candidate_ref=refs[0], reference_candidate_ref=refs[0], color_tier="all",
    )
    assert all_doc["data"]["filters"]["color_tier"] is None
    assert all_doc["data"]["impact_summary"] == {"red": 0, "orange": 0, "yellow": 0, "green": 2, "neutral": 0}
    assert all_doc["data"]["page"]["total"] == 2

    bad = client.get(
        f"{BASE}/runs/{run_ref}/decision/batches",
        query_string={"selected_candidate_ref": refs[0], "color_tier": "purple"},
    )
    assert bad.status_code == 422

    # 导出 CSV 与 XLSX 带颜色、余量、改机数，并在「比较范围」记录颜色筛选
    csv_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": refs[0],
            "reference_candidate_ref": refs[0],
            "section": "batches",
            "format": "csv",
            "color_tier": "green",
            "snapshot_ref": self_green_doc["meta"]["snapshot_ref"],
        },
    )
    assert csv_resp.status_code == 200
    csv_rows = list(csv.DictReader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
    assert len(csv_rows) == 2
    assert all(row["影响档位"] == "无变化或提前" for row in csv_rows)
    assert all(row["换设备工序数"] == "0" for row in csv_rows)
    assert all(row["差值归因"] == "" for row in csv_rows)
    assert all("是否急件" not in row for row in csv_rows)
    assert {row["批次编号"]: row["优先级"] for row in csv_rows} == {"B1": "普通", "B2": "急件"}

    none_detail_doc = detail(
        client, run_ref, "batches",
        selected_candidate_ref=refs[0], comparison_mode="admission_official",
    )
    none_csv_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": refs[0],
            "comparison_mode": "admission_official",
            "section": "batches",
            "format": "csv",
            "snapshot_ref": none_detail_doc["meta"]["snapshot_ref"],
        },
    )
    assert none_csv_resp.status_code == 200
    none_csv_rows = list(csv.DictReader(io.StringIO(none_csv_resp.data.decode("utf-8-sig"))))
    assert len(none_csv_rows) == 2 and all(row["差值归因"] == "" and row["换设备工序数"] == "" for row in none_csv_rows)

    xlsx_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": refs[0],
            "reference_candidate_ref": refs[0],
            "section": "batches",
            "format": "xlsx",
            "color_tier": "green",
            "snapshot_ref": self_green_doc["meta"]["snapshot_ref"],
        },
    )
    assert xlsx_resp.status_code == 200
    book = load_workbook(io.BytesIO(xlsx_resp.data), read_only=True)
    try:
        scope_notes = {
            row[0]: (row[1] if len(row) > 1 else None)
            for row in book["比较范围"].iter_rows(values_only=True)
        }
    finally:
        book.close()
    assert "影响档位：无变化或提前" in scope_notes["筛选条件"]


def test_dashboard_recommendation_and_decision_share_same_persisted_impact_bill_and_record_reference_only(candidate_case):
    """T4 测试 2 & 4：发布落库含 reference_only 撤出批；值班台、候选分析、推荐区与决策页读同一份账单结论一致。"""
    case = candidate_case
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    _, v1_refs = compute(case, case.settings("B1", "B2"))
    adopter = service(case.conn)
    v1 = adopter.adopt(v1_refs[0], preview(case, v1_refs[0]), "impacts-v1-adopt", INTENT)["data"]["official_plan"]
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")

    # 撤出并删除 B1；把 B2 钉死并将交期改早到 2026-09-09，同时给 B2 后补一道长工序使整批顺延超期 -> B2 相对 v1 变 red，B1 在账单中标 reference_only
    withdraw_batch(case.conn, "B1")
    delete_batch(case.conn, "B1")
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09', pinned=1 WHERE batch_id='B2'")
    case.operation("B2", seq=2, unit_us=10 * HOUR_US)
    case.conn.commit()

    accepted = case.accept(key="impacts-v2-run-001", settings=case.settings("B2"))
    out = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert out["state"] == "complete"
    run_ref, cand_ref = out["run_ref"], out["candidates"][0]["candidate_ref"]

    # 底层仓储保留完整两侧并集（含 reference_only 的已撤出 B1）
    repo = WorkbenchPlanImpactsRepository(case.conn)
    all_raw = repo.list_impacts(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=cand_ref,
        reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
        reference_ref=v1["plan_ref"],
    )
    by_ref = {r["batch_ref"]: r for r in all_raw}
    assert set(by_ref) == {b1_ref, b2_ref}
    assert by_ref[b1_ref]["details"]["membership_state"] == "reference_only"
    assert by_ref[b1_ref]["color_tier"] == PlanImpactColorTier.NEUTRAL.value
    assert by_ref[b2_ref]["details"]["membership_state"] == "both"
    assert by_ref[b2_ref]["details"]["due_date_changed"] is True
    assert by_ref[b2_ref]["is_pinned"] == 1
    assert by_ref[b2_ref]["color_tier"] == PlanImpactColorTier.RED.value

    # 决策页、值班台、候选分析、推荐区四端结论一致（decision/batches 默认不含 reference_only）
    client = api(case)
    dec_batches = detail(
        client, run_ref, "batches",
        selected_candidate_ref=cand_ref, comparison_mode="admission_official",
    )["data"]["items"]
    assert [r["batch_ref"] for r in dec_batches] == [b2_ref]
    dec_b2 = dec_batches[0]

    dashboard, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(cand_ref), **FIRST_READ)
    assert [r["batch_ref"] for r in dashboard["batches"]] == [b2_ref]
    dash_b2 = dashboard["batches"][0]

    analysis, _ = read_candidate_analysis(case.conn, cand_ref, **FIRST_READ)
    assert [r["batch_ref"] for r in analysis["batches"]] == [b2_ref]
    ana_b2 = analysis["batches"][0]

    for side in (dec_b2, dash_b2, ana_b2):
        assert "is_rush" not in side
        assert side["color_tier"] == "red"
        assert side["shift_hours"] == dec_b2["finish_delta_hours"]
        assert side["slack_hours"] == dec_b2["slack_hours"]
        assert side["change_kinds"] == dec_b2["change_kinds"]
        assert side["due_date_changed"] is True
        assert side["is_pinned"] is True

    rec = decision_summary(
        client, run_ref, selected_candidate_ref=cand_ref, comparison_mode="admission_official"
    )["data"]["recommendation"]["current_comparison"]
    overdue_entry = next(e for e in rec["all_differences"] if e["metric_key"] == "overdue_count")
    assert overdue_entry["direction"] == "worse"
    assert [s["ref"] for s in overdue_entry["supporting_refs"]] == [b2_ref]


def test_section8_completion_summary_skips_full_labels_and_details_loads_only_remaining_batches(candidate_case, monkeypatch):
    """第八节第 1 条：摘要构建不调用 operation_labels；明细展开仅给命中 remaining_batches 的待排行补齐标签；无 DecisionPreparation.labels。"""
    from core.services.workbench.facts import candidate_tasks, decision_preparation
    from core.services.workbench.run.decision_preparation import DecisionPreparation

    assert not hasattr(DecisionPreparation, "labels")

    case = candidate_case
    case.batch("B2", ready_status="no")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    b2_ref = case.ref("batch", "B2")

    labeled_refs = []
    orig_op_labels = candidate_tasks.operation_labels

    def tracking_labels(facts, ref, *args, **kwargs):
        labeled_refs.append(ref)
        return orig_op_labels(facts, ref, *args, **kwargs)

    monkeypatch.setattr(decision_preparation, "operation_labels", tracking_labels)

    from core.services.workbench.facts.candidate_store import CandidateStore

    with CandidateStore(case.conn).snapshot():
        source = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(selected_candidate_ref=refs[0], reference_candidate_ref=refs[0]),
        )
        details = source.completion.scope(refs[0], details=True)
        assert [b["batch_ref"] for b in details["remaining_batches"]] == [b2_ref]
        # 只为未完成的 B2 待排行补齐标签，未为已排齐的 B1 调用 operation_labels
        assert len(labeled_refs) == 1
        assert source.operation_batch_ref(labeled_refs[0]) == b2_ref


def test_b5r2_impact_attribution_single_rule_and_ordinary_reference_attributions(candidate_case):
    """唯一归因函数 impact_attribution 覆盖无对照/自比/insert_only/普通方案，概览 reference_attributions 与账单一致。"""
    from core.services.workbench.run.decision import load_run_decision

    def overview(run_ref, **query):
        """按路由的读法：快照内物化，快照关闭后再投影（内核调用不进事务）。"""
        data, _ = read_view(load_run_decision, case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                            admitted_query=admit_decision_query(**query))
        return data

    assert impact_attribution(strategy_role=None, target_ref=None, reference_kind="official_plan", reference_ref="p") is None
    assert impact_attribution(strategy_role="insert_only", target_ref="c1", reference_kind="none", reference_ref="") is None
    assert impact_attribution(strategy_role=None, target_ref="c1", reference_kind="run_candidate", reference_ref="c1") is None
    assert impact_attribution(strategy_role="insert_only", target_ref="c1", reference_kind="official_plan", reference_ref="p") == "site_deviation"
    assert impact_attribution(strategy_role=None, target_ref="c1", reference_kind="official_plan", reference_ref="p") == "plan_difference"
    assert impact_attribution(strategy_role="rush_minimal_shift", target_ref="c1", reference_kind="official_plan", reference_ref="p") == "plan_difference"
    assert impact_attribution(strategy_role=None, target_ref="c1", reference_kind="run_candidate", reference_ref="c2") == "plan_difference"
    assert impact_attribution(strategy_role="insert_only", target_ref="c1", reference_kind="run_candidate", reference_ref="c2") == "plan_difference"

    # 1. 普通首次运行（非策略卡，strategy_role=None，无正式基线，交期与切换取舍出两张代表方案）：他候选返回
    # plan_difference，自比与不可用正式版返回 None。
    case = candidate_case
    run1_ref, refs1 = compute_two_objectives(case)
    sel1 = refs1[0]

    ov1 = overview(run1_ref, comparison_mode="candidates", selected_candidate_ref=sel1)
    assert sorted(row["candidate_ref"] for row in ov1["candidates"]) == sorted(refs1)
    assert all(row["strategy_role"] is None for row in ov1["candidates"])
    assert ov1["reference_attributions"] == {
        "admission_official": None,
        **{ref: (None if ref == sel1 else "plan_difference") for ref in refs1},
    }

    # 2. 有可用正式基线的重排运行（策略卡 A/B/C）：insert_only 对正式为 site_deviation，其余对正式与互比均为 plan_difference，自比为 None。
    service(case.conn).adopt(sel1, preview(case, sel1), "b5r2-ord-attr-adopt-v1", INTENT)
    case.operation("B1", seq=2, unit_us=HOUR_US)
    case.conn.commit()
    accepted = case.accept(key="b5r2-ord-attr-run-v2", settings=case.settings("B1", "B2", "B3", "B4"))
    out = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert out["state"] == "complete", out
    run2_ref = out["run_ref"]
    by_role = {row["strategy_role"]: row["candidate_ref"] for row in out["candidates"]}
    assert len(out["candidates"]) == len(by_role) == 3
    assert set(by_role) == {"insert_only", "rush_minimal_shift", "global_reoptimize"}
    sel_b = by_role["rush_minimal_shift"]
    ov2 = overview(run2_ref, comparison_mode="admission_official", selected_candidate_ref=sel_b)
    assert ov2["reference_attributions"] == {
        "admission_official": "plan_difference",
        **{ref: (None if ref == sel_b else "plan_difference") for ref in by_role.values()},
    }


def test_reference_only_withdrawn_pinned_batch_records_is_pinned_and_rebuilt_identity_stays_false(candidate_case):
    """根因簇 #10：正式采用 B1/B2/B3 → 公开钉死 B2 → 公开撤出 B2/B3 → 只受理 B1，持久账单中 B2 记 is_pinned=1、
    B3 记 is_pinned=0；随后删除 B2 并用同批号重建新身份再运行，旧永久身份 B2 记 is_pinned=0。"""
    from tests.workbench.batch_support import BASE as BATCH_BASE
    from tests.workbench.batch_support import batch_route_client

    case = candidate_case
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", unit_us=HOUR_US)
    case.batch("B3", due_date="2026-09-25")
    case.operation("B3", unit_us=HOUR_US)
    case.conn.commit()
    _, v1_refs = compute(case, case.settings("B1", "B2", "B3"))
    adopter = service(case.conn)
    v1 = adopter.adopt(v1_refs[0], preview(case, v1_refs[0]), "r3-pin-wd-v1-adopt", INTENT)["data"]["official_plan"]
    b1_ref, b2_ref, b3_ref = case.ref("batch", "B1"), case.ref("batch", "B2"), case.ref("batch", "B3")

    batch_client = batch_route_client(case.conn)
    pin_resp = batch_client.post(
        f"{BATCH_BASE}/{b2_ref}/pin",
        json={"request_key": "r3-pin-b2-000001", "input": {"pinned": True}},
    )
    assert pin_resp.status_code == 200 and pin_resp.get_json()["result"] == "committed", pin_resp.get_json()
    withdraw_batch(case.conn, "B2")
    withdraw_batch(case.conn, "B3")

    accepted1 = case.accept(key="r3-pin-wd-run-001", settings=case.settings("B1"))
    out1 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted1["run_ref"], admit_claim=nullcontext(True))
    assert out1 is not None and out1["state"] == "complete", out1
    cand1 = out1["candidates"][0]["candidate_ref"]

    repo = WorkbenchPlanImpactsRepository(case.conn)
    rows1 = {
        row["batch_ref"]: row
        for row in repo.list_impacts(
            target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
            target_ref=cand1,
            reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
            reference_ref=v1["plan_ref"],
        )
    }
    assert set(rows1) == {b1_ref, b2_ref, b3_ref}
    assert rows1[b2_ref]["details"]["membership_state"] == "reference_only"
    assert rows1[b2_ref]["color_tier"] == PlanImpactColorTier.NEUTRAL.value
    assert rows1[b2_ref]["is_pinned"] == 1
    assert rows1[b3_ref]["details"]["membership_state"] == "reference_only"
    assert rows1[b3_ref]["is_pinned"] == 0

    # 删掉 B2 并同批号重建新身份（即使新批也标钉死），原永久身份 b2_ref 已失效，账单中记 is_pinned=0。
    delete_batch(case.conn, "B2")
    case.batch("B2", due_date="2026-10-15")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    rebuilt_b2_ref = case.ref("batch", "B2")
    assert rebuilt_b2_ref != b2_ref

    accepted2 = case.accept(key="r3-pin-wd-run-002", settings=case.settings("B1"))
    out2 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted2["run_ref"], admit_claim=nullcontext(True))
    assert out2 is not None and out2["state"] == "complete", out2
    cand2 = out2["candidates"][0]["candidate_ref"]

    rows2 = {
        row["batch_ref"]: row
        for row in repo.list_impacts(
            target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
            target_ref=cand2,
            reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
            reference_ref=v1["plan_ref"],
        )
    }
    assert rows2[b2_ref]["details"]["membership_state"] == "reference_only"
    assert rows2[b2_ref]["is_pinned"] == 0


def test_aggregate_operation_changes_reads_plan_impacts_excluding_reference_only(candidate_case):
    """Wave 2：整受理工序变化聚合直接查 WorkbenchPlanImpacts（剔除 reference_only），无正式基准保持 no_admission_baseline。"""
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.decision import (
        operation_change_metrics_from_sql,
        unavailable_operation_change_metrics,
    )
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query

    case = candidate_case
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()

    # 1. 首排无正式基准：operation_change_metrics_from_sql 保持不可用与 no_admission_baseline 原因
    run1, refs1 = compute(case, case.settings("B1", "B2"))
    store = CandidateStore(case.conn)
    with store.snapshot():
        src_no_base = DecisionSource(
            store,
            run1,
            admitted_query=admit_decision_query(
                selected_candidate_ref=refs1[0],
                comparison_mode="admission_official",
            ),
        )
        assert operation_change_metrics_from_sql(src_no_base, refs1[0]) == unavailable_operation_change_metrics(
            src_no_base.active_operation_refs
        )
        assert operation_change_metrics_from_sql(src_no_base, refs1[0])["changed_operation_count"]["reason"]["code"] == (
            "no_admission_baseline"
        )
        # 候选自比：聚合来自 WorkbenchPlanImpacts，变化数为 0
        src_self = DecisionSource(
            store,
            run1,
            admitted_query=admit_decision_query(
                selected_candidate_ref=refs1[0],
                reference_candidate_ref=refs1[0],
                comparison_mode="candidates",
            ),
        )
        self_agg = src_self.pair_impact_aggregate(refs1[0])
        assert self_agg["all_comparable"] is True
        assert self_agg["total"] == 2 and self_agg["changed"] == 0 and self_agg["machines"] == 0
        self_metrics = operation_change_metrics_from_sql(src_self, refs1[0])
        assert self_metrics["changed_operation_count"]["value"] == 0
        assert self_metrics["machine_change_count"]["value"] == 0

    # 2. 采用后撤出 B2 形成 reference_only 行，aggregate_operation_changes 必须剔除 reference_only
    adopter = service(case.conn)
    v1 = adopter.adopt(refs1[0], preview(case, refs1[0]), "agg-impacts-v1-adopt", INTENT)["data"]["official_plan"]
    withdraw_batch(case.conn, "B2")
    accepted2 = case.accept(key="agg-impacts-run-002", settings=case.settings("B1"))
    out2 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted2["run_ref"], admit_claim=nullcontext(True))
    assert out2 is not None and out2["state"] == "complete", out2
    run2, cand2 = out2["run_ref"], out2["candidates"][0]["candidate_ref"]

    repo = WorkbenchPlanImpactsRepository(case.conn)
    all_rows = repo.list_impacts(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=cand2,
        reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
        reference_ref=v1["plan_ref"],
    )
    ref_only_rows = [r for r in all_rows if r["details"]["membership_state"] == "reference_only"]
    active_rows = [r for r in all_rows if r["details"]["membership_state"] != "reference_only"]
    assert ref_only_rows and all(r["details"]["comparable"] is False for r in ref_only_rows)
    assert active_rows and all(r["details"]["comparable"] is True for r in active_rows)
    agg = repo.aggregate_operation_changes(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=cand2,
        reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
        reference_ref=v1["plan_ref"],
    )
    assert agg["total"] == 1
    assert agg["all_comparable"] is True
    with store.snapshot():
        src_v2 = DecisionSource(
            store,
            run2,
            admitted_query=admit_decision_query(
                selected_candidate_ref=cand2,
                comparison_mode="admission_official",
            ),
        )
        metrics_v2 = operation_change_metrics_from_sql(src_v2, cand2)
        assert metrics_v2["changed_operation_count"]["value"] == agg["changed"]
        assert metrics_v2["machine_change_count"]["value"] == agg["machines"]


def test_m1_to_m2_completed_actual_keeps_positive_machine_change_count_independent_of_delivery_comparable(
    candidate_case,
):
    """P8-A5：原正式计划排在 M1，现场在 M2 完工转实绩且交期不可比（due_date 未指定或实绩口切换）时，
    op_changes_state == 'complete'，决策明细、值班台比较与 CSV 导出均保真返回 machine_change_count == 1。"""
    from tests.workbench.run_decision_support import add_pair

    case = candidate_case
    add_pair(case)
    case.conn.execute("UPDATE Batches SET due_date=NULL WHERE batch_id='B1'")
    case.conn.commit()
    _, v1_refs = compute(case, case.settings("B1", start_date="2026-09-09"))
    adopter = service(case.conn)
    v1 = adopter.adopt(v1_refs[0], preview(case, v1_refs[0]), "p8-a5-m1-v1-adopt", INTENT)["data"]["official_plan"]
    reported = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert reported["result"] == "committed", reported

    accepted = case.accept(key="p8-a5-m2-actual-run", settings=case.settings("B1", start_date="2026-09-09"))
    out = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert out is not None and out["state"] == "complete", out
    run_ref, cand_ref = out["run_ref"], out["candidates"][0]["candidate_ref"]

    client = api(case)
    dec_doc = detail(
        client, run_ref, "batches", selected_candidate_ref=cand_ref, comparison_mode="admission_official"
    )
    [dec_row] = dec_doc["data"]["items"]
    assert dec_row["delivery_comparable"] is False
    assert dec_row["operation_changes_state"] == "complete"
    assert dec_row["machine_change_count"] == 1

    dashboard, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(cand_ref), **FIRST_READ)
    [dash_row] = dashboard["batches"]
    assert dash_row["delivery_comparable"] is False
    assert dash_row["machine_change_count"] == 1

    csv_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": cand_ref,
            "comparison_mode": "admission_official",
            "section": "batches",
            "format": "csv",
            "snapshot_ref": dec_doc["meta"]["snapshot_ref"],
        },
    )
    assert csv_resp.status_code == 200
    [csv_row] = list(csv.DictReader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
    assert csv_row["换设备工序数"] == "1"
