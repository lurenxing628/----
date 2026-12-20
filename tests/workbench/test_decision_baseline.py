"""Decision baselines use captured last-per-operation arrangements and identities."""

from contextlib import nullcontext
from copy import deepcopy
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from core.infrastructure.connection_guards import query_only
from core.infrastructure.transaction import TransactionManager
from core.models.content import same
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_run_baseline import RunCandidateBaselineScope
from core.models.workbench_run_candidate import local_time
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_baseline import read_decision_baseline
from core.services.workbench.facts.production_capture import (
    ProductionFactsCapture,
    official_baseline,
    resolve_active_scope,
)
from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.preflight_support import in_memory_capture
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import operation_ref, read_view


def _run(case, key, *batches, _expected_state="complete", _role=None, **settings):
    accepted = case.accept(key="decision-baseline-run-" + key, settings=case.settings(*batches, **settings))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == _expected_state, run
    if _role is not None:
        cand_ref = next(row["candidate_ref"] for row in run["candidates"] if row["strategy_role"] == _role)
    else:
        cand_ref = run["candidates"][0]["candidate_ref"]
    return read_candidate_source(CandidateStore(case.conn), cand_ref)


def _adopt(case, key, *batches, _role=None, **settings):
    source = _run(case, key, *batches, _role=_role, **settings)
    ref = source.candidate["candidate_ref"]
    adopter = service(case.conn)
    checked = adopter.preview(ref)
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(ref, checked["write_context"]["write_token"], "decision-baseline-adopt-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"], source


def _read(source):
    return read_decision_baseline(
        source.capture,
        source.facts,
        source.disposition,
    )


def test_absent_official_baseline_keeps_original_capture(candidate_case):
    source = _run(candidate_case, "absent")
    original = deepcopy(source.capture)
    data = _read(source)
    assert data["identity"]["state"] == "absent"
    assert data["identity"]["plan_ref"] is None
    assert data["tasks"] == [] and data["source_states"] == []
    assert data["deferred_operation_refs"] == []
    assert source.facts.baseline == {"plan_ref": None, "version": None, "rows": (), "frozen_segments": {}}
    assert source.capture == original


def test_latest_adopted_version_keeps_saved_identities(candidate_case):
    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    first, _original_first = _adopt(case, "first", "B1", "B2")
    second, original_second = _adopt(case, "second", "B1", "B2", _role="global_reoptimize")
    assert second["version"] == first["version"] + 1
    current = _run(case, "compare", "B1", "B2")
    # 排产时的正式计划由受理归档的 ScheduleHistory 与 Schedule 推导，与受理时现场读到的同一份计划一致。
    with LivePreflightFacts.open(case.conn) as facts:
        # 与生产一样，先在同一读快照里绑定活跃闭包再读现场正式计划。
        facts.bind_scope(resolve_active_scope(case.conn))
        live = official_baseline(facts.capture)
    assert (live["plan_ref"], live["version"], len(live["rows"])) == (second["plan_ref"], second["version"], 2)
    assert same(current.facts.baseline, live)
    before = deepcopy(current.capture)
    data = _read(current)
    tasks = {row["batch_label"]: row for row in data["tasks"]}
    assert set(tasks) == {"B1", "B2"}
    assert {row["official_version"] for row in tasks.values()} == {second["version"]}
    assert {row["plan_ref"] for row in tasks.values()} == {second["plan_ref"]}
    assert len({row["task_ref"] for row in tasks.values()}) == 2
    assert data["identity"]["source_candidate_ref"] == original_second.candidate["candidate_ref"]
    assert data["identity"]["source_run_ref"] == original_second.run["run_ref"]
    assert [row["version"] for row in data["source_states"]] == [second["version"]]
    assert {row["source"] for row in tasks.values()} == {"internal"}
    assert {batch_id: row["retention_reason"] for batch_id, row in tasks.items()} == {
        "B1": "baseline_fill",
        "B2": "baseline_fill",
    }
    assert current.capture == before


