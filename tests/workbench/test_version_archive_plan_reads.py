"""铁律①（版本自有归档）与铁律②（当前在用底盘）统一回归：计划、值班台/现场、决策对比、试调与排产五视角。"""

from __future__ import annotations

import csv
import json
from io import StringIO

import pytest

from core.models.duration import HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import DashboardAnalysisQuery
from core.services.workbench.dashboard.analysis import load_analysis_section_narrow
from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis_from_chassis
from core.services.workbench.dashboard.chassis import build_plan_chassis, capture_plan_chassis_facts
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.execution.field_report_files_codec import decode_reports
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_baseline import read_decision_baseline
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from core.services.workbench.facts.source_revisions import DASHBOARD_ANALYSIS_SOURCE_KEYS, read_source_revisions
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_result import project_preflight_public_data
from data.repositories.workbench_report_facts_repo import WorkbenchReportFactsRepository
from tests.workbench.wb_catalog_support import NOW, LedgerCase, current_database, publish_official_plan
from tests.workbench.wb_ledger_support import FIELD_BASE, FieldAPI
from tests.workbench.wb_ledger_support import make_plan_read_api as make_api
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_INTENT as INTENT
from tests.workbench.wb_run_support import SCHEDULING_BASE, candidate_api, compute
from tests.workbench.wb_run_support import candidate_adopt_service as candidate_adoption_service
from tests.workbench.wb_run_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.wb_trial_support import read_draft, trial_adoption_service, trial_service, written_scenario
from tests.workbench.wb_trial_support import trial_case as trial_case  # noqa: F401
from tests.workbench.wb_trial_support import trial_changed as changed
from tests.workbench.wb_trial_support import trial_create as create
from tests.workbench.wb_web_api_support import delete_batch, withdraw_batch

DAY = "2026-09-09"
_SNAPSHOT_COLUMNS = ("读取时间",)


def _publish_v1(case):
    case.conn.execute("UPDATE Batches SET due_date='2026-09-20', part_name='发布时零件一' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-21", part_name="零件二")
    op_b2 = case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    _, refs = compute(case, case.settings("B1", "B2", start_date=DAY))
    adopter = candidate_adoption_service(case.conn)
    preview = adopter.preview(refs[0])
    assert preview["validation"]["can_adopt"] is True, preview
    plan = adopter.adopt(refs[0], "archive-plan-reads-v1", INTENT)["data"]["official_plan"]
    return plan, op_b2


def _delete_b1(case):
    withdraw_batch(case.conn, "B1")
    delete_batch(case.conn, "B1")


def _mutate_b1(case, change):
    if change == "deleted":
        _delete_b1(case)
    elif change == "due_changed":
        case.conn.execute("UPDATE Batches SET due_date='2026-12-31', part_name='改后零件一' WHERE batch_id='B1'")
    elif change == "withdrawn":
        withdraw_batch(case.conn, "B1")
    else:
        _delete_b1(case)
        case.batch("B1", due_date="2026-12-31", part_name="重建零件一")
        case.operation("B1", unit_us=2 * HOUR_US)
    case.conn.commit()


