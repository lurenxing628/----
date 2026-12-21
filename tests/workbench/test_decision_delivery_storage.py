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
from core.services.workbench.facts.decision_delivery import admit_decision_delivery, admit_official_delivery
from core.services.workbench.facts.delivery_projection import DeliveryRequest
from core.services.workbench.run import decision_queries, decision_source
from core.services.workbench.run.decision_preparation_queries import (
    load_preparation_details,
    normalize_preparation_filters,
)
from core.services.workbench.run.decision_queries import load_decision_details, normalize_filters
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_decision_support import FIRST_READ, read_view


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
    request = DeliveryRequest()
    indices = admit_decision_delivery(
        request, facts, tasks, batch_refs, deferred_refs=source.deferred_refs,
        incomplete_batch_ids=frozenset(incomplete), intervals=source.task_intervals(candidate_ref),
        closed_out=closed_out_delivery(facts, source.closed_out_operation_refs), actual_refs=captured_actual_operation_refs(facts))
    assert [{k: v for k, v in row.items() if k != "delay_diagnosis"} for row in delivery] == request.project().rows(indices)
    assert next(row for row in delivery if row["batch_ref"] == case.ref("batch", "B2"))["delay_diagnosis"]["kind"] == "incomplete"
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
    assert fresh._archive is None
    # 同一请求已解码过整份逐批详情后，逐批单独读取仍与整份里的同一批一致。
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


def test_candidate_comparison_calls_the_kernel_only_after_its_read_snapshot(candidate_case, monkeypatch):
    """看板候选比较的对照侧固定是受理时的正式计划（``analysis_source``）：排产时没有正式计划与有正式计划两种运行，
    整轮与单批都读得出，每一帧内核调用时这条连接上都没有读事务。整轮比较的两侧汇总与（同为整轮或为空的）共同排齐汇总
    都不现算，不发交期判定帧；单批是受理范围的真子集，只在一帧交期判定里现算这一批两侧的一对汇总（两组各一行、
    不同行），共同排齐汇总复用这一对（两侧都排齐）或为空集合（排产时没有正式计划）。"""
    from contextlib import nullcontext
    from datetime import datetime

    from core.infrastructure.kernel_session import KernelSession
    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.infrastructure.wire_codec import BIT_DELIVERY_VERDICT
    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    settings = case.settings("B1", "B2")
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    calls = []
    project = KernelSession.project

    def observed(session, request):
        groups = ([row.member_count for row in request.dlv_summary_groups],
                  [row.batch_idx for row in request.dlv_summary_members], len(request.dlv_batches))
        calls.append((request.output_mask, (case.conn.in_transaction, has_active_transaction_on_current_thread()), groups))
        return project(session, request)

    monkeypatch.setattr(KernelSession, "project", observed)

    def delivery_groups():
        return [groups for mask, _state, groups in calls if mask & BIT_DELIVERY_VERDICT]

    def compared(candidate_ref):
        calls.clear()
        whole, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(candidate_ref), **FIRST_READ)
        assert sorted(row["batch_ref"] for row in whole["batches"]) == sorted([b1_ref, b2_ref])
        assert calls and delivery_groups() == []
        whole_calls = len(calls)
        single, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(candidate_ref, batch_ref=b1_ref), **FIRST_READ)
        assert [row["batch_ref"] for row in single["batches"]] == [b1_ref]
        # 一帧：两侧各一行，两组各含其中一行。
        assert len(calls) > whole_calls and delivery_groups() == [([1, 1], [0, 1], 2)]
        assert all(state == (False, False) for _mask, state, _groups in calls), calls
        overdue, = [item for item in single["tradeoffs"]["all_differences"] if item["metric_key"] == "overdue_count"]
        return whole["baseline"]["available"], single["baseline"]["available"], overdue["compared_batch_count"]

    _, first_refs = compute(case, settings)
    assert compared(first_refs[0]) == (False, False, 0)
    service(case.conn).adopt(first_refs[0], preview(case, first_refs[0]), "comparison-kernel-adopt-0001", INTENT)
    accepted = case.accept(key="comparison-kernel-run-0002", settings=settings)
    out = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert out["state"] == "complete", out
    assert compared(out["candidates"][0]["candidate_ref"]) == (True, True, 1)