def test_official_scope_is_the_latest_version_itself_and_excludes_earlier_rows():
    # v1 排了 B1 的工序 1 与 B2 的工序 2；v2 后发布，排了 B1 的工序 1 与工序 3。排程行 id 按发布先后递增，
    # 读源按 id 升序给出；每行都属于本版的一个批次头。
    tables = {
        "ScheduleHistory": [
            {"version": 1, "plan_ref": "plan-v1", "gantt_graph_json": '{"nodes":[]}'},
            {"version": 2, "plan_ref": "plan-v2", "gantt_graph_json": '{"nodes":[]}'},
        ],
        "Schedule": [
            {"id": key, "op_id": op, "version": version, "batch_id": batch_id, "source": "internal",
             "basis_kind": "planned", "is_point_event": 0}
            for key, op, version, batch_id in ((1, 1, 1, "B1"), (2, 2, 1, "B2"), (3, 1, 2, "B1"), (4, 3, 2, "B1"))
        ],
        "ScheduleVersionBatches": [
            {"version": version, "batch_ref": "batch-ref-" + batch_id, "batch_id": batch_id}
            for version, batch_id in ((1, "B1"), (1, "B2"), (2, "B1"))
        ],
        "ScheduleDeferredOperations": [],
    }
    # 读源按版本建一次归档、按版本解码一次历史文档（``FactsCaptureBase``）；这里是装着上面这几张表的内存读源。
    source = in_memory_capture(tables)
    baseline = official_baseline(source)
    # 工序 2 只在 v1 有行：B2 整批结案退出了 v2，它不在最新一版 v2 自身的正式范围里。
    assert (baseline["plan_ref"], baseline["version"]) == ("plan-v2", 2)
    assert [row["id"] for row in baseline["rows"]] == [3, 4]
    assert set(source.version_archive_scope(2).batches) == {"B1"}
    assert baseline["frozen_segments"] == {}


def test_immutable_zero_point_work_survives_current_operation_edits(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE BatchOperations SET unit_us=0 WHERE id=?", (case.op_id,))
    case.conn.commit()
    official, original = _adopt(case, "point")
    current = _run(case, "point-compare")
    # Changes made after admission cannot replace either saved generation.
    case.conn.execute("UPDATE BatchOperations SET unit_us=36000000000 WHERE id=?", (case.op_id,))
    case.conn.execute("UPDATE Machines SET name='Changed live lathe' WHERE machine_id='M1'")
    case.conn.commit()
    case.conn.execute("PRAGMA query_only=ON")
    try:
        data = _read(current)
    finally:
        case.conn.execute("PRAGMA query_only=OFF")
    task = data["tasks"][0]
    assert task["plan_ref"] == official["plan_ref"]
    assert task["event_kind"] == "point" and task["duration_seconds"] == 0
    assert task["occupies_resources"] is False
    assert task["machine"]["label"] == "Original lathe"
    assert task["start"] == original.tasks[0]["start"]


def test_formal_deferred_refs_use_original_stage_source_independently_of_current_run(candidate_case):
    case = candidate_case
    second = case.operation(seq=2)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    operation_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                                      (str(second),)).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B1")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({"removed_keys": [], "rows": [{
            "row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
            "available_quantity": 0, "operation_ref": operation_ref, "arrivals": []}]}))
    _adopt(case, "stage", _expected_state="partial", material_strategy="stage")
    current = _run(case, "strict-current", ready_check=False, material_strategy="strict")
    assert current.disposition[operation_ref]["status"] == "eligible"
    data = _read(current)
    assert data["deferred_operation_refs"] == [operation_ref]


