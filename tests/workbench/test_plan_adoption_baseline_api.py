"""Current strict DTO, cross-page identities and pinned CSV/XLSX exports."""

import csv
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from io import StringIO

import pytest

from core.models.duration import DAY_US, HOUR_US
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.adoption import WorkbenchTrialSaveAndAdoptService
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.plan_adoption_baseline_support import trial_case as trial_case  # noqa: F401
from tests.workbench.plan_adoption_baseline_support import two_versions
from tests.workbench.plan_read_support import make_api
from tests.workbench.plan_transport_support import (
    catalog_fixture,
    export_fixture,
    follow_up_fixture,
    run_probe,
    workspace_fixture,
)
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adopter
from tests.workbench.run_candidate_support import compute
from tests.workbench.trial_adoption_support import op_ref
from tests.workbench.trial_adoption_support import service as trial_adopter
from tests.workbench.trial_support import NOW, changed, create, move, report_internal
from tests.workbench.trial_support import service as trial_service
from web.routes.workbench.write_context import admit_write_context, issue_write_context


@pytest.mark.parametrize("source", ["trial"])
def test_cross_page_catalog_workspace_and_strict_dto(trial_case, tmp_path, source):
    first, second = two_versions(trial_case, source)
    api = make_api(trial_case.path)
    latest = catalog_fixture(api, "new official", size=1)
    page = latest["payload"]
    original = catalog_fixture(api, "original official", size=1, cursor=page["data"]["page"]["next_cursor"],
                               snapshot_ref=page["meta"]["snapshot_ref"])
    assert latest["payload"]["data"]["plans"][0]["plan_ref"] == second["plan_ref"]
    assert original["payload"]["data"]["plans"][0]["plan_ref"] == first["plan_ref"]
    selected = workspace_fixture(api, source + " adopted", second["plan_ref"])
    baseline = selected["payload"]["data"]["projections"]["baseline"]
    assert baseline["state"] == "available" and baseline["baseline_plan"]["plan_ref"] == first["plan_ref"]
    provenance = selected["payload"]["data"]["provenance"]
    assert provenance["source_kind"] == "trial_adoption"
    assert provenance["algorithm"] is None and provenance["run_ref"] is None
    assert provenance["source_label"] and provenance["adopted_at"] and provenance["finished_at"]
    assert provenance["baseline"]["kind"] == "trial_creation_official"
    assert provenance["baseline"]["baseline_ref"] == first["plan_ref"]
    assert provenance["baseline"]["captured_at"] == provenance["accepted_at"]
    initial = workspace_fixture(api, "first adoption", first["plan_ref"])
    assert initial["payload"]["data"]["provenance"]["baseline"]["baseline_ref"] is None
    initial_snap = initial["payload"]["meta"]["snapshot_ref"]
    initial_baseline = follow_up_fixture(api, "first adoption unavailable baseline", initial, "baseline")
    assert initial_baseline["payload"]["data"]["state"] == "unavailable"
    assert initial_baseline["payload"]["data"]["items_complete"] is False
    assert initial_baseline["payload"]["meta"]["snapshot_ref"] == initial_snap
    assert initial_baseline["payload"]["meta"]["as_of"] == initial["payload"]["meta"]["as_of"]
    selected_snap = selected["payload"]["meta"]["snapshot_ref"]
    selected_as_of = selected["payload"]["meta"]["as_of"]
    selected_tasks = follow_up_fixture(api, "adopted tasks page", selected, "tasks", page=1)
    selected_graph = follow_up_fixture(api, "adopted gantt graph", selected, "gantt_graph")
    selected_capacity = follow_up_fixture(api, "adopted capacity", selected, "capacity")
    selected_baseline = follow_up_fixture(api, "adopted baseline", selected, "baseline")
    for chunk in (selected_tasks, selected_graph, selected_capacity, selected_baseline):
        assert chunk["payload"]["meta"]["snapshot_ref"] == selected_snap
        assert chunk["payload"]["meta"]["as_of"] == selected_as_of
    assert selected_tasks["payload"]["data"]["tasks_complete"] is True
    assert selected_graph["payload"]["data"]["gantt_graph"]["nodes_complete"] is True
    assert selected_capacity["payload"]["data"]["calendar"]["windows_complete"] is True
    assert selected_capacity["payload"]["data"]["occupancy"]["segments_complete"] is True
    assert selected_baseline["payload"]["data"]["state"] == "available"
    assert selected_baseline["payload"]["data"]["items_complete"] is True
    plan_end = selected["payload"]["data"]["plan_span"]["end"]
    after_plan = workspace_fixture(api, "range after the plan is empty, not the whole plan", second["plan_ref"], range_start=plan_end,
                                   range_end=(datetime.fromisoformat(plan_end) + timedelta(hours=1)).isoformat())
    assert after_plan["payload"]["data"]["tasks"] == [] and after_plan["payload"]["data"]["task_span"] is None
    exports = [export_fixture(api, "adopted " + file_format + " export", selected, file_format) for file_format in ("csv", "xlsx")]
    fixtures = [latest, original, selected, initial, initial_baseline, selected_graph, selected_capacity,
                selected_baseline, after_plan, *exports]
    assert initial["payload"]["data"]["projections"]["baseline"]["reason_code"] == "no_adoption_baseline"
    assert initial["payload"]["data"]["projections"]["baseline"]["reason"] == "这是首版正式计划，没有上一版可供对比。"
    assert initial_baseline["payload"]["data"]["reason_code"] == "no_adoption_baseline"
    assert initial_baseline["payload"]["data"]["reason"] == "这是首版正式计划，没有上一版可供对比。"
    # 传输边界自检的唯一入口：非法输入都建在这几份真实信封上。
    run_probe(tmp_path, fixtures, {"catalog_more": latest["payload"], "catalog_last": original["payload"],
                                   "workspace": selected["payload"], "baseline": selected_baseline["payload"]})