def _export_rows(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    rows = list(csv.DictReader(StringIO(response.get_data().decode("utf-8-sig"))))
    return [{key: value for key, value in row.items() if key not in _SNAPSHOT_COLUMNS} for row in rows]


def _read_version(api, plan_ref, window):
    path = "/" + plan_ref
    whole = api.read(path + "/workspace")
    data = whole["data"]
    pages = [api.read(path + "/tasks", page=page, size=1)["data"]["tasks"] for page in range(1, data["task_count"] + 1)]
    capacity = api.read(path + "/capacity")["data"]
    narrow = api.read(path + "/workspace", **window)
    narrow_graph = api.read(path + "/gantt-graph", **window)["data"]["gantt_graph"]
    return {
        "tasks": data["tasks"],
        "pages": pages,
        "delivery": data["projections"]["delivery_risks"],
        "calendar": data["projections"]["calendar"],
        "occupancy": data["projections"]["occupancy"],
        "capacity": capacity,
        "narrow_node_count": narrow["data"]["gantt_graph"]["node_count"],
        "narrow_graph_nodes": len(narrow_graph["nodes"]),
        "narrow_delivery": narrow["data"]["projections"]["delivery_risks"],
        "export": _export_rows(
            api.get(
                path + "/export",
                as_of=whole["meta"]["as_of"],
                source_stamp=whole["meta"]["source_stamp"],
                format="csv",
            )
        ),
    }


def _run_candidate(case, key, *batches, **settings):
    _, refs = compute(case, case.settings(*batches, **settings), key="archive-run-" + key)
    return read_candidate_source(CandidateStore(case.conn), refs[0])


def _adopt_ref(case, key, candidate_ref):
    adopter = candidate_adoption_service(case.conn)
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    outcome = adopter.adopt(candidate_ref, "archive-adopt-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


# ---- 1. 正式计划视角 ----


@pytest.mark.parametrize("change", ["deleted", "due_changed", "recreated"])
def test_published_version_reads_only_its_own_archive_after_batch_changes(candidate_case, change):
    case = candidate_case
    v1, _ = _publish_v1(case)
    old_b1_ref = case.ref("batch", "B1")
    b1_start = case.conn.execute(
        "SELECT start_time FROM Schedule WHERE version=? AND batch_id='B1' ORDER BY start_us LIMIT 1", (v1["version"],)
    ).fetchone()[0]
    window = {"range_start": b1_start, "range_end": b1_start[:-2] + "59"}
    api = make_api(case.path)
    published = _read_version(api, v1["plan_ref"], window)

    by_batch = {row["batch_id"]: row for row in published["delivery"]["items"]}
    assert set(by_batch) == {"B1", "B2"}
    assert (by_batch["B1"]["batch_ref"], by_batch["B1"]["due_date"], by_batch["B1"]["part_label"]) == (
        old_b1_ref,
        "2026-09-20",
        "发布时零件一",
    )
    assert published["delivery"]["basis"]["operation_scope"] == "published_version_operations"
    assert published["narrow_node_count"] == published["narrow_graph_nodes"] > 0
    assert {row["批次编号"] for row in published["export"]} == {"B1", "B2"}
    assert published["tasks"]
    task_refs = {task["task_ref"] for task in published["tasks"]}
    assert all(task["is_paused_remainder"] is False for task in published["tasks"])
    actual_only_keys = {
        "basis_kind",
        "entry_report_ref",
        "exit_report_ref",
        "pause_ref",
        "first_actual_start",
        "segments",
        "reservation",
    }
    whole_graph = api.read(
        "/" + v1["plan_ref"] + "/gantt-graph",
    )["data"]["gantt_graph"]
    assert whole_graph["nodes"]
    assert {node["task_ref"] for node in whole_graph["nodes"]} == task_refs
    assert all(actual_only_keys.isdisjoint(node) for node in whole_graph["nodes"])

    _mutate_b1(case, change)
    if change == "recreated":
        assert case.ref("batch", "B1") != old_b1_ref
    assert _read_version(api, v1["plan_ref"], window) == published


# ---- 2. 值班台 / 现场报工 / 结案视角 ----


def _make_field_case(tmp_path):
    path = tmp_path / "version-archive-field.sqlite"
    conn = current_database(path)
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
    for batch_id, (part_name, due_date) in {"B1": ("一号件", "2026-09-20"), "B2": ("二号件", "2026-09-21")}.items():
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date) VALUES (?,'P1',?,10,?)",
            (batch_id, part_name, due_date),
        )
    case = LedgerCase(conn)
    ops = {"B1": case.op("OP-B1", batch="B1"), "B2": case.op("OP-B2", batch="B2")}
    publish_official_plan(
        conn,
        1,
        [
            {
                "op_id": ops["B1"],
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": ops["B2"],
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
        ],
    )
    conn.commit()
    case.path, case.ops = path, ops
    case.v1_tasks = {b: case.task(1, op_id) for b, op_id in ops.items()}
    case.v1_refs = {b: case.ref("batch", b) for b in ("B1", "B2")}
    return case


def test_dashboard_and_field_isolate_v1_archive_from_active_chassis(tmp_path):
    case = _make_field_case(tmp_path)
    try:
        withdraw_batch(case.conn, "B1")
        delete_batch(case.conn, "B1")
        case.conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date) VALUES ('B1','P1','新一号件',10,'2026-12-31')"
        )
        case.op("OP-B1-NEW", batch="B1")
        case.conn.commit()
        new_b1_ref = case.ref("batch", "B1")
        assert new_b1_ref != case.v1_refs["B1"]

        # 值班台回看 V1 保留旧 B1 归档头；待排池按在用底盘看到新 B1
        reader = WorkbenchDashboardService(case.conn)
        material_query = DashboardAnalysisQuery("material")
        with reader.read_snapshot():
            base_revs = read_source_revisions(case.conn, DASHBOARD_ANALYSIS_SOURCE_KEYS)
            facts = capture_plan_chassis_facts(case.conn)
            pending_narrow = load_analysis_section_narrow(
                case.conn, facts, query=material_query, as_of=NOW, narrow_plan=None
            )
        chassis = build_plan_chassis(facts, base_revs)
        delivery_heads = {r["batch_id"]: (r["batch_ref"], r["part_label"], r["due_date"]) for r in facts.delivery_items}
        assert delivery_heads["B1"] == (case.v1_refs["B1"], "一号件", "2026-09-20")
        material = project_dashboard_analysis_from_chassis(
            chassis, query=material_query, as_of=NOW, narrow=pending_narrow
        )
        assert [row["batch_ref"] for row in material["pending"]["items"]] == [new_b1_ref]
        timeline = project_dashboard_analysis_from_chassis(
            chassis, query=DashboardAnalysisQuery("timeline", size=100), as_of=NOW
        )
        assert {t["batch_ref"] for t in timeline["tasks"]} == {case.v1_refs["B1"], case.v1_refs["B2"]}

        # 现场待报队列与模板仅包含仍在用的 B2；报工已删 B1 被 404 拦下
        api = FieldAPI(case)
        reading = api.read(size=100)
        template = api.client.post(
            FIELD_BASE + "/files/template",
            json={**reading["data"]["scope"]},
        )
        assert template.status_code == 200
        assert [row["task_ref"] for row in reading["data"]["tasks"]] == [case.v1_tasks["B2"]]
        assert [row["values"]["task_ref"] for row in decode_reports(template.data, parsed_times={})] == [
            case.v1_tasks["B2"]
        ]
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            case.command("create", case.v1_tasks["B1"], case.values(1))
        assert (rejected.value.code, rejected.value.status) == ("entity_not_found", 404)
        assert case.command("create", case.v1_tasks["B2"], case.values(1))["result"] == "committed"
    finally:
        case.conn.close()