def test_whole_admission_reads_reuse_archived_delivery_summaries_and_summarize_only_subsets(candidate_case, monkeypatch):
    """候选全量分析、看板整轮比较与受理时正式时间轴读整轮受理批次时，两侧交付汇总就是归档的那份；只有真子集才在一帧
    交期判定里现算：整轮比较里只有两侧都排齐的共同批次（这里未齐套的 B3 两侧都没排齐，两侧各一组），正式时间轴只看
    多批中的一批。正式版本的批次（B1、B2）都在本轮受理批次里时，整版正式计划就是正式侧保存的整轮受理交付行与归档汇总，
    也不发帧，与按这一版自己的批次与安排现算的逐位相同。各读法交出的汇总都与把它的交付行再交内核汇总相同。"""
    from contextlib import nullcontext
    from datetime import datetime

    from core.infrastructure.kernel_session import KernelSession
    from core.infrastructure.wire_codec import BIT_DELIVERY_VERDICT
    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.facts.delivery_projection import delivery_summary
    from core.services.workbench.run.candidate_analysis import read_candidate_analysis
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison
    from core.services.workbench.run.decision_workspace import load_reference_workspace
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.batch("B3", ready_status="no")
    case.operation("B3")
    case.conn.commit()
    _, first_refs = compute(case, case.settings("B1", "B2"))
    service(case.conn).adopt(first_refs[0], preview(case, first_refs[0]), "archived-summary-reads-adopt-0001", INTENT)
    accepted = case.accept(key="archived-summary-reads-run-0002", settings=case.settings("B1", "B2", "B3"))
    out = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert out["state"] == "partial", out
    run_ref, candidate_ref = out["run_ref"], out["candidates"][0]["candidate_ref"]
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    frames = []
    project = KernelSession.project

    def observed(session, request):
        if request.output_mask & BIT_DELIVERY_VERDICT:
            frames.append([row.member_count for row in request.dlv_summary_groups])
        return project(session, request)

    monkeypatch.setattr(KernelSession, "project", observed)

    def delivery_frames(read):
        frames.clear()
        return read(), list(frames)

    analysis, sent = delivery_frames(lambda: read_candidate_analysis(case.conn, candidate_ref, **FIRST_READ)[0])
    assert (sent, analysis["batch_count"]) == ([], 3)
    assert analysis["before_metrics"]["overdue_count"]["total_count"] == 3
    comparison, sent = delivery_frames(
        lambda: read_candidate_comparison(case.conn, RunCandidateReadScope(candidate_ref), **FIRST_READ)[0])
    assert sent == [[2, 2]]
    overdue, = [item for item in comparison["tradeoffs"]["all_differences"] if item["metric_key"] == "overdue_count"]
    assert (overdue["compared_batch_count"], overdue["sample_compared_batch_refs"]) == (2, sorted([b1_ref, b2_ref]))
    for side in ("before", "after"):
        summary = {key: value for key, value in comparison["summary"][side].items() if key != "changeovers"}
        assert summary == delivery_summary([row[side] for row in comparison["batches"]]), side

    def workspace(view, batch_ref):
        query = admit_decision_query(selected_candidate_ref=candidate_ref, comparison_mode="admission_official",
                                     resource_view=view)
        return read_view(load_reference_workspace, case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                         admitted_query=query, batch_ref=batch_ref)[0]["delivery_risks"]

    for view, batch_ref, expected in (("selected_batches", None, ([], 3)), ("selected_batches", b1_ref, ([[1]], 1)),
                                      ("full_candidate", None, ([], 3))):
        risks, sent = delivery_frames(lambda: workspace(view, batch_ref))
        assert (sent, risks["batch_count"]) == expected, (view, batch_ref)
        assert risks["summary"] == delivery_summary(risks["items"]), (view, batch_ref)

    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(store, run_ref, admitted_query=admit_decision_query(
            selected_candidate_ref=candidate_ref, comparison_mode="admission_official", resource_view="full_candidate"))
        assert source.facts.baseline_batch_refs == {b1_ref, b2_ref} < set(source.batch_refs)
        request = DeliveryRequest()
        indices = admit_official_delivery(request, source.facts, source.official_details["tasks"], source.batch_refs,
                                          admitted_batch_refs=frozenset(source.batch_refs),
                                          intervals=source.task_intervals("reference"))
        group = request.summary(indices)
    projected = request.project()
    whole = workspace("full_candidate", None)
    assert all(isinstance(row["last_operations"], list) for row in whole["items"])
    assert (
        [{k: v for k, v in row.items() if k not in ("delay_diagnosis", "last_operations")} for row in whole["items"]],
        whole["summary"],
    ) == (
        projected.rows(indices), projected.summary(group),
    )