def test_baseline_only_resources_keep_frozen_labels_while_active_candidate_resources_use_admission_labels(
    candidate_case,
):
    from core.services.workbench.run.decision_source import admit_decision_query
    from tests.workbench.run_decision_support import snapshot_source

    case = candidate_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Initial M2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Initial O2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.conn.commit()

    _adopt(case, "frozen-v1", "B1", "B2")

    case.conn.execute("UPDATE Machines SET name='Renamed M1' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET name='Renamed O1' WHERE operator_id='O1'")
    case.conn.execute("DELETE FROM MachineOpTypes WHERE machine_id='M1'")
    case.conn.execute("UPDATE Machines SET name='Active M2' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Active O2' WHERE operator_id='O2'")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M2', operator_id='O2' WHERE id=?", (case.op_id,))
    case.conn.commit()

    current = _run(case, "frozen-v2", "B1", "B2")
    data = _read(current)
    by_batch = {row["batch_label"]: row for row in data["tasks"]}
    assert by_batch["B1"]["machine"]["label"] == "Original lathe"
    assert by_batch["B1"]["operator"]["label"] == "Original operator"
    assert by_batch["B2"]["machine"]["label"] == "Initial M2"
    assert by_batch["B2"]["operator"]["label"] == "Initial O2"

    with snapshot_source(
        case.conn,
        current.run["run_ref"],
        admitted_query=admit_decision_query(
            selected_candidate_ref=current.candidate["candidate_ref"],
            comparison_mode="admission_official",
        ),
    ) as source:
        cohort = {(row["kind"], row["ref"]): row["label"] for row in source.resource_cohort["resources"]}
    assert cohort[("machine", case.ref("machine", "M1"))] == "Original lathe"
    assert cohort[("operator", case.ref("operator", "O1"))] == "Original operator"
    assert cohort[("machine", case.ref("machine", "M2"))] == "Active M2"
    assert cohort[("operator", case.ref("operator", "O2"))] == "Active O2"


def test_candidate_metadata_scopes_to_arranged_members_across_partial_and_full_versions(candidate_case):
    case = candidate_case
    case.batch("B2")
    op_b = case.operation("B2")
    case.batch("B3")
    case.operation("B3")
    case.conn.commit()

    def op_ref_for(op_id):
        return case.conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
            (str(op_id),),
        ).fetchone()[0]

    ref_a, ref_b = op_ref_for(case.op_id), op_ref_for(op_b)

    official_v1, source_ab = _adopt(case, "ab-only", "B1", "B2")
    assert set(source_ab.facts.operations) == {ref_a, ref_b}
    full_compare = _run(case, "full-v1", "B1", "B2")

    case.command(
        "create",
        case.task(official_v1["version"], case.op_id),
        case.values(3, actual_end="2026-09-09T08:45:00", effective_processing_hours=0.75),
    )
    seeded_in_window = _run(
        case, "seed-a-in-window", "B1", "B2", start_date="2026-09-09", completed_policy="preserve_actuals"
    )
    assert {row["op_id"] for row in seeded_in_window.raw_tasks} == {case.op_id, op_b}
    seeded_out_of_window = _run(
        case, "seed-a-out-of-window", "B1", "B2", start_date="2026-09-10", completed_policy="preserve_actuals"
    )
    assert {row["op_id"] for row in seeded_out_of_window.raw_tasks} == {op_b}
    baseline_view, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateBaselineScope(seeded_out_of_window.candidate["candidate_ref"]),
        bind_snapshot=lambda scope, state: state,
        continuation=False,
    )
    assert baseline_view["candidate"]["completeness"] == "complete"
    row_a = next(row for row in baseline_view["comparisons"] if row["operation_ref"] == ref_a)
    assert row_a["status"] == "baseline_only"
    assert row_a["candidate_operation_status"] is None
    assert any(reason["code"] == "closed_out_batch" for reason in row_a["reasons"])

    # v2 只含 B2：A 在 09-09 已完工结案、停在 v1，不在 v2（09-10）自身的行里。正式范围只认最新
    # 版本自身的行，v1 的 A 不再回到 v2 之后排产时的正式计划；subset 与 full 各自映射所属版本的工序元数据。
    publish_official_plan(
        case.conn,
        2,
        [{"op_id": op_b, "machine_id": "M1", "operator_id": "O1",
          "start_time": "2026-09-10T10:00:00", "end_time": "2026-09-10T10:45:00"}],
    )
    case.conn.commit()
    subset_compare = _run(case, "subset-v2", "B2", completed_policy="preserve_actuals")

    with TransactionManager(case.conn).transaction(), query_only(case.conn):
        archived = subset_compare.facts
        assert archived.baseline["version"] == 2 and [row["op_id"] for row in archived.baseline["rows"]] == [op_b]
        live_capture = ProductionFactsCapture(case.conn)
        live_capture.bind_scope(resolve_active_scope(case.conn))
        assert same(archived.baseline, official_baseline(live_capture))
        subset_baseline = read_decision_baseline(
            subset_compare.capture, subset_compare.facts, subset_compare.disposition
        )
        subset_by_ref = {row["operation_ref"]: row for row in subset_baseline["tasks"]}
        assert set(subset_by_ref) == {ref_b}
        assert {row["official_version"] for row in subset_baseline["tasks"]} == {2}
        # 正式计划行自带发布时的工种快照，正式侧直接读它。
        assert subset_by_ref[ref_b]["process_type_ref"] == case.ref("op_type", "T1")

        full_baseline = read_decision_baseline(
            full_compare.capture, full_compare.facts, full_compare.disposition
        )
        full_by_ref = {row["operation_ref"]: row for row in full_baseline["tasks"]}
        assert set(full_by_ref) == {ref_a, ref_b}
        assert all(row["process_type_ref"] is not None for row in full_by_ref.values())
        assert set(full_baseline["operation_standards"]) == {ref_a, ref_b}
        assert set(full_baseline["operation_efforts"]) == {ref_a, ref_b}