def test_closed_out_batch_enters_v2_report_scope_once(tmp_path):
    case = _make_field_case(tmp_path)
    try:
        assert case.command("create", case.v1_tasks["B1"], case.values(10))["result"] == "committed"
        publish_official_plan(
            case.conn,
            2,
            [
                {
                    "op_id": case.ops["B2"],
                    "machine_id": "M1",
                    "operator_id": "O1",
                    "start_time": "2026-09-10T08:00:00",
                    "end_time": "2026-09-10T10:00:00",
                },
            ],
        )
        case.conn.commit()
        v2_b2 = case.task(2, case.ops["B2"])
        repo = WorkbenchReportFactsRepository(case.conn)
        assert repo.closed_out_batch_ids(2) == {"B1"}
        rows = repo.plan_rows(2, repo.closed_out_batch_ids(2), finish_bounds_us=None, batch_id=None, limit=10)
        assert sorted(r["task_ref"] for r in rows) == sorted([case.v1_tasks["B1"], v2_b2])
    finally:
        case.conn.close()


# ---- 3. 决策对比视角 ----


def test_decision_official_side_reads_v1_archive_after_b1_rebuilt_and_redated(candidate_case):
    case = candidate_case
    v1, _ = _publish_v1(case)
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    b1_op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?", (str(case.op_id),)
    ).fetchone()[0]

    _mutate_b1(case, "recreated")
    case.conn.execute("UPDATE Batches SET due_date='2026-10-10' WHERE batch_id='B2'")
    case.conn.commit()
    assert case.ref("batch", "B1") != b1_ref

    source = _run_candidate(case, "b2-only", "B2")
    assert source.facts.baseline["version"] == v1["version"]
    run_ref, cand_ref = source.run["run_ref"], source.candidate["candidate_ref"]

    baseline = read_decision_baseline(source.capture, source.facts, source.disposition)
    tasks = {row["operation_ref"]: row for row in baseline["tasks"]}
    assert (tasks[b1_op_ref]["batch_ref"], tasks[b1_op_ref]["due_date"]) == (b1_ref, "2026-09-20")

    api = candidate_api(case)
    response = api.get(f"{SCHEDULING_BASE}/candidates/{cand_ref}/baseline")
    assert response.status_code == 200, response.get_json()
    comparison = response.get_json()["data"]
    by_op = {row["operation_ref"]: row for row in comparison["comparisons"]}
    assert by_op[b1_op_ref]["status"] == "baseline_only"
    assert by_op[b1_op_ref]["batch_ref"] == b1_ref

    ref_ws_resp = api.get(
        f"{SCHEDULING_BASE}/runs/{run_ref}/decision/reference-workspace",
        query_string={
            "selected_candidate_ref": cand_ref,
            "comparison_mode": "admission_official",
            "resource_view": "full_candidate",
        },
    )
    assert ref_ws_resp.status_code == 200, ref_ws_resp.get_json()
    assert set(ref_ws_resp.get_json()["data"]["workspace_scope"]["batch_refs"]) == {b1_ref, b2_ref}
    decision_resp = api.get(
        f"{SCHEDULING_BASE}/runs/{run_ref}/decision",
        query_string={"selected_candidate_ref": cand_ref, "comparison_mode": "admission_official"},
    )
    assert decision_resp.status_code == 200, decision_resp.get_json()
    assert decision_resp.get_json()["data"]["baseline"]["coverage"]["delivery"]["batch_count"] == 1