def test_whole_admission_archived_delivery_summary_is_the_kernel_summary_of_its_saved_rows(candidate_case):
    """整轮受理范围复用归档交期汇总的依据：受理时没有与有正式计划两种运行里，正式侧与每个候选的归档汇总
    （``side_delivery_summary``）与把这侧保存的整轮交付行再交内核汇总（``delivery_summary``）逐字段相同；样例里
    准时、超期、未排齐与交期清空的批次都有。"""
    from contextlib import nullcontext
    from datetime import datetime

    from core.models.duration import HOUR_US
    from core.services.workbench.facts.delivery_projection import delivery_summary
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    case = candidate_case
    case.batch("B2", due_date="2026-09-09")
    case.operation("B2", unit_us=4 * HOUR_US)
    case.batch("B3", ready_status="no")
    case.operation("B3")
    case.batch("B4", due_date=None)
    case.operation("B4")
    case.conn.commit()

    def archived_and_resummarized(run_ref, candidate_refs, batch_count):
        store = CandidateStore(case.conn)
        with store.snapshot():
            source = DecisionSource(store, run_ref, admitted_query=admit_decision_query(
                comparison_mode="admission_official", selected_candidate_ref=candidate_refs[0]))
            sides = [(source.side_delivery_summary(key), source.delivery(key)) for key in ("reference", *candidate_refs)]
        assert len(source.batch_refs) == batch_count
        for archived, rows in sides:
            assert [row["batch_ref"] for row in rows] == source.batch_refs
            assert archived == delivery_summary(rows)
        return [archived for archived, _rows in sides]

    def counts(summary):
        return {key: summary[key] for key in ("state", "known_on_time_count", "known_overdue_count", "invalid_due_count",
                                              "unknown_due_count", "incomplete_batch_count")}

    # 交期清空的批次计为交期无效，与未排齐的批次同是未知。
    run_ref, first_refs = compute(case, case.settings("B1", "B2", "B4"))
    unbased, *first = archived_and_resummarized(run_ref, first_refs, 3)
    assert counts(unbased) == {"state": "unavailable", "known_on_time_count": 0, "known_overdue_count": 0,
                               "invalid_due_count": 1, "unknown_due_count": 3, "incomplete_batch_count": 3}
    assert first and all(counts(summary) == {
        "state": "partial", "known_on_time_count": 1, "known_overdue_count": 1, "invalid_due_count": 1,
        "unknown_due_count": 1, "incomplete_batch_count": 0} for summary in first)
    service(case.conn).adopt(first_refs[0], preview(case, first_refs[0]), "archived-summary-adopt-0001", INTENT)
    accepted = case.accept(key="archived-summary-run-0002", settings=case.settings("B1", "B2", "B3", "B4"))
    out = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    # 未齐套的 B3 本次跳过，运行部分完成。
    assert out["state"] == "partial", out
    official, *second = archived_and_resummarized(out["run_ref"], [row["candidate_ref"] for row in out["candidates"]], 4)
    assert second and all(counts(summary) == {
        "state": "partial", "known_on_time_count": 1, "known_overdue_count": 1, "invalid_due_count": 1,
        "unknown_due_count": 2, "incomplete_batch_count": 1} for summary in (official, *second))


