"""Frozen full-scope Gantt graph from real worker output and adopted plans."""

import csv
from datetime import datetime, timedelta
from io import StringIO

from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.facts.gantt_graph import build_gantt_graph
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.plan.export import CSV_HEADERS, write_plan_export
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.run.candidates import (
    WorkbenchRunCandidateQueryService,
    build_candidate_workspace_base,
    project_candidate_workspace_from_base,
)
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.ea_zero_duration_support import adopt as adopt_points
from tests.workbench.piece_chain_support import adopt_candidate, piece_candidate, piece_layout
from tests.workbench.piece_chain_support import trial_case as trial_case  # noqa: F401
from tests.workbench.run_candidate_support import compute, public
from tests.workbench.run_decision_support import read_view


def candidate_workspace(case, candidate_ref, **scope):
    with candidate_read_snapshot(case.conn):
        source, candidate_dto = WorkbenchRunCandidateQueryService(case.conn).load_workspace_source(candidate_ref)
    base, raw_graph = build_candidate_workspace_base(source, candidate_dto=candidate_dto)
    data = project_candidate_workspace_from_base(base, RunCandidateReadScope(candidate_ref, **scope))
    data["gantt_graph"] = raw_graph
    public(data)
    return data


def plan_workspace(case, plan_ref, **scope):
    service = WorkbenchPlanQueryService(case.conn)
    read_scope = PlanReadScope(plan_ref, **scope)
    with service.read_snapshot() as context:
        workspace = service.workspace(context, read_scope)
        graph = service.gantt_graph(context, read_scope)
    data = workspace.project()
    summary_graph = data["gantt_graph"]
    graph_data = graph.project()
    assert graph_data["scope"] == data["scope"]
    full_graph = graph_data["gantt_graph"]
    if summary_graph["state"] == "available":
        assert summary_graph["nodes"] == []
        assert summary_graph["node_count"] == full_graph["node_count"] == len(full_graph["nodes"])
        assert summary_graph["nodes_complete"] == (summary_graph["node_count"] == 0)
        assert full_graph["nodes_complete"] is True
    else:
        assert summary_graph == full_graph
    data["gantt_graph"] = full_graph
    return data


def operation_refs(case):
    return {int(row[0]): row[1] for row in case.conn.execute(
        "SELECT source_key,ref FROM WorkbenchPlanSourceRefs WHERE active=1")}


def assert_mixed_graph(case, ids, data, *, candidate):
    graph = data["gantt_graph"]
    assert graph["state"] == "available" and graph["reason"] is None
    assert graph["scope"] == ("full_candidate" if candidate else "full_plan")
    if not candidate:
        assert set(data["projections"]["process_order"]) == {"state", "basis", "issues"}
    stored_refs = operation_refs(case)
    refs = {key: stored_refs[op_id] for key, op_id in ids.items()}
    nodes = {row["operation_ref"]: row for row in graph["nodes"]}
    assert set(nodes) == set(refs.values())
    task_refs = {row["operation_ref"]: row["row_ref" if candidate else "task_ref"] for row in data["tasks"]}
    process_labels = {row["operation_ref"]: row["process_label"] for row in data["tasks"]}
    assert {key: node["task_ref"] for key, node in nodes.items()} == task_refs
    for (piece, sequence), operation_ref in refs.items():
        assert nodes[operation_ref]["batch_id"] == "B1"
        assert nodes[operation_ref]["piece_id"] == piece
        assert nodes[operation_ref]["sequence"] == sequence
        assert nodes[operation_ref]["process_label"] == process_labels[operation_ref]
        if not candidate:
            assert nodes[operation_ref]["basis_kind"] == "planned"
            assert "segments" not in nodes[operation_ref]
    by_task = {row["task_ref"]: row["operation_ref"] for row in graph["nodes"]}
    assert "edges" not in graph
    actual = {(parent, node["operation_ref"], "process")
              for node in graph["nodes"] for parent in node["predecessor_operation_refs"]}
    expected = set()
    for piece in ("item-A", "item-B", "item-C"):
        for previous, following in (((None, 10), (piece, 20)), ((piece, 20), (piece, 30)),
                                    ((piece, 30), (None, 40))):
            expected.add((refs[previous], refs[following], "process"))
    assert actual == expected
    assert graph["critical_task_refs"]
    assert set(graph["critical_task_refs"]) <= set(by_task)
    assert graph["critical_edges"]
    for edge in graph["critical_edges"]:
        assert edge["from_task_ref"] in graph["critical_task_refs"]
        assert edge["to_task_ref"] in graph["critical_task_refs"]
        assert edge["edge_type"] in {"process", "machine", "operator"}
    return graph