def test_large_archived_sequences_sort_numerically_across_workspace_baseline_reference_and_completion(
    candidate_case,
):
    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.facts.completion_scope import project_completion_summary
    from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
    from core.services.workbench.run.candidates import WorkbenchRunCandidateQueryService
    from core.services.workbench.run.decision_source import admit_decision_query
    from core.services.workbench.run.decision_workspace import load_reference_workspace
    from core.shared.strict_parse import JS_SAFE_INT_MAX
    from tests.workbench.run_decision_support import snapshot_source

    case = candidate_case
    case.conn.execute("UPDATE BatchOperations SET seq=2 WHERE id=?", (case.op_id,))
    case.conn.commit()
    _adopt(case, "seq-official", "B1")

    case.operation("B1", seq=10, unit_us=3_600_000_000)
    op_3 = case.operation("B1", seq=12, unit_us=3_600_000_000)
    op_4 = case.operation("B1", seq=20, unit_us=3_600_000_000)
    op_5 = case.operation("B1", seq=100, unit_us=3_600_000_000)
    op_6 = case.operation("B1", seq=JS_SAFE_INT_MAX, unit_us=3_600_000_000)
    material_rows = []
    for idx, deferred_op in enumerate((op_3, op_4, op_5, op_6), start=3):
        mat_code = f"MAT_{idx}"
        case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES (?,?,'件')", (mat_code, mat_code))
        op_ref = case.conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
            (str(deferred_op),),
        ).fetchone()[0]
        material_rows.append(
            {
                "row_key": None,
                "material_ref": case.ref("material", mat_code),
                "required_quantity": 2,
                "available_quantity": 0,
                "operation_ref": op_ref,
                "arrivals": [],
            }
        )
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B1")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            batch_ref,
            normalize_material_changes({"removed_keys": [], "rows": material_rows}),
        )

    current = _run(case, "seq-stage", "B1", _expected_state="partial", material_strategy="stage")
    run_ref = current.run["run_ref"]
    cand_ref = current.candidate["candidate_ref"]
    noop_bind = lambda scope, state: state  # noqa: E731

    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.run.candidates import (
        build_candidate_workspace_base,
        project_candidate_workspace_from_base,
    )

    with candidate_read_snapshot(case.conn):
        source, candidate_dto = WorkbenchRunCandidateQueryService(case.conn).load_workspace_source(cand_ref)
    cand_base, _ = build_candidate_workspace_base(source, candidate_dto=candidate_dto)
    ws_asc = project_candidate_workspace_from_base(
        cand_base, RunCandidateReadScope(cand_ref, sort="sequence", order="asc")
    )
    ws_desc = project_candidate_workspace_from_base(
        cand_base, RunCandidateReadScope(cand_ref, sort="sequence", order="desc")
    )
    assert [row["sequence"] for row in ws_asc["tasks"]] == [2, 10]
    assert [row["sequence"] for row in ws_desc["tasks"]] == [10, 2]
    expected_unplanned_asc = [12, 20, 100, JS_SAFE_INT_MAX]
    assert [row["sequence"] for row in ws_asc["unplanned_operations"]] == expected_unplanned_asc
    assert [row["sequence"] for row in ws_desc["unplanned_operations"]] == list(reversed(expected_unplanned_asc))
    # 未安排的工序也带它自己保存的来源，详情面板据此写“来源”。
    assert {row["source"] for row in ws_asc["unplanned_operations"]} == {"internal"}

    base_asc, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateReadScope(cand_ref, sort="sequence", order="asc"), bind_snapshot=noop_bind, continuation=False
    )
    base_desc, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateReadScope(cand_ref, sort="sequence", order="desc"), bind_snapshot=noop_bind, continuation=False
    )
    expected_all_asc = [2, 10, 12, 20, 100, JS_SAFE_INT_MAX]
    assert [row["sequence"] for row in base_asc["comparisons"]] == expected_all_asc
    assert [row["sequence"] for row in base_desc["comparisons"]] == list(reversed(expected_all_asc))

    ref_ws, _ = read_view(load_reference_workspace,
        case.conn,
        run_ref,
        bind_snapshot=noop_bind,
        admitted_query=admit_decision_query(selected_candidate_ref=cand_ref, comparison_mode="admission_official"),
    )
    assert [row["sequence"] for row in ref_ws["unplanned_operations"]] == [10, 12, 20, 100, JS_SAFE_INT_MAX]
    assert {row["source"] for row in ref_ws["unplanned_operations"]} == {"internal"}

    with snapshot_source(
        case.conn,
        run_ref,
        admitted_query=admit_decision_query(selected_candidate_ref=cand_ref),
    ) as source:
        detailed_scope = source.completion.scope(cand_ref, details=True)
        recomputed_scope = project_completion_summary(
            source.completion.delivery(cand_ref), source.completion.work_items(cand_ref, batch_refs=set(source.batch_refs))
        )
    assert [row["sequence"] for row in detailed_scope["remaining_batches"][0]["operations"]] == expected_unplanned_asc
    assert recomputed_scope["deferred_operation_refs"] == detailed_scope["deferred_operation_refs"]


