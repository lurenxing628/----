"""Complete cohorts and remaining requirements use shared delivery/work facts."""

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from typing import Optional

import pytest

from core.algorithm_runtime.operation_effort import internal_operation_effort
from core.models.batch import parse_stored_due_date
from core.services.workbench.facts.common_completed_delivery import (
    common_completed_delivery_with_comparability,
)
from core.services.workbench.facts.completion_scope import (
    attach_remaining_operations,
    completion_groups,
    project_completion_summary,
)
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryTask,
    delivery_pair_comparable,
    delivery_summary,
    project_delivery_batch,
)
from core.services.workbench.facts.preparation_projection import project_operation_effort
from core.services.workbench.run.decision_session import decision_read
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.algo_operations import make_algo_op, make_batch
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import operation_ref


def batch_item(
    ref,
    *,
    arranged=("op-1",),
    expected=("op-1",),
    deferred=(),
    finish="2026-10-13T12:00:00",
    due: Optional[str] = "2026-10-13",
    batch_issues=(),
):
    batch = {"batch_id": ref, "part_no": "P1", "part_name": "零件", "quantity": 10, "priority": "normal", "due_date": due}
    tasks = tuple(DeliveryTask(key, datetime.fromisoformat(finish)) for key in arranged)
    return project_delivery_batch(DeliveryBatch(batch, parse_stored_due_date(due), ref, frozenset(expected), tasks, False,
                                                tuple(batch_issues)),
                                  deferred_operation_refs=frozenset(deferred))


def work_item(ref, batch_ref, *, allocation="unplanned", runtime=True, sequence=1):
    """One ``preparation_work_items`` row: an unarranged operation joined to its disposition."""
    operation = make_algo_op(id=sequence, batch_id=batch_ref, setup_hours=2, unit_hours=0.5)
    effort = (internal_operation_effort(operation, make_batch(batch_id=batch_ref, quantity=10), remaining_quantity=10, slot_quantity=10).to_dict()
              if runtime else None)
    standard = {"basis": "archived_operation_standard", "setup_standard_hours": 2, "unit_standard_hours": 0.5,
                "target_quantity": 10, "remaining_quantity": 10, "standard_total_hours": 7,
                "state": "complete", "reason": None}
    row = project_operation_effort(effort, standard, allocation_state=allocation, source="internal",
                                  execution={"execution_state": "unreported", "target_quantity": 10,
                                             "target_basis": "batch", "remaining_quantity": 10},
                                  evidence_source=None)
    return {**row, "operation_ref": ref, "batch_ref": batch_ref, "sequence": sequence, "process_label": "工序",
            "arranged": False, "disposition": {"status": "skipped" if allocation == "deferred" else "eligible",
                "issues": [{"code": "material_not_ready", "message": "等待物料。"}] if allocation == "deferred" else []}}


def test_different_partial_results_compare_delivery_only_on_the_nonempty_common_completed_set():
    before = [batch_item("A", finish="2026-10-14T10:00:00"), batch_item("B", arranged=()),
              batch_item("C", finish="2026-10-14T03:00:00")]
    after = [batch_item("A", arranged=()), batch_item("B", finish="2026-10-14T00:30:00"), batch_item("C")]
    first = project_completion_summary(before, [work_item("b", "B")])
    second = project_completion_summary(after, [work_item("a", "A")])
    assert first["complete_batch_refs"] == ["A", "C"] and first["incomplete_batch_refs"] == ["B"]
    assert second["complete_batch_refs"] == ["B", "C"] and second["incomplete_batch_refs"] == ["A"]
    original = deepcopy((before, after))
    old_map = {row["batch_ref"]: row for row in before}
    new_map = {row["batch_ref"]: row for row in after}
    pair = common_completed_delivery_with_comparability(
        old_map,
        new_map,
        {ref: delivery_pair_comparable(old_map[ref], new_map[ref]) for ref in set(old_map) & set(new_map)},
    )
    assert pair["common_completed_batch_refs"] == ["C"]
    assert pair["common_delivery"]["delay_delta_hours"] == -3
    assert pair["common_delivery"]["overdue_delta_count"] == -1
    assert pair["common_delivery"]["before"]["batch_count"] == pair["common_delivery"]["after"]["batch_count"] == 1
    assert delivery_summary(before)["total_tardiness_hours"] is delivery_summary(after)["total_tardiness_hours"] is None
    assert (before, after) == original
    groups = completion_groups([
        {"candidate_ref": "first", "completion_scope": first},
        {"candidate_ref": "second", "completion_scope": second},
    ])
    assert [row["complete_batch_refs"] for row in groups] == [["A", "C"], ["B", "C"]]


def test_same_completed_group_preserves_distinct_unfinished_operation_prefixes():
    first = project_completion_summary([batch_item("B", expected=("op-1", "op-2", "op-3"))], [
        work_item("op-2", "B", sequence=2), work_item("op-3", "B", sequence=3)])
    second = project_completion_summary([batch_item("B", arranged=("op-1", "op-2"), expected=("op-1", "op-2", "op-3"))], [
        work_item("op-3", "B", sequence=3)])
    groups = completion_groups([
        {"candidate_ref": "second", "completion_scope": second},
        {"candidate_ref": "first", "completion_scope": first},
    ])
    assert groups == [{"source_available": True, "complete_batch_refs": [], "candidate_refs": ["first", "second"]}]
    assert first["unplanned_operation_refs"] == ["op-2", "op-3"]
    assert second["unplanned_operation_refs"] == ["op-3"]
    assert first["remaining_work"]["metrics"]["unplanned_setup_hours"]["value"] == 4
    assert second["remaining_work"]["metrics"]["unplanned_setup_hours"]["value"] == 2