def test_candidate_and_adopted_graph_keep_full_frozen_route_across_range_and_bom_changes(trial_case):
    case = trial_case
    ids, _, refs = piece_candidate(case)
    candidate = candidate_workspace(case, refs[0])
    candidate_graph = assert_mixed_graph(case, ids, candidate, candidate=True)
    plan_ref = adopt_candidate(case, refs[0])["data"]["official_plan"]["plan_ref"]
    plan = plan_workspace(case, plan_ref)
    plan_graph = assert_mixed_graph(case, ids, plan, candidate=False)

    # Only show the initial common operation; graph relations still cover its successors.
    first = min(candidate["tasks"], key=lambda row: row["start"])
    scope = {"range_start": first["start"], "range_end": first["end"]}
    for reader, ref, full_graph in ((candidate_workspace, refs[0], candidate_graph),
                                   (plan_workspace, plan_ref, plan_graph)):
        narrowed = reader(case, ref, **scope)
        assert 0 < len(narrowed["tasks"]) < len(ids)
        assert narrowed["gantt_graph"] == full_graph
    case.conn.execute("UPDATE BatchOperations SET unit_us=7200000000,op_type_name='Current renamed operation'")
    case.conn.execute("UPDATE Batches SET quantity=4 WHERE batch_id='B1'")
    case.conn.commit()

    assert candidate_workspace(case, refs[0])["gantt_graph"] == candidate_graph
    assert plan_workspace(case, plan_ref)["gantt_graph"] == plan_graph


def test_candidate_workspace_takes_its_critical_chain_from_the_kernel_after_the_read_snapshot(trial_case, monkeypatch):
    """候选工作区读一次调两帧真实内核：交期判定一帧、甘特关键链一帧，各帧调用时这条连接上都没有读事务（读快照已关闭），
    关键链原样映射进工作区。"""
    from core.infrastructure.kernel_session import KernelSession
    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.infrastructure.wire_codec import BIT_DELIVERY_VERDICT, BIT_GANTT_GRAPH

    case = trial_case
    _, _, refs = piece_candidate(case)
    calls = []
    project = KernelSession.project

    def observed(session, request):
        state = (case.conn.in_transaction, has_active_transaction_on_current_thread())
        response = project(session, request)
        calls.append((request.output_mask, state, response))
        return response

    monkeypatch.setattr(KernelSession, "project", observed)
    graph = candidate_workspace(case, refs[0])["gantt_graph"]
    assert sorted(mask for mask, _state, _response in calls) == sorted([BIT_DELIVERY_VERDICT, BIT_GANTT_GRAPH])
    assert all(state == (False, False) for _mask, state, _response in calls)
    (response,) = [response for mask, _state, response in calls if mask == BIT_GANTT_GRAPH]
    assert graph["state"] == "available" and response.gantt_critical_tasks and response.gantt_critical_edges
    assert graph["critical_task_refs"] == [graph["nodes"][row.task_idx]["task_ref"] for row in response.gantt_critical_tasks]
    assert [(edge["from_task_ref"], edge["to_task_ref"]) for edge in graph["critical_edges"]] == [
        (graph["nodes"][edge.from_task_idx]["task_ref"], graph["nodes"][edge.to_task_idx]["task_ref"])
        for edge in response.gantt_critical_edges
    ]