def test_candidate_baseline_preserves_frozen_execution_seed_segment_labels_across_renames(candidate_case):
    """R5-MIN06：候选基线对正时长自制 execution_seed 行消费 ScheduleHistory.gantt_graph_json 冻结段，
    保留正式版冻结的次段机台/人员名称，不随 v2->v3 之间的主数据改名回漂。"""
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService

    case, conn = candidate_case, candidate_case.conn
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill 2')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Op 2')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    conn.execute("UPDATE BatchOperations SET seq=1, setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.operation("B1", seq=2, op_code="OP-TAIL", machine_id="M1", operator_id="O1", setup_us=3_600_000_000, unit_us=0)
    conn.commit()

    v1, _ = _adopt(case, "frozen-seg-v1", "B1", start_date="2026-09-09", end_date="2026-09-12")
    v1_task_ref = conn.execute(
        "SELECT task_ref FROM Schedule WHERE version=? AND op_id=?", (v1["version"], case.op_id)
    ).fetchone()[0]
    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")

    writer = WorkbenchProductionReportService(conn, clock=lambda: datetime(2026, 9, 9, 12, 0), actor_provider=lambda: "tester")
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    for idx, (start, end, machine_ref, operator_ref) in enumerate((
        ("2026-09-09T08:00:00", "2026-09-09T09:00:00", m1, o1),
        ("2026-09-09T09:00:00", "2026-09-09T10:00:00", m2, o2),
    ), start=1):
        res = writer.execute(
            "create",
            v1_task_ref,
            {
                "actual_start": start,
                "actual_end": end,
                "completed_quantity": 1,
                "effective_processing_hours": 1.0,
                "actual_machine_ref": machine_ref,
                "actual_operator_ref": operator_ref,
                "remark": "",
            },
            request_key=f"decision-frozen-seg-rep-{idx:04d}",
            admit_context=lambda *_args: noop,
        )
        assert res["result"] == "committed", res

    conn.execute("UPDATE Machines SET name='Mill 2 Renamed' WHERE machine_id='M2'")
    conn.execute("UPDATE Operators SET name='Op 2 Renamed' WHERE operator_id='O2'")
    conn.commit()
    _adopt(case, "frozen-seg-v2", "B1", start_date="2026-09-09", end_date="2026-09-12", completed_policy="preserve_actuals")

    conn.execute("UPDATE Machines SET name='Mill 2 Later' WHERE machine_id='M2'")
    conn.execute("UPDATE Operators SET name='Op 2 Later' WHERE operator_id='O2'")
    conn.commit()
    v3 = _run(case, "frozen-seg-v3", "B1", start_date="2026-09-09", end_date="2026-09-12", completed_policy="preserve_actuals")

    op_ref = conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
        (str(case.op_id),),
    ).fetchone()[0]
    baseline_data = _read(v3)
    baseline_task = next(row for row in baseline_data["tasks"] if row["operation_ref"] == op_ref)
    assert [seg["machine"]["label"] for seg in baseline_task["occupied_segments"]] == ["Original lathe", "Mill 2 Renamed"]
    assert [seg["operator"]["label"] for seg in baseline_task["occupied_segments"]] == ["Original operator", "Op 2 Renamed"]

    cand_task = next(row for row in v3.tasks if row["operation_ref"] == op_ref)
    assert [seg["machine"]["label"] for seg in cand_task["occupied_segments"]] == ["Original lathe", "Mill 2 Later"]
    assert [seg["operator"]["label"] for seg in cand_task["occupied_segments"]] == ["Original operator", "Op 2 Later"]

    compared, _ = WorkbenchRunCandidateBaselineQueryService(conn).baseline(
        RunCandidateBaselineScope(v3.candidate["candidate_ref"]),
        bind_snapshot=lambda _scope, state: state,
        continuation=False,
    )
    comp = next(row for row in compared["comparisons"] if row["operation_ref"] == op_ref)
    assert [seg["machine"]["label"] for seg in comp["baseline_segment"]["occupied_segments"]] == ["Original lathe", "Mill 2 Renamed"]
    assert [seg["operator"]["label"] for seg in comp["baseline_segment"]["occupied_segments"]] == ["Original operator", "Op 2 Renamed"]
    assert [seg["machine"]["label"] for seg in comp["candidate"]["occupied_segments"]] == ["Original lathe", "Mill 2 Later"]
    assert [seg["operator"]["label"] for seg in comp["candidate"]["occupied_segments"]] == ["Original operator", "Op 2 Later"]


