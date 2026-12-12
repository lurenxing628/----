"""候选交付只存一份：决策读取按批次永久编号顺序读出分页表保存的整行交付，同一请求里每条只解码一次。"""

import json
from collections import Counter

from core.services.workbench.facts.candidate_delivery import (
    captured_actual_operation_refs,
    closed_out_delivery,
    last_operations,
)
from core.services.workbench.facts.candidate_read_source import read_candidate_source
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
from tests.workbench.run_decision_support import FIRST_READ


def test_candidate_delivery_is_each_batch_saved_row_in_permanent_batch_order(candidate_case):
    case = candidate_case
    case.batch("B2", ready_status="no")
    case.operation("B2")
    case.batch("B3")
    case.operation("B3")
    case.operation("B3", seq=2)
    case.conn.commit()
    run_ref, candidate_refs = compute(case, case.settings("B1", "B2", "B3"))
    candidate_ref = candidate_refs[0]
    batch_refs = sorted(case.ref("batch", code) for code in ("B1", "B2", "B3"))
    store = CandidateStore(case.conn)
    source = DecisionSource(store, run_ref)
    facts = source.facts
    delivery = source.delivery(candidate_ref)
    tasks = read_candidate_source(store, candidate_ref).tasks
    # 与保存时同口径现算的整行交付逐位一致，顺序即批次永久编号顺序。
    incomplete = store.candidate(candidate_ref)["artifact"]["metrics"]["completion"]["incomplete_batch_ids"]
    assert delivery == project_decision_delivery(
        facts, tasks, batch_refs, deferred_refs=source.deferred_refs,
        incomplete_batch_ids=frozenset(incomplete), intervals=source.task_intervals(candidate_ref),
        closed_out=closed_out_delivery(facts, source.closed_out_operation_refs), actual_refs=captured_actual_operation_refs(facts))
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
    # 每批并列最晚完工的末道工序随逐批详情保存，与这批已排任务按任务序号现取的同一口径；未排齐的批次没有末道工序。
    saved_last = {row["batch_ref"]: row["last_operations"] for row in detail}
    assert saved_last == {row["batch_ref"]: last_operations(
        row, [task for task in tasks if task["batch_ref"] == row["batch_ref"]]) for row in delivery}
    assert [task["sequence"] for task in saved_last[case.ref("batch", "B3")]] == [2]
    assert saved_last[case.ref("batch", "B2")] == []
    # 末道工序只有候选比较与候选分析读，正式侧的逐批详情不存它。
    official_details = [json.loads(raw) for _, raw in source.repo.side_batch_details(run_ref, "official")]
    assert len(official_details) == len(batch_refs)
    assert all(set(saved) == {"delivery", "task_bounds_us"} for saved in official_details)
    # 单批读取只读该批保存行，不载入运行归档、不读候选任务，与整次读取同一份。
    b1_ref = case.ref("batch", "B1")
    b1_detail = next(row for row in detail if row["batch_ref"] == b1_ref)
    fresh = DecisionSource(CandidateStore(case.conn), run_ref)
    assert fresh.side_delivery_details(candidate_ref, [b1_ref]) == {b1_ref: b1_detail}
    assert fresh._saved_run is None
    for row in detail:
        assert source.side_delivery_details(candidate_ref, [row["batch_ref"]]) == {row["batch_ref"]: row}


def test_candidate_comparison_and_analysis_read_saved_last_operations_without_the_run_archive(candidate_case, monkeypatch):
    """看板候选比较（整轮与单批）和候选全量分析的批次交付对照，候选一侧只读逐批详情保存的交付行与并列末道工序：
    不载入运行归档、不读候选任务；末道工序与这批已排任务按任务序号现取的同一口径。"""
    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.run.candidate_analysis import read_candidate_analysis
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison

    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.operation("B2", seq=2)
    case.batch("B3", ready_status="no")
    case.operation("B3")
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2", "B3"))
    candidate_ref, b2_ref = refs[0], case.ref("batch", "B2")
    store = CandidateStore(case.conn)
    tasks = read_candidate_source(store, candidate_ref).tasks
    expected = {row["batch_ref"]: {**row, "last_operations": last_operations(
        row, [task for task in tasks if task["batch_ref"] == row["batch_ref"]])}
        for row in DecisionSource(store, run_ref).delivery(candidate_ref)}
    assert [task["sequence"] for task in expected[b2_ref]["last_operations"]] == [2]
    assert expected[case.ref("batch", "B3")]["last_operations"] == []

    def unread(*_args, **_kwargs):
        raise AssertionError("candidate comparison must not load the run archive or the candidate tasks")

    monkeypatch.setattr(decision_source, "load_saved_run", unread)
    monkeypatch.setattr(CandidateStore, "tasks", unread)
    analysis, _ = read_candidate_analysis(case.conn, candidate_ref, **FIRST_READ)
    whole, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(candidate_ref), **FIRST_READ)
    single, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(candidate_ref, batch_ref=b2_ref), **FIRST_READ)
    assert [row["batch_ref"] for row in single["batches"]] == [b2_ref]
    for data in (analysis, whole):
        assert sorted(row["batch_ref"] for row in data["batches"]) == sorted(expected)
    for data in (analysis, whole, single):
        assert all(row["after"] == expected[row["batch_ref"]] for row in data["batches"])