def test_zero_duration_split_and_join_are_graph_nodes_after_adoption(trial_case, monkeypatch):
    from core.services.workbench.execution.actual_gantt import ActualGanttService
    from core.services.workbench.execution.actual_gantt_scope import ActualGanttScope
    from core.services.workbench.facts.calendar_facts import CalendarFacts

    case = trial_case
    ids = piece_layout(case)
    case.conn.execute("UPDATE BatchOperations SET unit_us=0 WHERE seq IN (20,40)")
    case.conn.commit()
    _, refs = compute(case)
    assert refs
    candidate = candidate_workspace(case, refs[0])
    graph = assert_mixed_graph(case, ids, candidate, candidate=True)
    stored_refs = operation_refs(case)
    point_refs = {stored_refs[op_id] for (_, seq), op_id in ids.items() if seq in (20, 40)}
    assert {row["operation_ref"] for row in graph["nodes"] if row["start"] == row["end"]} == point_refs
    plan_ref = adopt_points(case, refs[0])["plan_ref"]
    plan = plan_workspace(case, plan_ref)
    graph = assert_mixed_graph(case, ids, plan, candidate=False)
    assert {row["operation_ref"] for row in graph["nodes"] if row["start"] == row["end"]} == point_refs
    assert plan["plan_span"]["end_inclusive"] is True
    terminal = [row for row in plan["tasks"] if row["start"] == row["end"] == plan["plan_span"]["end"]]
    assert terminal
    snapshot = {"snapshot_ref": "point-plan-export", "as_of": "2026-09-10T12:00:00"}
    full = list(csv.DictReader(StringIO(write_plan_export(plan, snapshot, "csv").content.decode("utf-8-sig"))))
    assert tuple(full[0]) == CSV_HEADERS
    assert "范围终点（不含）" not in full[0] and "范围终点" in full[0]
    assert len(full) == plan["task_count"]
    assert all(row["时间计算方式"] == "'包含末端零工时工序" for row in full)
    terminal_refs = {row["task_ref"] for row in terminal}
    assert {"'" + ref for ref in terminal_refs} <= {row["任务编号"] for row in full}
    explicit = plan_workspace(case, plan_ref, range_start=plan["plan_span"]["start"], range_end=plan["plan_span"]["end"])
    assert not terminal_refs & {row["task_ref"] for row in explicit["tasks"]}
    half_open = list(csv.DictReader(StringIO(write_plan_export(explicit, snapshot, "csv").content.decode("utf-8-sig"))))
    assert len(half_open) == explicit["task_count"] == plan["task_count"] - len(terminal)
    assert all(row["时间计算方式"] == "'含起点，不含结束时刻" for row in half_open)
    assert all(row["范围终点"] == "'" + plan["plan_span"]["end"].replace("T", " ") for row in full + half_open)

    start_day = datetime.fromisoformat(plan["plan_span"]["start"]).date()
    midnight_end = datetime.combine(start_day + timedelta(days=1), datetime.min.time()).isoformat()
    calendar_ranges = []
    original_calendar = CalendarFacts.calendar

    def record_calendar(self, first_iso, last_iso, operators):
        calendar_ranges.append((first_iso, last_iso))
        return original_calendar(self, first_iso, last_iso, operators)

    monkeypatch.setattr(CalendarFacts, "calendar", record_calendar)
    plan_workspace(case, plan_ref, range_start=plan["plan_span"]["start"], range_end=midnight_end)
    expected_range = ((start_day - timedelta(days=1)).isoformat(), start_day.isoformat())
    assert calendar_ranges == [expected_range]
    # 现场实际甘特不投影班表，同一时间窗下不读日历。
    actual_service = ActualGanttService(case.conn)
    with actual_service.read_snapshot() as gantt_scope:
        actual, _ = actual_service.workspace(
            gantt_scope,
            ActualGanttScope(plan_ref, range_start=plan["plan_span"]["start"], range_end=midnight_end),
        )
    assert "calendar" not in actual and calendar_ranges == [expected_range]