def test_official_changeovers_and_reference_workspace_show_the_published_seed_labels_across_renames(candidate_case):
    """正式侧换型明细与参考工作区读同一份发布时冻结的实占段：v2 发布时 M2 叫 Mill 2 Renamed，排产前又改名 Mill 2 Later。
    默认窗与自定义窗的正式侧 M2 车削→铣削切换都写发布时的名称，与参考工作区里铣削的实占段同名；候选侧按受理归档名称。"""
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    from core.services.workbench.run.decision_source import admit_decision_query
    from core.services.workbench.run.decision_workspace import load_reference_workspace
    from tests.workbench.run_decision_support import snapshot_source

    case, conn = candidate_case, candidate_case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill 2')")
    conn.executemany("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,?)",
                     (("M1", "T2"), ("M2", "T1"), ("M2", "T2")))
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Op 2')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    conn.execute("UPDATE BatchOperations SET setup_us=3600000000, unit_us=0 WHERE id=?", (case.op_id,))
    milling = case.operation("B1", seq=2, op_type_id="T2", op_type_name="Milling", setup_us=3_600_000_000, unit_us=0)
    case.operation("B1", seq=3, setup_us=3_600_000_000, unit_us=0)
    conn.commit()
    window = {"start_date": "2026-09-09", "end_date": "2026-09-12"}
    v1, _ = _adopt(case, "frozen-changeover-v1", "B1", **window)
    writer = WorkbenchProductionReportService(conn, clock=lambda: datetime(2026, 9, 9, 12, 0), actor_provider=lambda: "tester")
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    # 车削与铣削都在 M2/O2 上报完（B1 第 3 道未报，整批不结案），v2 把两段冻结成执行种子。
    for op_id, start, end in ((case.op_id, "08:00:00", "09:00:00"), (milling, "09:00:00", "10:00:00")):
        task_ref = conn.execute("SELECT task_ref FROM Schedule WHERE version=? AND op_id=?", (v1["version"], op_id)).fetchone()[0]
        res = writer.execute(
            "create", task_ref,
            {"actual_start": "2026-09-09T" + start, "actual_end": "2026-09-09T" + end, "completed_quantity": 1,
             "effective_processing_hours": 1.0, "actual_machine_ref": case.ref("machine", "M2"),
             "actual_operator_ref": case.ref("operator", "O2"), "remark": ""},
            request_key="decision-frozen-changeover-rep-" + str(op_id).zfill(4), admit_context=lambda *_args: noop)
        assert res["result"] == "committed", res
    conn.execute("UPDATE Machines SET name='Mill 2 Renamed' WHERE machine_id='M2'")
    conn.commit()
    _adopt(case, "frozen-changeover-v2", "B1", **window)
    conn.execute("UPDATE Machines SET name='Mill 2 Later' WHERE machine_id='M2'")
    conn.commit()
    current = _run(case, "frozen-changeover-v3", "B1", **window)
    run_ref, cand_ref = current.run["run_ref"], current.candidate["candidate_ref"]
    milling_ref, m2 = operation_ref(case, milling), case.ref("machine", "M2")

    filters = {"event_side": "all", "machine_ref": m2, "sort": "next_start", "order": "asc"}
    for bounds in ({}, {"range_start": "2026-09-09T08:00:00", "range_end": "2026-09-09T16:00:00"}):
        query = admit_decision_query(selected_candidate_ref=cand_ref, comparison_mode="admission_official", **bounds)
        with snapshot_source(conn, run_ref, admitted_query=query) as source:
            for key in ("reference", source.selected_ref):
                source.materialize_changeovers(key)
        events, total = source.changeovers.paged_impacts(filters, offset=0, size=10)
        by_side = {event["event_side"]: event for event in events}
        assert total == 2 and set(by_side) == {"reference", "selected"}, events
        for side, label in (("reference", "Mill 2 Renamed"), ("selected", "Mill 2 Later")):
            event = by_side[side]
            assert (event["next_operation_ref"], event["previous"]["process_label"]) == (milling_ref, "Turning")
            assert event["machine_label"] == label
        workspace, _ = read_view(load_reference_workspace, conn, run_ref, bind_snapshot=lambda _scope, state: state,
                                                admitted_query=query)
        task = next(row for row in workspace["tasks"] if row["operation_ref"] == milling_ref)
        assert [seg["machine"]["label"] for seg in task["occupied_segments"]] == [by_side["reference"]["machine_label"]]


