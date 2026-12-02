"""候选交付只存一份：决策读取按批次永久编号顺序读出分页表保存的整行交付，同一请求里每条只解码一次。"""

from collections import Counter

from core.services.workbench.facts.candidate_delivery import captured_actual_operation_ids
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_delivery import project_decision_delivery
from core.services.workbench.run import decision_queries, decision_source
from core.services.workbench.run.decision_preparation_queries import (
    normalize_preparation_filters,
    read_preparation_details,
)
from core.services.workbench.run.decision_queries import normalize_filters, read_decision_details
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute


def test_candidate_delivery_is_each_batch_saved_row_in_permanent_batch_order(candidate_case):
    case = candidate_case
    case.batch("B2", ready_status="no")
    case.operation("B2")
    case.batch("B3")
    case.operation("B3")
    case.conn.commit()
    run_ref, candidate_refs = compute(case, case.settings("B1", "B2", "B3"))
    candidate_ref = candidate_refs[0]
    batch_refs = sorted(case.ref("batch", code) for code in ("B1", "B2", "B3"))
    source = DecisionSource(CandidateStore(case.conn), run_ref)
    facts = source.facts
    delivery = source.delivery(candidate_ref)
    # 与保存时同口径现算的整行交付逐位一致，顺序即批次永久编号顺序。
    assert delivery == project_decision_delivery(
        facts, source.tasks(candidate_ref), batch_refs, candidate=source.candidate_record(candidate_ref),
        deferred_ids={facts.operations[ref] for ref in source.deferred_refs}, intervals=source.task_intervals(candidate_ref),
        closed_out_ids=frozenset(facts.operations[ref] for ref in source.closed_out_operation_refs),
        actual_ids=captured_actual_operation_ids(facts))
    assert [row["batch_ref"] for row in delivery] == batch_refs
    # 未齐套没排上的批次，完工、拖期与风险仍是未知，不是零。
    unscheduled = next(row for row in delivery if row["batch_ref"] == case.ref("batch", "B2"))
    assert (unscheduled["completion_state"], unscheduled["risk"]) == ("incomplete", "unknown")
    assert (unscheduled["planned_finish"], unscheduled["is_overdue"], unscheduled["delay_hours"]) == (None, None, None)
    assert "operations_unscheduled" in unscheduled["issues"]
    # 同次候选比较的参照默认就是所选候选，读同一侧。
    assert source.reference_ref == candidate_ref and source.delivery("reference") == delivery
    detail = source.delivery_detail(candidate_ref)
    assert [{key: value for key, value in row.items() if key != "last_operations"} for row in detail] == delivery
    # 单批读取只读该批保存行、只投影该批安排任务，并列最晚完工的末道工序与整次读取同一口径。
    b1_ref = case.ref("batch", "B1")
    b1_detail = next(row for row in detail if row["batch_ref"] == b1_ref)
    fresh = DecisionSource(CandidateStore(case.conn), run_ref)
    assert fresh.batch_delivery_detail(candidate_ref, b1_ref) == [b1_detail]
    assert "tasks" not in fresh.candidate_source(candidate_ref).__dict__
    assert len(fresh.candidate_source(candidate_ref)._task_by_row_ref) == 1
    assert len(fresh.candidate_source(candidate_ref).raw_tasks) == 2
    for row in detail:
        assert source.batch_delivery_detail(candidate_ref, row["batch_ref"]) == [row]


def test_one_request_decodes_each_saved_batch_detail_once(candidate_case, monkeypatch):
    """所选方案就是比较基准时，两侧读的是同一行保存的批次明细：整侧交付、当页行与保留批次在一次请求里共用同一份解码，
    保留批次不在当页时单独读这一批，也不再解码。"""
    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    decoded = Counter()
    for module in (decision_source, decision_queries):
        def counting(raw, expected, _original=module.read_stored_json):
            if '"task_bounds_us"' in raw:
                decoded[raw] += 1
            return _original(raw, expected)

        monkeypatch.setattr(module, "read_stored_json", counting)
    kept = case.ref("batch", "B2")
    for change_kind, page_refs in (("all", sorted(case.ref("batch", code) for code in ("B1", "B2"))), ("changed", [])):
        decoded.clear()
        data, _ = read_decision_details(
            case.conn,
            run_ref,
            "batches",
            bind_snapshot=lambda scope, state: state,
            filters=normalize_filters(
                "batches", change_kind=change_kind, selected_batch_ref=kept, sort="batch_id", order="asc"
            ),
            admitted_query=admit_decision_query(selected_candidate_ref=refs[0], reference_candidate_ref=refs[0]),
        )
        assert sorted(row["batch_ref"] for row in data["items"]) == page_refs
        assert data["selected_batch"]["batch_ref"] == kept
        assert len(decoded) == 2 and set(decoded.values()) == {1}
    decoded.clear()
    prep_data, _ = read_preparation_details(
        case.conn,
        run_ref,
        bind_snapshot=lambda scope, state: state,
        filters=normalize_preparation_filters("preparation"),
        admitted_query=admit_decision_query(selected_candidate_ref=refs[0], reference_candidate_ref=refs[0]),
    )
    assert len(prep_data["filter_options"]["batches"]) == 2
    assert len(decoded) == 0