def test_shared_graph_keeps_20k_nodes_all_predecessors_and_complete_critical_facts():
    start = datetime(2026, 1, 1, 8)
    tasks, relations, task_intervals = [], {}, {}
    missing = format(40001, "048x")
    for index in range(20000):
        task_ref = format(index + 1, "048x")
        operation_ref = format(20001 + index, "048x")
        sequence = index % 100
        start_dt = start + timedelta(hours=sequence)
        end_dt = start + timedelta(hours=sequence + 1)
        tasks.append({"task_ref": task_ref, "operation_ref": operation_ref,
            "batch_id": "B" + str(index // 100), "piece_id": "piece-a", "sequence": sequence + 1,
            "process_label": "Operation " + str(sequence + 1),
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "resource_segments": ((start_dt, end_dt, None, None),)})
        task_intervals[task_ref] = (start_dt, end_dt)
        relations[operation_ref] = [format(20000 + index, "048x")] if sequence else []
    relations[tasks[0]["operation_ref"]] = [missing]
    graph = build_gantt_graph(tasks, relations, scope="full_plan", task_intervals=task_intervals, operators={})
    assert set(graph) == {"state", "reason", "scope", "nodes", "critical_task_refs", "critical_edges"}
    assert graph["state"] == "available" and len(graph["nodes"]) == 20000
    assert {node["operation_ref"]: node["predecessor_operation_refs"] for node in graph["nodes"]} == relations
    assert graph["nodes"][0]["predecessor_operation_refs"] == [missing]
    assert all(node["piece_id"] == "piece-a" for node in graph["nodes"])
    assert len(graph["critical_task_refs"]) == 100 and len(graph["critical_edges"]) == 99
    assert all(edge["edge_type"] == "process" for edge in graph["critical_edges"])


def test_plan_and_candidate_public_dtos_isolate_in_process_caches_on_mutation(trial_case, monkeypatch):
    from copy import deepcopy

    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.candidate_baseline import (
        WorkbenchRunCandidateBaselineQueryService,
    )
    from core.services.workbench.run.decision_preparation_queries import (
        normalize_preparation_filters,
        preparation_export_items,
    )
    from core.services.workbench.run.decision_queries import (
        admit_detail_filters,
        decision_export_items,
        normalize_filters,
    )
    from core.services.workbench.run.decision_source import DecisionSource
    from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
    from tests.workbench.point_downstream_support import ACTUAL, app_for

    case = trial_case
    _, run_ref, refs = piece_candidate(case)
    candidate_ref = refs[0]

    with candidate_read_snapshot(case.conn):
        source, candidate_dto = WorkbenchRunCandidateQueryService(case.conn).load_workspace_source(candidate_ref)
    cand_base, _ = build_candidate_workspace_base(source, candidate_dto=candidate_dto)
    cand_first = project_candidate_workspace_from_base(cand_base, RunCandidateReadScope(candidate_ref))
    cand_expected = deepcopy(cand_first)
    cand_first["candidate"]["representative_objectives"].append("polluted-objective")
    cand_first["candidate"]["evaluations"]["polluted"] = {"value": 999}
    cand_first["candidate"]["origin"]["polluted"] = True
    cand_first["generation"]["algorithm"]["evaluations"]["polluted"] = {"value": 999}
    cand_first["generation"]["algorithm"]["origin"]["polluted"] = True
    cand_first["generation"]["algorithm"]["target_objectives"].append("polluted-target")

    cand_second = project_candidate_workspace_from_base(cand_base, RunCandidateReadScope(candidate_ref))
    assert cand_second == cand_expected

    plan_ref = adopt_candidate(case, candidate_ref)["data"]["official_plan"]["plan_ref"]

    # 通过真实 Flask 路由与共享 WorkbenchReadCache 验证正式 /gantt-graph 与现场 /actual-gantt 字节缓存的隔离性。
    client = app_for(case).test_client()
    graph_row_calls = []
    orig_list_gantt_graph_rows = SchedulePlanQueryRepository.list_gantt_graph_rows

    def tracked_list_gantt_graph_rows(self, *args, **kwargs):
        graph_row_calls.append(kwargs.get("include_reservations", False))
        return orig_list_gantt_graph_rows(self, *args, **kwargs)

    monkeypatch.setattr(SchedulePlanQueryRepository, "list_gantt_graph_rows", tracked_list_gantt_graph_rows)

    ws_resp = client.get(f"/api/workbench/v1/plans/{plan_ref}/workspace")
    assert ws_resp.status_code == 200, ws_resp.get_json()
    plan_snapshot_ref = ws_resp.get_json()["meta"]["snapshot_ref"]

    graph_row_calls.clear()
    graph_resp_one = client.get(
        f"/api/workbench/v1/plans/{plan_ref}/gantt-graph",
        query_string={"snapshot_ref": plan_snapshot_ref},
    )
    assert graph_resp_one.status_code == 200, graph_resp_one.get_json()
    assert len(graph_row_calls) == 1
    graph_first = graph_resp_one.get_json()["data"]
    graph_expected = deepcopy(graph_first)
    graph_first["gantt_graph"]["nodes"][0]["process_label"] = "POLLUTED"
    graph_first["gantt_graph"]["nodes"][0]["predecessor_operation_refs"].append("d" * 48)
    graph_first["gantt_graph"]["critical_task_refs"].append("c" * 48)
    graph_first["gantt_graph"]["critical_edges"][0]["edge_type"] = "polluted"
    graph_first["gantt_graph"]["nodes"].clear()

    graph_row_calls.clear()
    graph_resp_two = client.get(
        f"/api/workbench/v1/plans/{plan_ref}/gantt-graph",
        query_string={"snapshot_ref": plan_snapshot_ref},
    )
    assert graph_resp_two.status_code == 200, graph_resp_two.get_json()
    assert graph_row_calls == []
    assert graph_resp_two.get_json()["data"] == graph_expected

    graph_row_calls.clear()
    actual_resp_one = client.post(ACTUAL, json={"plan_ref": plan_ref})
    assert actual_resp_one.status_code == 200, actual_resp_one.get_json()
    assert len(graph_row_calls) == 1
    actual_body_one = actual_resp_one.get_json()
    actual_snapshot_ref = actual_body_one["meta"]["snapshot_ref"]
    actual_first = actual_body_one["data"]
    actual_expected = deepcopy(actual_first)
    actual_first["gantt_graph"]["nodes"][0]["process_label"] = "POLLUTED"
    actual_first["gantt_graph"]["nodes"][0]["predecessor_operation_refs"].append("d" * 48)
    actual_first["gantt_graph"]["critical_task_refs"].append("c" * 48)
    actual_first["gantt_graph"]["critical_edges"][0]["edge_type"] = "polluted"
    actual_first["gantt_graph"]["nodes"].clear()

    graph_row_calls.clear()
    actual_resp_two = client.post(
        ACTUAL,
        json={"plan_ref": plan_ref, "snapshot_ref": actual_snapshot_ref},
    )
    assert actual_resp_two.status_code == 200, actual_resp_two.get_json()
    assert graph_row_calls == []
    assert actual_resp_two.get_json()["data"] == actual_expected

    graph_row_calls.clear()
    graph_resp_three = client.get(
        f"/api/workbench/v1/plans/{plan_ref}/gantt-graph",
        query_string={"snapshot_ref": plan_snapshot_ref},
    )
    assert graph_resp_three.status_code == 200, graph_resp_three.get_json()
    assert graph_row_calls == []
    assert graph_resp_three.get_json()["data"] == graph_expected

    base_first, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateReadScope(candidate_ref), bind_snapshot=lambda scope, state: state, continuation=False
    )
    base_expected = deepcopy(base_first)
    base_first["generation"]["input"]["batch_refs"].append("polluted")
    base_first["generation"]["input"]["polluted"] = True
    base_second, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateReadScope(candidate_ref), bind_snapshot=lambda scope, state: state, continuation=False
    )
    assert base_second == base_expected

    preparation = normalize_preparation_filters("preparation")
    decision_one = DecisionSource(CandidateStore(case.conn), run_ref)
    prep_impacts_first = preparation_export_items(decision_one, preparation)
    prep_impacts_expected = deepcopy(prep_impacts_first)
    prep_impacts_first[0]["after"]["evidence_source"]["run_ref"] = "POLLUTED"
    prep_impacts_first[0]["after"]["data_gaps"].append({"field": "runtime_requirement", "code": "polluted", "message": "POLLUTED"})
    prep_impacts_first[0]["after"]["standard"]["evidence_source"]["run_ref"] = "POLLUTED"
    assert preparation_export_items(DecisionSource(CandidateStore(case.conn), run_ref), preparation) == prep_impacts_expected

    operations = normalize_filters("operations")
    impacts_first = decision_export_items(decision_one, admit_detail_filters(decision_one, "operations", operations))
    impacts_expected = deepcopy(impacts_first)
    impacts_first[0]["constraints"]["reasons"].append({"code": "polluted"})
    impacts_first[0]["after"]["data_gaps"].append({"code": "polluted"})
    decision_two = DecisionSource(CandidateStore(case.conn), run_ref)
    assert decision_export_items(decision_two, admit_detail_filters(decision_two, "operations", operations)) == impacts_expected