def test_baseline_window_judges_a_side_without_an_arrangement_by_the_other_side(candidate_case):
    """候选对照的时间范围与看板对比同一条规则（``pair_in_time``）：一侧没有安排就看另一侧。只在正式计划里的工序（这次没选
    B2）只在它的正式安排落进范围时列出；两侧都没有安排的工序（B1 第 2 道待料）没有时间区间，任何范围都列出。"""
    case = candidate_case
    case.batch("B2")
    official_only_op = case.operation("B2")
    case.conn.commit()
    _adopt(case, "window-official", "B1", "B2")
    waiting_op = case.operation("B1", seq=2, unit_us=3_600_000_000)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_W','MAT_W','件')")
    official_only, waiting = operation_ref(case, official_only_op), operation_ref(case, waiting_op)
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B1")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "MAT_W"),
                                          "required_quantity": 2, "available_quantity": 0, "operation_ref": waiting,
                                          "arrivals": []}]}))
    from tests.workbench.batch_support import withdraw_batch

    withdraw_batch(case.conn, "B2")
    current = _run(case, "window-b1", "B1", _expected_state="partial", material_strategy="stage")
    cand_ref = current.candidate["candidate_ref"]

    def compared(**window):
        data, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
            RunCandidateBaselineScope(cand_ref, **window), bind_snapshot=lambda scope, state: state, continuation=False)
        return {row["operation_ref"]: row for row in data["comparisons"]}, data["time_scope"]

    full, _ = compared()
    assert full[official_only]["candidate"] is None and full[official_only]["baseline_segment"] is not None
    assert full[waiting]["candidate"] is None and full[waiting]["baseline_segment"] is None
    start, end = (local_time(full[official_only]["baseline_segment"][key]) for key in ("start", "end"))
    after, time_scope = compared(range_start=end.isoformat(), range_end=(end + timedelta(hours=1)).isoformat())
    assert official_only not in after and waiting in after
    assert time_scope["unknown_or_zero_interval_policy"] == "arranged_side_decides_point_at_instant"
    within, _ = compared(range_start=start.isoformat(), range_end=end.isoformat())
    assert official_only in within and waiting in within