def test_remaining_work_keeps_ordinary_deferred_unknown_and_original_measurements_separate():
    items = [batch_item("A"), batch_item("B", expected=("op-1", "op-2"), deferred=("op-2",)),
             batch_item("C", arranged=()), batch_item("D", batch_issues=("trial_constraints_blocked",))]
    work = [work_item("ordinary", "C"), work_item("waiting", "B", allocation="deferred", runtime=False, sequence=2)]
    original = deepcopy((items, work))
    scope = project_completion_summary(items, work, schedulable_coverage={"state": "partial", "missing_count": 1, "deferred_count": 1})
    assert scope["state"] == "partial" and scope["complete_batch_refs"] == ["A"]
    assert scope["incomplete_batch_refs"] == ["B", "C", "D"]
    assert scope["ordinary_incomplete_batch_refs"] == ["C"] and scope["deferred_batch_refs"] == ["B"]
    assert scope["unknown_batch_refs"] == ["D"]
    assert scope["unplanned_operation_refs"] == ["ordinary"] and scope["deferred_operation_refs"] == ["waiting"]
    assert [(row["batch_ref"], row["unplanned_operation_refs"], row["deferred_operation_refs"])
            for row in scope["remaining_batches"]] == [("B", [], ["waiting"]), ("C", ["ordinary"], []), ("D", [], [])]
    details = attach_remaining_operations(scope, work)
    batches = {row["batch_ref"]: row for row in details["remaining_batches"]}
    waiting, ordinary = batches["B"]["operations"][0], batches["C"]["operations"][0]
    assert waiting["required_standard_hours"] is None and waiting["standard"]["standard_total_hours"] == 7
    assert waiting["remaining_quantity"] == ordinary["remaining_quantity"] == 10
    assert ordinary["setup_standard_hours"] == 2 and ordinary["processing_standard_hours"] == 5 and ordinary["required_standard_hours"] == 7
    assert waiting["disposition_status"] == "skipped" and waiting["reasons"][0]["code"] == "material_not_ready"
    assert batches["D"]["operations"] == [] and "trial_constraints_blocked" in batches["D"]["issues"]
    metrics = scope["remaining_work"]["metrics"]
    assert metrics["pending_setup_hours"]["value"] is None and metrics["pending_setup_hours"]["known_subtotal"] == 2
    assert metrics["pending_setup_hours"]["unknown_count"] == 1
    assert (items, work) == original and scope["schedulable"]["missing_count"] == 1


@pytest.mark.parametrize("case,state,refs,reason", [("empty", "unavailable", [], "common_completed_set_empty"),
                                                    ("unspecified", "not_applicable", ["B"], "common_due_unspecified"),
                                                    ("invalid", "unavailable", ["B"], "common_due_invalid")])
def test_empty_unspecified_and_invalid_common_due_scopes_never_create_zero_benefits(case, state, refs, reason):
    due = "9999-12-31" if case == "unspecified" else None if case == "invalid" else "2026-10-13"
    before = [batch_item("B", due=due)]
    after = [batch_item("B", arranged=() if case == "empty" else ("op-1",), due=due)]
    old_map = {row["batch_ref"]: row for row in before}
    new_map = {row["batch_ref"]: row for row in after}
    pair = common_completed_delivery_with_comparability(
        old_map,
        new_map,
        {ref: delivery_pair_comparable(old_map[ref], new_map[ref]) for ref in set(old_map) & set(new_map)},
    )
    assert pair["common_completed_batch_refs"] == refs
    common = pair["common_delivery"]
    # 空集合没有可对照的批次：两侧定型为缺少资料，不是“本范围未指定交期”。
    assert common["before"]["state"] == common["after"]["state"] == state
    assert common["delay_delta_hours"] is common["overdue_delta_count"] is None
    assert common["batch_count"] == len(refs) and common["reason"]["code"] == reason


def _b1_candidate(case, key):
    """按 B1 真实排产一次，返回这次排产与它的首个候选。"""
    accepted = case.accept(key="completion-scope-run-" + key, settings=case.settings("B1"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    return run["run_ref"], run["candidates"][0]["candidate_ref"]


def test_official_reference_counts_an_operation_added_after_publication_only_scope_wide(candidate_case):
    """正式参照按发布时的成员判交付：B1 发布时的工序已排齐，B1 算已排齐、不进分批剩余；发布后才补进 B1 的工序仍是
    全局未安排与剩余工时的一员，摘要与明细展开同一份成员。"""
    case = candidate_case
    _, official = _b1_candidate(case, "official")
    adopter = service(case.conn)
    checked = adopter.preview(official)
    assert checked["validation"]["can_adopt"], checked
    adopted = adopter.adopt(official, checked["write_context"]["write_token"], "completion-scope-adopt", INTENT)
    assert adopted["result"] == "committed", adopted
    added = case.operation("B1", seq=20, setup_hours=1, unit_hours=0.5)
    case.conn.commit()
    run_ref, selected = _b1_candidate(case, "after-added")
    query = admit_decision_query(selected_candidate_ref=selected, comparison_mode="admission_official")
    with decision_read(case.conn, run_ref, admitted_query=query) as source:
        scope = source.completion.scope("reference")
        details = source.completion.scope("reference", details=True)
    added_ref = operation_ref(case, added)
    assert scope["complete_batch_refs"] == [case.ref("batch", "B1")] and scope["incomplete_batch_refs"] == []
    assert scope["remaining_batches"] == details["remaining_batches"] == []
    assert scope["unplanned_operation_refs"] == [added_ref] and scope["deferred_operation_refs"] == []
    remaining = scope["remaining_work"]
    assert remaining["coverage"]["unplanned"] == [added_ref]
    assert remaining["metrics"]["unplanned_setup_hours"]["total_count"] == 1