def test_formal_supplier_identity_and_baseline_resource_names_follow_their_adoptions(trial_case, tmp_path):
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('XT','Heat treatment','external')")
    case.conn.executemany("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES (?,?,172800000000)",
                         (("XS1", "First supplier"), ("XS2", "Second supplier"), ("XS3", "Current replacement")))
    case.conn.executemany("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES (?,'XT')",
                         (("XS1",), ("XS2",), ("XS3",)))
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
                      "VALUES ('P1',2,'XT','Heat treatment','external','XS1',172800000000)")
    external = case.operation(seq=2, op_type_id="XT", op_type_name="Heat treatment", source="external",
                              supplier_id="XS1", ext_us=2 * DAY_US, machine_id=None, operator_id=None)
    case.conn.commit()
    _, refs = compute(case)
    adopter = candidate_adopter(case.conn)
    preview = adopter.preview(refs[0])
    first = adopter.adopt(refs[0], preview["write_context"]["write_token"], "formal-source-v1-adoption", INTENT)["data"]["official_plan"]
    case.conn.execute("UPDATE BatchOperations SET supplier_id='XS2' WHERE id=?", (external,))
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": first["plan_ref"]}}, key="formal-source-trial-create")
    draft = changed(case, draft, start="2026-09-09T08:00:00", machine="M2", operator="O2", key="formal-source-trial-change")
    saved = trial_service(case.conn).save(draft["draft_ref"], {"name": "Changed resources"},
        draft["write_context"]["write_token"], "formal-source-trial-save")["data"]
    adopter = trial_adopter(case.conn)
    preview = adopter.preview(saved["scenario_ref"])
    assert preview["validation"]["can_adopt"], preview
    second = adopter.adopt(saved["scenario_ref"], preview["write_context"]["write_token"],
                            "formal-source-v2-adoption", INTENT)["data"]["official_plan"]
    case.conn.execute("UPDATE BatchOperations SET supplier_id='XS3' WHERE id=?", (external,))
    case.conn.execute("UPDATE Suppliers SET name='Renamed current supplier' WHERE supplier_id IN ('XS1','XS2')")
    case.conn.execute("UPDATE Machines SET name='Renamed current M1' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET name='Renamed current O1' WHERE operator_id='O1'")
    case.conn.execute("UPDATE Machines SET name='Renamed current M2' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Renamed current O2' WHERE operator_id='O2'")
    case.conn.commit()
    api = make_api(case.path)
    old = workspace_fixture(api, "original adopted supplier", first["plan_ref"])
    current = workspace_fixture(api, "trial adopted resources and suppliers", second["plan_ref"])
    original, data = old["payload"]["data"], current["payload"]["data"]
    assert original["provenance"]["source_kind"] == "candidate_adoption" and original["provenance"]["algorithm"] is not None
    assert next(row for row in original["tasks"] if row["sequence"] == 2)["supplier_ref"] == case.ref("supplier", "XS1")
    old_directory = {row["ref"]: row for row in original["resources"]}
    assert old_directory[case.ref("machine", "M1")]["label"] == "Lathe 1"
    assert old_directory[case.ref("operator", "O1")]["label"] == "Operator 1"
    assert old_directory[case.ref("supplier", "XS1")]["label"] == "First supplier"
    current_external = next(row for row in data["tasks"] if row["sequence"] == 2)
    assert current_external["supplier_ref"] == case.ref("supplier", "XS2")
    baseline = data["projections"]["baseline"]
    assert baseline["state"] == "available", baseline
    assert baseline["compared_fields"] == ["start", "end", "machine_ref", "operator_ref", "supplier_ref"]
    assert baseline["items"] == [] and baseline["item_count"] == 2 and baseline["items_complete"] is False
    detail = follow_up_fixture(api, "trial adopted baseline", current, "baseline")
    baseline_detail = detail["payload"]["data"]
    assert baseline_detail["items_complete"] is True and baseline_detail["item_count"] == 2
    assert baseline_detail["basis"] == "trial_adoption"
    external_item = next(row for row in baseline_detail["items"] if row["before"]["sequence"] == 2)
    before_external = external_item["before"]
    assert before_external["supplier_ref"] == case.ref("supplier", "XS1")
    assert before_external["supplier_label"] == "First supplier"
    assert "supplier_ref" in external_item["changed_fields"]
    assert current_external["supplier_label"] == "Second supplier"
    assert external_item["after"] == {"task_ref": current_external["task_ref"]}
    directory = {row["ref"]: row for row in data["resources"]}
    assert directory[case.ref("machine", "M1")]["label"] == "Lathe 1"
    assert directory[case.ref("operator", "O1")]["label"] == "Operator 1"
    assert directory[case.ref("machine", "M2")]["label"] == "Lathe 2"
    assert directory[case.ref("operator", "O2")]["label"] == "Operator 2"
    assert directory[case.ref("supplier", "XS1")]["label"] == "First supplier"
    assert directory[case.ref("supplier", "XS2")]["label"] == "Second supplier"
    assert case.ref("supplier", "XS3") not in directory
    # 前端按页拼接的对照必须等于后端一次读出的完整对照（每一页都由后端按同一计划、范围与事实重绑）。
    paged = follow_up_fixture(api, "trial adopted baseline across pages", current, "baseline", size=1)
    paged["pages"] = [api.read("/" + second["plan_ref"] + "/baseline", **paged["scope"], page=2)]
    assert paged["pages"][0]["data"]["page"]["has_more"] is False
    paged["expected"] = deepcopy(paged["payload"])
    del paged["expected"]["data"]["page"]
    paged["expected"]["data"].update(items=baseline_detail["items"], items_complete=True)
    run_probe(tmp_path, [old, current, detail, paged])