def test_decision_reference_workspace_reads_frozen_critical_chain_after_operator_capacity_change(candidate_case):
    """B04：正式版发布后人员同时看机上限变更，方案对比正式基准（full_candidate 与 selected_batches）仍读冻结 ScheduleCriticalChain。"""
    case = candidate_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe 2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.batch("B2", due_date="2026-09-21")
    case.operation("B2", machine_id="M2", operator_id="O1")
    case.conn.commit()

    v1 = _adopt_ref(
        case,
        "frozen-cc-v1",
        _run_candidate(case, "frozen-cc-v1", "B1", "B2").candidate["candidate_ref"],
    )
    raw_refs, raw_edges = case.conn.execute(
        "SELECT critical_task_refs_json, critical_edges_json FROM ScheduleCriticalChain WHERE version=?",
        (v1["version"],),
    ).fetchone()
    frozen_refs = json.loads(raw_refs)
    frozen_edges = json.loads(raw_edges)
    assert any(edge["edge_type"] == "operator" for edge in frozen_edges)

    # 发布后放宽人员 O1 并发上限为 2，并撤出 B1 使新运行仅纳入 B2：
    # full_candidate 保留整条冻结关键链（含 operator 边），selected_batches 仅保留 B2 节点并过滤跨界原边。
    case.conn.execute("UPDATE Operators SET max_concurrent_machines=2 WHERE operator_id='O1'")
    case.conn.commit()
    withdraw_batch(case.conn, "B1")
    case.conn.commit()

    source = _run_candidate(case, "frozen-cc-b2", "B2")
    run_ref, cand_ref = source.run["run_ref"], source.candidate["candidate_ref"]

    api = candidate_api(case)
    full_resp = api.get(
        f"{SCHEDULING_BASE}/runs/{run_ref}/decision/reference-workspace",
        query_string={
            "selected_candidate_ref": cand_ref,
            "comparison_mode": "admission_official",
            "resource_view": "full_candidate",
        },
    )
    assert full_resp.status_code == 200, full_resp.get_json()
    full_graph = full_resp.get_json()["data"]["gantt_graph"]
    assert full_graph["scope"] == "admission_official"
    assert full_graph["critical_task_refs"] == frozen_refs
    assert full_graph["critical_edges"] == frozen_edges

    sel_resp = api.get(
        f"{SCHEDULING_BASE}/runs/{run_ref}/decision/reference-workspace",
        query_string={
            "selected_candidate_ref": cand_ref,
            "comparison_mode": "admission_official",
            "resource_view": "selected_batches",
        },
    )
    assert sel_resp.status_code == 200, sel_resp.get_json()
    sel_graph = sel_resp.get_json()["data"]["gantt_graph"]
    b2_task_ref = case.conn.execute(
        "SELECT task_ref FROM Schedule WHERE version=? AND batch_id='B2'", (v1["version"],)
    ).fetchone()[0]
    assert b2_task_ref in frozen_refs
    assert sel_graph["scope"] == "admission_official"
    assert [node["task_ref"] for node in sel_graph["nodes"]] == [b2_task_ref]
    assert sel_graph["critical_task_refs"] == [b2_task_ref]
    assert sel_graph["critical_edges"] == []


# ---- 4. 试调视角 ----