def test_one_request_decodes_each_saved_batch_detail_once(candidate_case, monkeypatch):
    """所选方案就是比较基准时，两侧读的是同一行保存的批次明细：只对当页与页外保留批次按需点查，
    不解码无关批次，且单请求内每批只解码一次。"""
    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    # 每次解码一行保存的批次交付：整份逐批详情或只取其中的交付行，都按它所属的批次计。
    decoded = Counter()

    def saved_batch_ref(raw):
        saved = json.loads(raw)
        return (saved["delivery"] if "task_bounds_us" in saved else saved)["batch_ref"]

    for module in (decision_source, decision_queries):
        def counting(raw, expected, _original=module.read_stored_json):
            if '"delivery_source"' in raw:
                decoded[saved_batch_ref(raw)] += 1
            return _original(raw, expected)

        monkeypatch.setattr(module, "read_stored_json", counting)
    kept = case.ref("batch", "B2")
    for change_kind, page_refs in (("all", sorted(case.ref("batch", code) for code in ("B1", "B2"))), ("changed", [])):
        decoded.clear()
        data, _ = read_view(load_decision_details,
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
        assert set(decoded) == expected_refs and set(decoded.values()) == {1}
    decoded.clear()
    prep_data, _ = read_view(load_preparation_details,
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
    单批钻取只读命中的受理批；正式版独有批（撤出批）没有受理侧行，按该单批投影版本记录；整版视图有这样的批次时，
    全部批次按版本记录一次投影。工作区每次读都只发一帧交期判定：受理批只把保存行交内核做子集汇总，独有批与整版带着
    工序按版本记录判定。"""
    from contextlib import nullcontext
    from datetime import datetime

    from core.infrastructure.kernel_session import KernelSession
    from core.infrastructure.wire_codec import BIT_DELIVERY_VERDICT
    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.run import decision_workspace
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison
    from core.services.workbench.run.decision_queries import admit_detail_filters, decision_export_items
    from core.services.workbench.run.decision_workspace import load_reference_workspace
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
    out = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert out is not None and out["state"] == "complete", out
    run_ref, cand_ref = out["run_ref"], out["candidates"][0]["candidate_ref"]
    b1_ref, b2_ref, b3_ref = case.ref("batch", "B1"), case.ref("batch", "B2"), case.ref("batch", "B3")

    # 按批次读保存行的两种读法：整份逐批详情（``detail``）与只取其中交付行的窄读（``delivery``）。
    ref_reads = []

    def tracked(read, orig):
        def tracked_for_refs(self, r_ref, side_key, batch_refs):
            ref_reads.append((read, side_key, list(batch_refs)))
            return orig(self, r_ref, side_key, batch_refs)
        return tracked_for_refs

    monkeypatch.setattr(WorkbenchRunRepository, "side_batch_details_for_refs",
                        tracked("detail", WorkbenchRunRepository.side_batch_details_for_refs))
    monkeypatch.setattr(WorkbenchRunRepository, "side_batch_deliveries_for_refs",
                        tracked("delivery", WorkbenchRunRepository.side_batch_deliveries_for_refs))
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
    # 导出两侧都只窄读所选批次的交付行。
    assert ref_reads == [("delivery", "official", [b1_ref]), ("delivery", cand_ref, [b1_ref])]

    ref_reads.clear()
    comp_doc, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(cand_ref, batch_ref=b1_ref), **FIRST_READ)
    assert [row["batch_ref"] for row in comp_doc["batches"]] == [b1_ref]
    # 参照侧只要交付行；候选侧还要并列末道工序，读这一批的整份逐批详情。
    assert ref_reads == [("delivery", "official", [b1_ref]), ("detail", cand_ref, [b1_ref])]

    ref_reads.clear()
    projected_batches = []
    orig_admit = decision_workspace.admit_official_delivery

    def tracked_admit(request, facts, tasks, batch_refs, **kwargs):
        projected_batches.append(list(batch_refs))
        return orig_admit(request, facts, tasks, batch_refs, **kwargs)

    monkeypatch.setattr(decision_workspace, "admit_official_delivery", tracked_admit)
    # 每个带交期判定位的帧：(批次行数, 工序行数, 各汇总组成员数)。
    delivery_frames = []
    project = KernelSession.project

    def observed(session, request):
        if request.output_mask & BIT_DELIVERY_VERDICT:
            delivery_frames.append((len(request.dlv_batches), len(request.dlv_operations),
                                    [row.member_count for row in request.dlv_summary_groups]))
        return project(session, request)

    monkeypatch.setattr(KernelSession, "project", observed)
    ws_admitted, _ = read_view(load_reference_workspace,
        case.conn, run_ref, bind_snapshot=lambda scope, state: state, admitted_query=query, batch_ref=b1_ref
    )
    assert [row["batch_ref"] for row in ws_admitted["delivery_risks"]["items"]] == [b1_ref]
    assert ref_reads == [("delivery", "official", [b1_ref])] and projected_batches == []
    # 受理内单批只把正式侧保存的那一行交内核做子集汇总，不按正式版工序投影。
    assert delivery_frames == [(1, 0, [1])]

    ref_reads.clear()
    delivery_frames.clear()
    full_query = admit_decision_query(
        comparison_mode="admission_official", selected_candidate_ref=cand_ref, resource_view="full_candidate"
    )
    ws_extra, _ = read_view(load_reference_workspace,
        case.conn, run_ref, bind_snapshot=lambda scope, state: state, admitted_query=full_query, batch_ref=b3_ref
    )
    assert [row["batch_ref"] for row in ws_extra["delivery_risks"]["items"]] == [b3_ref]
    assert ref_reads == [] and projected_batches == [[b3_ref]]
    (b3_frame,) = delivery_frames
    assert b3_frame[0] == 1 and b3_frame[1] > 0

    # 正式版还有本轮没受理的批次（撤出的 B3）：已受理批次窄读正式侧已存行，仅未受理额外批次（B3）按版本归档补算并同帧汇总。
    projected_batches.clear()
    delivery_frames.clear()
    ws_whole, _ = read_view(load_reference_workspace,
        case.conn, run_ref, bind_snapshot=lambda scope, state: state, admitted_query=full_query
    )
    whole_refs = sorted([b1_ref, b2_ref, b3_ref])
    assert [row["batch_ref"] for row in ws_whole["delivery_risks"]["items"]] == whole_refs
    assert ref_reads == [("delivery", "official", sorted([b1_ref, b2_ref]))] and projected_batches == [[b3_ref]]
    (whole_frame,) = delivery_frames
    assert whole_frame[0] == 3 and whole_frame[1] > 0


def test_recommendation_and_all_exports_read_each_side_delivery_once(candidate_case, monkeypatch):
    """推荐与全量导出先整侧读各方交付，摘要要的共同排齐批次交付行取自同一份读取：共同排齐只有一部分批次时，候选侧
    每批逐批详情只读一次，正式侧只用正式投影，不再按批窄读交付行。"""
    from contextlib import nullcontext
    from datetime import datetime

    from core.services.workbench.run.decision_export import read_decision_export
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from data.repositories.workbench_run_repo import WorkbenchRunRepository
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    case = candidate_case
    _, v1_refs = compute(case)
    service(case.conn).adopt(v1_refs[0], preview(case, v1_refs[0]), "export-once-adopt-v1", INTENT)
    # B2 是采用之后新建的批次，正式计划里没有它：两批都受理，共同排齐只有 B1。
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    accepted = case.accept(key="export-once-run-0002", settings=case.settings("B1", "B2"))
    out = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True))
    assert out is not None and out["state"] == "complete", out
    run_ref = out["run_ref"]
    cand_refs = [row["candidate_ref"] for row in out["candidates"]]
    b1_ref, batch_refs = case.ref("batch", "B1"), sorted(case.ref("batch", code) for code in ("B1", "B2"))
    query = admit_decision_query(comparison_mode="admission_official", selected_candidate_ref=cand_refs[0])
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(store, run_ref, admitted_query=query)
        recommended = source.basis["selected_candidate_ref"]
        assert source.batch_refs == batch_refs and source.completion.common_refs(recommended) == [b1_ref]

    reads = []
    orig_details = WorkbenchRunRepository.side_batch_details

    def tracked_details(self, r_ref, side_key):
        for batch_ref, raw in orig_details(self, r_ref, side_key):
            reads.append(("detail", side_key, batch_ref))
            yield batch_ref, raw

    def tracked_for_refs(read, orig):
        def tracked(self, r_ref, side_key, refs):
            fetched = orig(self, r_ref, side_key, refs)
            reads.extend((read, side_key, ref) for ref in fetched)
            return fetched
        return tracked

    monkeypatch.setattr(WorkbenchRunRepository, "side_batch_details", tracked_details)
    monkeypatch.setattr(WorkbenchRunRepository, "side_batch_details_for_refs",
                        tracked_for_refs("detail", WorkbenchRunRepository.side_batch_details_for_refs))
    monkeypatch.setattr(WorkbenchRunRepository, "side_batch_deliveries_for_refs",
                        tracked_for_refs("delivery", WorkbenchRunRepository.side_batch_deliveries_for_refs))
    for section in ("recommendation", "all"):
        reads.clear()
        read_decision_export(case.conn, run_ref, section, **FIRST_READ, comparison_mode="admission_official",
                             selected_candidate_ref=cand_refs[0])
        assert Counter(reads) == Counter(("detail", ref, batch_ref) for ref in cand_refs for batch_ref in batch_refs), (
            section, reads)