def test_one_request_decodes_each_saved_batch_detail_once(candidate_case, monkeypatch):
    """所选方案就是比较基准时，两侧读的是同一行保存的批次明细：只对当页与页外保留批次按需点查，
    不解码无关批次，且单请求内每批只解码一次。"""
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
        expected_refs = set(page_refs) | {kept}
        assert {json.loads(raw)["delivery"]["batch_ref"] for raw in decoded} == expected_refs
        assert len(decoded) == len(expected_refs) and set(decoded.values()) == {1}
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


def test_official_side_narrow_read_decodes_only_requested_batches(candidate_case, monkeypatch):
    """正式侧按物理 side_key='official' 与永久 batch_refs 窄读逐批详情表：单批导出、单批对比和正式参考工作区
    单批钻取只读命中的受理批；正式版独有批（撤出批）没有受理侧行，按该单批投影版本记录。"""
    from contextlib import nullcontext
    from datetime import datetime

    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.run import decision_workspace
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison
    from core.services.workbench.run.decision_queries import admit_detail_filters, decision_export_items
    from core.services.workbench.run.decision_workspace import read_reference_workspace
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from data.repositories.workbench_run_repo import WorkbenchRunRepository
    from tests.workbench.batch_support import withdraw_batch
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    case = candidate_case
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2")
    case.batch("B3", due_date="2026-09-25")
    case.operation("B3")
    case.conn.commit()
    _, v1_refs = compute(case, case.settings("B1", "B2", "B3"))
    service(case.conn).adopt(v1_refs[0], preview(case, v1_refs[0]), "narrow-off-v1-adopt", INTENT)
    withdraw_batch(case.conn, "B3")
    accepted = case.accept(key="narrow-off-run-0002", settings=case.settings("B1", "B2"))
    out = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert out is not None and out["state"] == "complete", out
    run_ref, cand_ref = out["run_ref"], out["candidates"][0]["candidate_ref"]
    b1_ref, b2_ref, b3_ref = case.ref("batch", "B1"), case.ref("batch", "B2"), case.ref("batch", "B3")

    ref_reads = []
    orig_for_refs = WorkbenchRunRepository.side_batch_details_for_refs

    def tracked_for_refs(self, r_ref, side_key, batch_refs):
        ref_reads.append((side_key, list(batch_refs)))
        return orig_for_refs(self, r_ref, side_key, batch_refs)

    monkeypatch.setattr(WorkbenchRunRepository, "side_batch_details_for_refs", tracked_for_refs)
    monkeypatch.setattr(
        DecisionSource,
        "delivery",
        lambda self, key: (_ for _ in ()).throw(AssertionError(f"narrow read must not call delivery({key!r})")),
    )

    query = admit_decision_query(comparison_mode="admission_official", selected_candidate_ref=cand_ref)
    with CandidateStore(case.conn).snapshot():
        src = DecisionSource(CandidateStore(case.conn), run_ref, admitted_query=query)
        rows = decision_export_items(src, admit_detail_filters(src, "batches", normalize_filters("batches", batch_ref=b1_ref)))
    assert [row["batch_ref"] for row in rows] == [b1_ref]
    assert ("official", [b1_ref]) in ref_reads and (cand_ref, [b1_ref]) in ref_reads
    assert all(b2_ref not in refs for _, refs in ref_reads)

    ref_reads.clear()
    comp_doc, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(cand_ref, batch_ref=b1_ref), **FIRST_READ)
    assert [row["batch_ref"] for row in comp_doc["batches"]] == [b1_ref]
    assert ref_reads == [("official", [b1_ref]), (cand_ref, [b1_ref])]

    ref_reads.clear()
    projected_batches = []
    orig_project = decision_workspace.project_official_delivery

    def tracked_project(facts, tasks, batch_refs, **kwargs):
        projected_batches.append(list(batch_refs))
        return orig_project(facts, tasks, batch_refs, **kwargs)

    monkeypatch.setattr(decision_workspace, "project_official_delivery", tracked_project)
    ws_admitted, _ = read_reference_workspace(
        case.conn, run_ref, bind_snapshot=lambda scope, state: state, admitted_query=query, batch_ref=b1_ref
    )
    assert [row["batch_ref"] for row in ws_admitted["delivery_risks"]["items"]] == [b1_ref]
    assert ref_reads == [("official", [b1_ref])] and projected_batches == []

    ref_reads.clear()
    full_query = admit_decision_query(
        comparison_mode="admission_official", selected_candidate_ref=cand_ref, resource_view="full_candidate"
    )
    ws_extra, _ = read_reference_workspace(
        case.conn, run_ref, bind_snapshot=lambda scope, state: state, admitted_query=full_query, batch_ref=b3_ref
    )
    assert [row["batch_ref"] for row in ws_extra["delivery_risks"]["items"]] == [b3_ref]
    assert ref_reads == [] and projected_batches == [[b3_ref]]