@pytest.mark.parametrize(
    "mode,expected_reason",
    [
        ("deleted", "operation_identity_changed"),
        ("rebuilt", "operation_identity_changed"),
        ("withdrawn", "batch_withdrawn"),
    ],
)
def test_trial_from_v1_isolates_retired_b1_as_background_and_adopts_b2(trial_case, mode, expected_reason):
    case = trial_case
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    v1 = _adopt_ref(
        case, "trial-v1-" + mode, _run_candidate(case, "trial-v1-" + mode, "B1", "B2").candidate["candidate_ref"]
    )
    b1_ref = case.ref("batch", "B1")

    withdraw_batch(case.conn, "B1")
    if mode != "withdrawn":
        delete_batch(case.conn, "B1")
    if mode == "rebuilt":
        case.batch("B1", due_date="2026-10-30")
        case.operation("B1")
    case.conn.commit()

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="archive-trial-" + mode)
    tasks = {t["batch_id"]: t for t in draft["tasks"]}
    assert tasks["B1"]["batch_ref"] == b1_ref
    assert tasks["B1"]["edit_context"]["can_change"] is False
    assert tasks["B1"]["edit_context"]["blocked_reasons"][0]["code"] == expected_reason
    assert draft["validation"]["issues"] == []

    movable = next(i for i, t in enumerate(draft["tasks"]) if t["batch_id"] == "B2")
    moved = changed(
        case,
        draft,
        task=movable,
        start="2026-09-09T13:00:00",
        machine="M2",
        operator="O2",
        key="archive-trial-move-" + mode,
    )
    cur_off = moved["baseline_freshness"]["current_official"]
    saved = written_scenario(
        trial_service(case.conn),
        trial_service(case.conn).save(
            moved["draft_ref"],
            {
                "name": "Retired B1 " + mode,
                "expected_draft_revision": moved["revision"],
                "expected_plan_version": cur_off["version"] if cur_off is not None else None,
            },
            "archive-trial-save-" + mode,
        ),
    )
    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked
    adopted = adopter.adopt(
        saved["scenario_ref"],
        "archive-trial-adopt-" + mode,
        {"preview_ref": checked["preview_ref"], **INTENT},
    )
    assert adopted["result"] == "committed"
    v2_ops = [
        r[0]
        for r in case.conn.execute(
            "SELECT op_id FROM Schedule WHERE version=?", (adopted["data"]["official_plan"]["version"],)
        )
    ]
    assert v2_ops == [b2]


def test_trial_blocks_adoption_when_batch_withdrawn_after_draft(trial_case):
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    v1 = _adopt_ref(case, "late-v1", _run_candidate(case, "late-v1", "B1", "B2").candidate["candidate_ref"])
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="archive-late-create-0001")
    movable = next(i for i, t in enumerate(draft["tasks"]) if t["batch_id"] == "B2")
    moved = changed(
        case,
        draft,
        task=movable,
        start="2026-09-09T13:00:00",
        machine="M2",
        operator="O2",
        key="archive-late-move-0001",
    )
    cur_off = moved["baseline_freshness"]["current_official"]
    saved = written_scenario(
        trial_service(case.conn),
        trial_service(case.conn).save(
            moved["draft_ref"],
            {
                "name": "Late withdraw",
                "expected_draft_revision": moved["revision"],
                "expected_plan_version": cur_off["version"] if cur_off is not None else None,
            },
            "archive-late-save-0001",
        ),
    )
    withdraw_batch(case.conn, "B1")
    case.conn.commit()

    reread = {row["batch_id"]: row for row in read_draft(case.conn, draft["draft_ref"])["impacts"]}
    assert reread["B1"]["after"]["completion_state"] == "unknown"
    checked = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert [item["code"] for item in checked["validation"]["issues"]] == ["snapshot_stale"]


# ---- 5. 在用底盘排产视角 ----


@pytest.mark.parametrize("change", ["withdrawn", "deleted", "recreated"])
def test_active_chassis_drops_retired_b1_and_allows_b2_run_and_adopt(candidate_case, change):
    case = candidate_case
    v1, op_b2 = _publish_v1(case)
    assert ProductionFactsCapture(case.conn).active_chassis_scope(v1["version"]).batch_ids == {"B1", "B2"}

    _mutate_b1(case, change)
    chassis = ProductionFactsCapture(case.conn).active_chassis_scope(v1["version"])
    assert chassis.batch_ids == {"B2"}
    assert set(chassis.plan_rows) == {op_b2}
    assert {r[0] for r in case.conn.execute("SELECT op_id FROM Schedule WHERE version=?", (v1["version"],))} == {
        case.op_id,
        op_b2,
    }

    preflight = project_preflight_public_data(
        PreflightService(case.conn).evaluate_input(
            case.settings("B2", start_date="2026-09-11"),
            material_day=NOW.date().isoformat(),
            evaluated_at=NOW,
        )
    )
    assert preflight["blockers"] == []
    v2 = _adopt_ref(
        case,
        "chassis-v2-" + change,
        _run_candidate(case, "chassis-v2-" + change, "B2", start_date="2026-09-11").candidate["candidate_ref"],
    )
    assert {r[0] for r in case.conn.execute("SELECT op_id FROM Schedule WHERE version=?", (v2["version"],))} == {op_b2}
    assert ProductionFactsCapture(case.conn).active_chassis_scope(v2["version"]).batch_ids == {"B2"}