def _rename(case, suffix):
    for number in (1, 2, 3):
        case.conn.execute("UPDATE Machines SET name=? WHERE machine_id=?", (f"Lathe {number}{suffix}", f"M{number}"))
        case.conn.execute("UPDATE Operators SET name=? WHERE operator_id=?", (f"Operator {number}{suffix}", f"O{number}"))
    case.conn.commit()


def _run(case, key, at):
    settings = case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-20")
    accepted = case.accept(key="segment-names-run-" + key, settings=settings)
    run = WorkbenchRunWorker(case.conn, clock=lambda: at, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    return run["candidates"][0]["candidate_ref"]


def _adopt(case, ref, key, at):
    adopter = candidate_adopter(case.conn, clock=lambda: at)
    preview = adopter.preview(ref)
    assert preview["validation"]["can_adopt"], preview["validation"]
    return adopter.adopt(ref, preview["write_context"]["write_token"], "segment-names-adopt-" + key, INTENT)["data"]["official_plan"]


def _segment_names(api, plan):
    workspace = api.read("/" + plan["plan_ref"] + "/workspace")
    return workspace, {
        task["operation_ref"]: [(seg["role"], seg["machine"]["label"], seg["operator"]["label"])
                                for seg in task["occupied_segments"]]
        for task in workspace["data"]["tasks"]
    }


@pytest.mark.parametrize("entry", ["adopt", "save_and_adopt"])
def test_official_names_follow_each_segment_owner_after_renames_between_draft_and_save(trial_case, entry):
    """A3：完工种子、在制续占与暂停后从 M1 改到 M2 的余段，建稿与保存之间给设备和人员改名，再普通采用或一步保存并采用：
    实绩段、保留安排和续占取建稿名，真新槽取保存名，同一人员 O1 在 M1 历史段与 M2 新槽上各显示一套名称；正式排程行、
    冻结实绩段读出的占用明细与 CSV 导出逐段一致，采用后再改名也不漂移。候选采用的冻结段取生成快照名。"""
    case = trial_case
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.batch("B2")
    seed = case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    wip = case.operation("B2", seq=2, machine_id="M3", operator_id="O3", unit_us=HOUR_US)
    case.conn.commit()
    v1_at = datetime(2026, 9, 10, 7)
    v1 = _adopt(case, _run(case, "v1-0001", v1_at), "v1-0001", v1_at)
    for op_id, quantity, start, end, machine, operator in (
        (case.op_id, 1, "08", "09", "M1", "O1"), (seed, 3, "08", "09", "M2", "O2"), (wip, 1, "09", "10", "M3", "O3"),
    ):
        report_internal(case, v1["version"], op_id, quantity, start=f"2026-09-10T{start}:00:00",
                        end=f"2026-09-10T{end}:00:00", hours=1.0, machine=machine, operator=operator)
    paused_ref, seed_ref, wip_ref = (op_ref(case.conn, op_id) for op_id in (case.op_id, seed, wip))
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 10))
    assert progress.register_pause(paused_ref, {"reason": "让机转产", "declared_operator": "班长"},
                                   request_key="segment-names-pause-0001")["result"] == "committed"
    estimated = WorkbenchExecutionProgressService(case.conn, clock=lambda: NOW).set_finish_estimate(
        wip_ref, {"estimated_finish_at": "2026-09-10T15:00:00", "declared_operator": "班长"},
        request_key="segment-names-estimate-01")
    assert estimated["result"] == "committed", estimated
    # 候选生成之后、采用之前改名：候选采用的冻结段仍是生成快照里的名称。
    candidate = _run(case, "v2-0001", NOW)
    _rename(case, " A")
    v2 = _adopt(case, candidate, "v2-0001", NOW)
    api = make_api(case.path)
    _, generated = _segment_names(api, v2)
    assert {seg[1:] for segs in generated.values() for seg in segs if seg[0] == "actual"} == {
        ("Lathe 1", "Operator 1"), ("Lathe 2", "Operator 2"), ("Lathe 3", "Operator 3")}

    draft = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="segment-names-create-0001")
    _rename(case, " W")
    moved = move(case, draft, paused_ref, machine="M2", operator="O1", start="2026-09-10T13:00:00",
                 key="segment-names-move-000001")
    assert moved["validation"]["constraints_status"] == "valid", moved["validation"]
    if entry == "adopt":
        saved = trial_service(case.conn).save(moved["draft_ref"], {"name": "Segment names"},
                                              moved["write_context"]["write_token"], "segment-names-save-000001")["data"]
        adopter, ref = trial_adopter(case.conn, clock=lambda: NOW), saved["scenario_ref"]
        preview = adopter.preview(ref)
        adopt, value = adopter.adopt, INTENT
    else:
        adopter, ref = WorkbenchTrialSaveAndAdoptService(
            case.conn, integration_enabled=True, context_factory=issue_write_context,
            context_admitter=admit_write_context, clock=lambda: NOW), moved["draft_ref"]
        preview = adopter.preview_save_and_adopt(ref, expected_revision=moved["revision"])
        adopt, value = adopter.save_and_adopt, {"name": "Segment names", **INTENT}
    assert preview["validation"]["can_adopt"], preview["validation"]
    adopted = adopt(ref, preview["write_context"]["write_token"], "segment-names-trial-adopt-1", value)
    assert adopted["result"] == "committed", adopted
    _rename(case, " Z")

    workspace, segments = _segment_names(api, adopted["data"]["official_plan"])
    assert {task["operation_ref"]: (task["machine_label"], task["operator_label"])
            for task in workspace["data"]["tasks"]} == {
        paused_ref: ("Lathe 2 W", "Operator 1 W"), seed_ref: ("Lathe 2 A", "Operator 2 A"),
        wip_ref: ("Lathe 3 A", "Operator 3 A")}
    assert segments == {
        paused_ref: [("actual", "Lathe 1 A", "Operator 1 A"), ("planned", "Lathe 2 W", "Operator 1 W")],
        seed_ref: [("actual", "Lathe 2 A", "Operator 2 A")],
        wip_ref: [("actual", "Lathe 3 A", "Operator 3 A"), ("planned", "Lathe 3 A", "Operator 3 A")],
    }
    exported = api.get("/" + adopted["data"]["official_plan"]["plan_ref"] + "/export", format="csv",
                       snapshot_ref=workspace["meta"]["snapshot_ref"])
    assert exported.status_code == 200, exported.get_data(as_text=True)
    operations = {task["task_ref"]: task["operation_ref"] for task in workspace["data"]["tasks"]}
    rows = {}
    for row in csv.DictReader(StringIO(exported.data.decode("utf-8-sig"))):
        rows.setdefault(operations[row["任务编号"][1:]], []).append((row["设备名称"][1:], row["人员名称"][1:]))
    assert rows == {ref: [seg[1:] for seg in segs] for ref, segs in segments.items()}