def test_cross_machine_multi_segment_execution_seed_aligns_candidate_official_and_reference_graphs(trial_case):
    from contextlib import nullcontext

    from core.services.workbench.run.decision_source import admit_decision_query
    from core.services.workbench.run.decision_workspace import load_reference_workspace
    from core.services.workbench.run.worker import WorkbenchRunWorker

    case = trial_case
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O3','M1'),('O3','M2')")
    case.conn.execute("UPDATE BatchOperations SET seq=10,setup_us=0,unit_us=3600000000 WHERE id=?", (case.op_id,))
    op_b1_tail = case.operation(batch="B1", seq=20, op_code="B1-20", machine_id="M3", operator_id="O1", setup_us=3_600_000_000, unit_us=0)
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M3')")
    case.plan(1, [case.op_id, op_b1_tail], start="2026-09-09T08:00:00", end="2026-09-09T12:00:00")

    seed_task = case.task(1, case.op_id)
    r1 = case.command(
        "create",
        seed_task,
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:00:00",
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    r2 = case.command(
        "create",
        seed_task,
        case.values(
            2,
            actual_start="2026-09-09T10:00:00",
            actual_end="2026-09-09T12:00:00",
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    seg1_report_ref = r1["data"]["rows"][0]["report_ref"]
    seg2_report_ref = r2["data"]["rows"][0]["report_ref"]

    # 1. M1 接续（第 0 段 08:00-10:00 结束后立即在 M1 排入 B_M1，虽然种子工序在 M2 持续到 12:00）
    case.batch("B_M1", quantity=1)
    op_m1 = case.operation(batch="B_M1", seq=10, op_code="BM1-10", machine_id="M1", operator_id="O3", setup_us=18_000_000_000, unit_us=0)
    case.conn.commit()

    _, refs_m1 = compute(case, case.settings("B1", "B_M1", missing_resource_policy="exclude"))
    cand_m1 = candidate_workspace(case, refs_m1[0])
    stored_refs = operation_refs(case)
    seed_op_ref = stored_refs[case.op_id]
    m1_op_ref = stored_refs[op_m1]

    def normalized_chain(graph):
        by_task = {node["task_ref"]: node["operation_ref"] for node in graph["nodes"]}
        return (
            [by_task[ref] for ref in graph["critical_task_refs"]],
            [
                {
                    "from_op": by_task[edge["from_task_ref"]],
                    "to_op": by_task[edge["to_task_ref"]],
                    **{k: v for k, v in edge.items() if k not in ("from_task_ref", "to_task_ref")},
                }
                for edge in graph["critical_edges"]
            ],
        )

    expected_m1 = (
        [seed_op_ref, m1_op_ref],
        [{"from_op": seed_op_ref, "to_op": m1_op_ref, "edge_type": "machine", "from_segment": 0}],
    )
    assert normalized_chain(cand_m1["gantt_graph"]) == expected_m1

    plan_m1_ref = adopt_candidate(case, refs_m1[0], key="cross-machine-adopt-m1")["data"]["official_plan"]["plan_ref"]
    plan_m1 = plan_workspace(case, plan_m1_ref)
    assert normalized_chain(plan_m1["gantt_graph"]) == expected_m1
    m_names = dict(case.conn.execute("SELECT machine_id, name FROM Machines WHERE machine_id IN ('M1','M2')"))
    o_names = dict(case.conn.execute("SELECT operator_id, name FROM Operators WHERE operator_id IN ('O1','O2')"))
    expected_frozen_segments = [
        {
            "start": "2026-09-09T08:00:00",
            "end": "2026-09-09T10:00:00",
            "machine_ref": case.ref("machine", "M1"),
            "machine_label": m_names["M1"],
            "operator_ref": case.ref("operator", "O1"),
            "operator_label": o_names["O1"],
            "report_ref": seg1_report_ref,
        },
        {
            "start": "2026-09-09T10:00:00",
            "end": "2026-09-09T12:00:00",
            "machine_ref": case.ref("machine", "M2"),
            "machine_label": m_names["M2"],
            "operator_ref": case.ref("operator", "O2"),
            "operator_label": o_names["O2"],
            "report_ref": seg2_report_ref,
        },
    ]
    m1_nodes_by_op = {node["operation_ref"]: node for node in plan_m1["gantt_graph"]["nodes"]}
    assert m1_nodes_by_op[seed_op_ref]["basis_kind"] == "execution_seed"
    assert m1_nodes_by_op[seed_op_ref]["entry_report_ref"] == seg1_report_ref
    assert m1_nodes_by_op[seed_op_ref]["exit_report_ref"] == seg2_report_ref
    assert m1_nodes_by_op[seed_op_ref]["segments"] == expected_frozen_segments
    assert m1_nodes_by_op[m1_op_ref]["basis_kind"] == "planned"
    assert "segments" not in m1_nodes_by_op[m1_op_ref]
    assert "entry_report_ref" not in m1_nodes_by_op[m1_op_ref]
    assert "exit_report_ref" not in m1_nodes_by_op[m1_op_ref]

    from core.services.workbench.execution.actual_gantt import ActualGanttService
    from core.services.workbench.execution.actual_gantt_scope import ActualGanttScope

    actual_service = ActualGanttService(case.conn)
    with actual_service.read_snapshot() as actual_scope:
        actual_ws, _ = actual_service.workspace(
            actual_scope, ActualGanttScope(plan_m1_ref)
        )
    actual_nodes_by_op = {node["operation_ref"]: node for node in actual_ws["gantt_graph"]["nodes"]}
    assert actual_nodes_by_op[seed_op_ref]["basis_kind"] == "execution_seed"
    assert actual_nodes_by_op[seed_op_ref]["entry_report_ref"] == seg1_report_ref
    assert actual_nodes_by_op[seed_op_ref]["exit_report_ref"] == seg2_report_ref
    assert actual_nodes_by_op[seed_op_ref]["segments"] == expected_frozen_segments
    assert actual_nodes_by_op[m1_op_ref]["basis_kind"] == "planned"
    assert "segments" not in actual_nodes_by_op[m1_op_ref]
    assert "entry_report_ref" not in actual_nodes_by_op[m1_op_ref]
    assert "exit_report_ref" not in actual_nodes_by_op[m1_op_ref]

    # 2. M2 接续（第 1 段 10:00-12:00 结束后在 M2 排入 B_M2 至 16:00 成为新终点；对照原正式计划仍保持第 0 段连接）
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O4','Operator 4')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O4','M2')")
    case.batch("B_M2", quantity=1)
    op_m2 = case.operation(batch="B_M2", seq=10, op_code="BM2-10", machine_id="M2", operator_id="O4", setup_us=14_400_000_000, unit_us=0)
    case.conn.commit()

    accepted_m2 = case.accept(
        key="run-request-00000002",
        settings=case.settings("B1", "B_M1", "B_M2", missing_resource_policy="exclude"),
    )
    res_m2 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted_m2["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_m2 is not None
    run_m2_ref, refs_m2 = res_m2["run_ref"], [row["candidate_ref"] for row in res_m2["candidates"]]
    m2_op_ref = operation_refs(case)[op_m2]
    expected_m2 = (
        [seed_op_ref, m2_op_ref],
        [{"from_op": seed_op_ref, "to_op": m2_op_ref, "edge_type": "machine", "from_segment": 1}],
    )

    cand_m2 = candidate_workspace(case, refs_m2[0])
    assert normalized_chain(cand_m2["gantt_graph"]) == expected_m2

    ref_ws, _ = read_view(load_reference_workspace,
        case.conn,
        run_m2_ref,
        bind_snapshot=lambda scope, state: state,
        admitted_query=admit_decision_query(
            selected_candidate_ref=refs_m2[0],
            comparison_mode="admission_official",
            resource_view="full_candidate",
        ),
    )
    assert normalized_chain(ref_ws["gantt_graph"]) == expected_m1

    plan_m2_ref = adopt_candidate(case, refs_m2[0], key="cross-machine-adopt-m2")["data"]["official_plan"]["plan_ref"]
    plan_m2 = plan_workspace(case, plan_m2_ref)
    assert normalized_chain(plan_m2["gantt_graph"]) == expected_m2


def test_critical_chain_preserves_multi_segment_operation_reentry():
    """M5：同工序多实占段首尾连续换机接续（X -> A 第 0 段 -> B -> A 第 2 段）按 (tid, seg) 去重，不因重访工序 A 断链。"""
    t0 = datetime(2026, 9, 10, 8, 0)
    t1 = datetime(2026, 9, 10, 9, 0)
    t2 = datetime(2026, 9, 10, 10, 0)
    t3 = datetime(2026, 9, 10, 11, 0)
    t4 = datetime(2026, 9, 10, 12, 0)
    intervals = {"X": (t0, t1), "A": (t1, t4), "B": (t2, t3)}
    segments = {
        "X": [(t0, t1, "M1", "O4")],
        "A": [(t1, t2, "M1", "O1"), (t2, t3, "M3", "O2"), (t3, t4, "M2", "O3")],
        "B": [(t2, t3, "M2", "O1")],
    }
    tasks = [
        {"task_ref": ref, "operation_ref": "op-" + ref.lower(), "batch_id": "B1", "piece_id": "B1#1",
         "sequence": sequence, "process_label": ref, "start": intervals[ref][0].isoformat(),
         "end": intervals[ref][1].isoformat(), "resource_segments": segments[ref]}
        for sequence, ref in enumerate(("X", "A", "B"), start=1)
    ]
    operators = {op: {"status": "active", "max_concurrent_machines": 1} for op in ("O1", "O2", "O3", "O4")}
    graph = build_gantt_graph(
        tasks, {"op-x": [], "op-a": [], "op-b": []}, scope="full_plan", task_intervals=intervals, operators=operators
    )
    assert graph["critical_task_refs"] == ["X", "A", "B"]
    assert graph["critical_edges"] == [
        {"from_task_ref": "X", "to_task_ref": "A", "edge_type": "machine", "to_segment": 0},
        {"from_task_ref": "A", "to_task_ref": "B", "edge_type": "operator", "from_segment": 0},
        {"from_task_ref": "B", "to_task_ref": "A", "edge_type": "machine", "to_segment": 2},
    ]


def test_external_and_point_execution_seeds_freeze_entry_and_exit_report_refs(trial_case):
    """MAJOR 5: 多段外协执行种子与零时长点事件执行种子在正式计划 gantt_graph 中冻结精确的 entry_report_ref / exit_report_ref。"""
    from tests.workbench.trial_adoption_support import external_operation

    case = trial_case
    case.conn.execute("UPDATE BatchOperations SET seq=1,setup_us=0,unit_us=0 WHERE id=?", (case.op_id,))
    ext_op = external_operation(case)
    tail_op = case.operation(batch="B1", seq=3, op_code="B1-TAIL", machine_id="M1", operator_id="O1", setup_us=3_600_000_000, unit_us=0)
    case.conn.commit()

    _, v1_refs = compute(case, case.settings("B1"))
    v1_plan = adopt_candidate(case, v1_refs[0], key="ext-point-seed-adopt-v1")["data"]["official_plan"]
    v1_version = v1_plan["version"]

    # 1) 零时长点事件分两条同秒跨泳道报工完工
    pt_r1 = case.command(
        "create",
        case.task(v1_version, case.op_id),
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T08:00:00",
            effective_processing_hours=0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    pt_r2 = case.command(
        "create",
        case.task(v1_version, case.op_id),
        case.values(
            2,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T08:00:00",
            effective_processing_hours=0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert pt_r1["result"] == "committed" and pt_r2["result"] == "committed"
    # 2) 外协工序分两段连续报工完工
    ext_r1 = case.command(
        "create",
        case.task(v1_version, ext_op),
        case.external_values(1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00"),
    )
    ext_r2 = case.command(
        "create",
        case.task(v1_version, ext_op),
        case.external_values(2, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T12:00:00"),
    )
    assert ext_r1["result"] == "committed" and ext_r2["result"] == "committed"

    from contextlib import nullcontext

    from core.services.workbench.run.worker import WorkbenchRunWorker

    accepted_v2 = case.accept(
        key="ext-point-seed-run-v2",
        settings=case.settings("B1", completed_policy="preserve_actuals"),
    )
    res_v2 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted_v2["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_v2 is not None and res_v2["state"] == "complete", res_v2
    v2_ref = adopt_candidate(case, res_v2["candidates"][0]["candidate_ref"], key="ext-point-seed-adopt-v2")[
        "data"
    ]["official_plan"]["plan_ref"]
    v2_ws = plan_workspace(case, v2_ref)
    stored = operation_refs(case)
    nodes = {node["operation_ref"]: node for node in v2_ws["gantt_graph"]["nodes"]}

    pt_node = nodes[stored[case.op_id]]
    assert pt_node["basis_kind"] == "execution_seed"
    assert pt_node["start"] == pt_node["end"] == "2026-09-09T08:00:00"
    assert pt_node["entry_report_ref"] == pt_r1["data"]["rows"][0]["report_ref"]
    assert pt_node["exit_report_ref"] == pt_r2["data"]["rows"][0]["report_ref"]
    assert "segments" not in pt_node

    ext_node = nodes[stored[ext_op]]
    assert ext_node["basis_kind"] == "execution_seed"
    assert ext_node["start"] == "2026-09-09T08:00:00" and ext_node["end"] == "2026-09-09T12:00:00"
    assert ext_node["entry_report_ref"] == ext_r1["data"]["rows"][0]["report_ref"]
    assert ext_node["exit_report_ref"] == ext_r2["data"]["rows"][0]["report_ref"]
    assert "segments" not in ext_node

    tail_node = nodes[stored[tail_op]]
    assert tail_node["basis_kind"] == "planned"
    assert "entry_report_ref" not in tail_node and "exit_report_ref" not in tail_node and "segments" not in tail_node
