"""试调成员边界：建稿时已退出的来源成员、之后同步替换进来源批次的新工序与同号重建的新批次都不是这次试调的工作；建稿先
定参与成员再报基础缺口；交期按批次显示的批次头，候选与正式计划两种来源同一把标尺；保存方案与重开、历史指标按同一份
保存时有效成员；保存记下的不重排时段成员只是按时段原样保留的安排，不含合并外协组按实际周期推出的成员。"""

from contextlib import nullcontext
from datetime import date, datetime

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.trial_scenario_archive import saved_effective_members
from core.services.workbench.history_entries.conditions import production_conditions
from core.services.workbench.history_entries.conditions_source import ConditionSource
from core.services.workbench.history_entries.packets import TrialPacket
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.decision_history_support import api as history_api
from tests.workbench.decision_history_support import read as history_read
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import (
    batch_command,
    changed,
    create,
    load_verified_scenario,
    read_draft,
    record_template_births,
    revise_template_hours,
    service,
    settle_part_template,
    sync_operations,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case


def _operation_ref(case, op_id):
    return case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?",
                             (str(op_id),)).fetchone()[0]


def _run(case, key, *batch_ids, **settings):
    accepted = case.accept(key="member-scope-run-" + key, settings=case.settings(*batch_ids, **settings))
    return WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))


def _candidate(case, key, *batch_ids, **settings):
    run = _run(case, key, *batch_ids, **settings)
    assert run is not None and run["state"] == "complete", run
    return run["candidates"][0]["candidate_ref"]


def _adopt_candidate(case, key, candidate_ref):
    adopter = candidate_adoption_service(case.conn)
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(candidate_ref, checked["write_context"]["write_token"], "member-scope-adopt-" + key, INTENT)
    assert adopted["result"] == "committed", adopted
    return adopted["data"]["official_plan"]


def _save(case, draft, key):
    return written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Member scope " + key},
                                   draft["write_context"]["write_token"], "member-scope-save-" + key))


def _adopt_scenario(case, saved, key):
    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "member-scope-trial-adopt-" + key, INTENT)
    assert adopted["result"] == "committed", adopted
    return adopted


def _packet(case, saved):
    scenario = load_verified_scenario(case.conn, saved["scenario_ref"])
    return TrialPacket(saved["scenario_ref"], scenario.saved, scenario.head,
                       scenario.rows, scenario.origin)


def _condition_entities(packet, category, field):
    projection = production_conditions(ConditionSource(packet))[0]
    return {entity for row_category, entity, row_field in projection.rows if (row_category, row_field) == (category, field)}


def _adoption_entry(case, adopted, *metric_keys):
    """经公开的历史读取（GET decision-history 正式时间线）读这次试调采用的条目。"""
    client = history_api(case)
    return history_read(client, timeline="official", selected_entry_ref="adoption:" + adopted["receipt_ref"],
                        metric_keys=list(metric_keys))["data"]["selection"]["entry"]


def _template_route(case):
    """P1 的工艺模板只有一道车削，B1 的工序生于它；之后工艺把单件工时改成半小时，B1 的工序没改过，经公开同步时按模板
    替换。"""
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us)"
                      " VALUES ('P1',1,'T1','Turning','internal',0,3600000000)")
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    revise_template_hours(case.conn, "member-scope-template-hours", {1: {"unit_hours": 0.5}})


def _require_material(case, batch_id, op_id):
    """经公开批次物料服务给这一批登记一条已齐套的钢材需求。"""
    batch_ref = case.ref("batch", batch_id)
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 3, "available_quantity": 3,
                                          "operation_ref": _operation_ref(case, op_id), "arrivals": []}]}))


def _readonly_codes(task):
    return [reason["code"] for reason in task["edit_context"]["blocked_reasons"]]


def test_operations_synced_in_before_the_draft_stay_out_of_the_trial_work_and_its_adoption_history(trial_case):
    """旧候选含 B1（M1 上 3 小时）、B2（M2 上单件 2/3 小时，即 40 分钟）；之后经公开工序同步（batch.sync_confirm）按模板
    替换 B1 的工序，再从旧候选建稿：B1 的旧工序已退出本次试调，替换进来的新工序也不是这次试调的工作。保存后 B1 仍说明已
    删除或被替换，正式采用 B2 成功（写历史条目不因新工序没有建稿执行快照而失败），历史条件与历史范围都只含 B2；公开历史
    读取里这次采用的跨度按候选口径只算参与的 B2，精确到 4 位小数。"""
    case = trial_case
    _template_route(case)
    case.batch("B2", quantity=1)
    b2 = case.operation("B2", machine_id="M2", operator_id="O2", unit_us=2 * HOUR_US // 3)
    case.conn.commit()
    old = _candidate(case, "synced-scope", "B1", "B2")
    sync_operations(case, "B1", "member-scope-sync-01")

    draft = create(case, {"base": {"candidate_ref": old}}, key="member-scope-synced-create")
    saved = _save(case, draft, "synced")
    tasks = {task["batch_id"]: task for task in saved["tasks"]}
    assert _readonly_codes(tasks["B1"]) == ["operation_identity_changed", "scenario_readonly"]
    assert _readonly_codes(tasks["B2"]) == ["scenario_readonly"]
    assert tasks["B1"]["operation_effort"]["counted_in_after"] is False
    assert tasks["B1"]["operation_effort"]["frozen_reason"] == {
        "code": "operation_identity_changed",
        "message": "工序已删除或被替换，当前侧显示建草稿时冻结记录，不计入当前汇总。",
    }
    assert tasks["B2"]["operation_effort"]["counted_in_after"] is True
    assert tasks["B2"]["operation_effort"]["frozen_reason"] is None
    adopted = _adopt_scenario(case, saved, "synced")

    packet = _packet(case, saved)
    b2_ref, b2_op_ref = case.ref("batch", "B2"), _operation_ref(case, b2)
    assert _condition_entities(packet, "scope", "batch_member") == {b2_ref}
    assert _condition_entities(packet, "scope", "operation_member") == {b2_op_ref}
    entry = _adoption_entry(case, adopted, "makespan_hours")
    assert entry["scope"]["batch_count"] == entry["scope"]["operation_count"] == 1
    makespan = entry["metrics"]["makespan_hours"]
    assert (makespan["value"], makespan["total_count"]) == (0.6667, 1)
    assert (makespan["scope"], makespan["member_unit"]) == ("full_candidate", "record")


def test_materials_of_a_batch_rebuilt_under_the_same_number_stay_out_of_the_trial_conditions(trial_case):
    """旧候选含 B1、B2，B1 有一条物料需求。B2 之后经公开批量删除删掉，再以同一批次号重建并登记物料需求：从旧候选建稿
    并保存后，试调的物料条件只有 B1 那一条；重建的新 B2 按它自己的永久编号，不归到这份方案的批次上。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    _require_material(case, "B1", case.op_id)
    old = _candidate(case, "rebuilt-material", "B1", "B2")
    delete_batch(case.conn, "B2")
    case.batch("B2")
    rebuilt = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    _require_material(case, "B2", rebuilt)

    saved = _save(case, create(case, {"base": {"candidate_ref": old}}, key="member-scope-rebuilt-create"), "rebuilt")
    materials = _condition_entities(_packet(case, saved), "materials_outsource", "material_ref")
    assert len(materials) == 1, materials
    assert next(iter(materials)).startswith(case.ref("batch", "B1") + ":material:")


def test_deleting_the_unscheduled_batch_leaves_no_base_gap_and_never_blocks_the_healthy_batch(trial_case):
    """候选选了 B1、B2，B2 缺设备按 exclude 没排上：从它建稿只报 B2 没被基础方案覆盖（带批次号），只挡 B2 的交付，健康
    的 B1 照常；B2 删除后再从同一候选建稿，B2 已在建稿前退出本次试调，基础方案不再有缺口，B1 的核对与交付都不受影响。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id=None, operator_id=None)
    case.conn.commit()
    run = _run(case, "unscheduled-gap", "B1", "B2", missing_resource_policy="exclude")
    assert run is not None and run["state"] == "partial", run
    intent = {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}

    gap = create(case, intent, key="member-scope-gap-create")
    assert [item["batch_id"] for item in gap["validation"]["issues"] if item["code"] == "trial_base_incomplete"] == ["B2"]
    deliveries = {row["batch_id"]: row for row in gap["impacts"]}
    assert "trial_constraints_blocked" in deliveries["B2"]["after"]["issues"]
    assert "trial_constraints_blocked" not in deliveries["B1"]["after"]["issues"]

    delete_batch(case.conn, "B2")
    draft = create(case, intent, key="member-scope-gap-recreate")
    assert draft["validation"]["issues"] == [], draft["validation"]
    b1, = draft["tasks"]
    assert b1["edit_context"] == {"can_change": True, "blocked_reasons": [], "pause_constraint": None}
    deliveries = {row["batch_id"]: row for row in draft["impacts"]}
    assert "trial_constraints_blocked" not in deliveries["B1"]["after"]["issues"]
    assert deliveries["B1"]["new_finish_at"] is not None


def test_official_draft_drops_slot_types_of_a_retired_batch_whose_own_work_type_was_deleted(trial_case):
    """v1 排了 B1 与只用磨削（T9）的 B3。之后把未开工的 B3 撤出并删除，磨削随之没有工序用、也删除。从 v1
    建稿成功：新槽位工种只给建稿时仍在用的工序，退役的 B3 只读列出、说明已删除或被替换，B1 照常可调。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T9','Grinding')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M3','T9')")
    case.batch("B3")
    case.operation("B3", op_type_id="T9", op_type_name="Grinding", machine_id="M3", operator_id="O3")
    case.conn.commit()
    v1 = _adopt_candidate(case, "retired-type-v1", _candidate(case, "retired-type", "B1", "B3"))
    withdraw_batch(case.conn, "B3")
    delete_batch(case.conn, "B3")
    case.conn.execute("DELETE FROM MachineOpTypes WHERE op_type_id='T9'")
    case.conn.execute("DELETE FROM OpTypes WHERE op_type_id='T9'")
    case.conn.commit()

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="member-scope-retired-type-create")
    tasks = {task["batch_id"]: task for task in draft["tasks"]}
    assert set(tasks) == {"B1", "B3"}
    assert _readonly_codes(tasks["B3"])[0] == "operation_identity_changed"
    assert tasks["B1"]["edit_context"] == {"can_change": True, "blocked_reasons": [], "pause_constraint": None}
    assert draft["validation"]["issues"] == [], draft["validation"]


def test_candidate_and_official_drafts_share_one_due_date_yardstick(trial_case):
    """候选与正式计划两种来源的试调用同一把交期标尺。v1 排 B1、B2（交期都是 09-25）；B2 改到 09-27 后 v2 再排 B1、B2，
    之后在 v2 撤出 B2，B1、B2 的交期又分别改成 09-30、10-08。从 v1 采用的候选和 v1 本身建稿，草稿与重读里：参与本次试调
    的 B1 任务、交付对比的前后两侧都按建稿时的 09-30；建稿前已撤出、不参与的 B2 按来源冻结的批次头，候选是它运行归档的
    09-25，v1 是它自己那一版批次头的 09-25，不串到 v2 的 09-27，也不读现场的 10-08。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    candidate_ref = _candidate(case, "due-v1", "B1", "B2")
    v1 = _adopt_candidate(case, "due-v1", candidate_ref)
    batch_command(case, "B2", due_date="2026-09-27")
    _adopt_candidate(case, "due-v2", _candidate(case, "due-v2", "B1", "B2"))
    withdraw_batch(case.conn, "B2")
    case.conn.commit()
    batch_command(case, "B1", due_date="2026-09-30")
    batch_command(case, "B2", due_date="2026-10-08")

    for base, key in (({"candidate_ref": candidate_ref}, "candidate"), ({"plan_ref": v1["plan_ref"]}, "official")):
        draft = create(case, {"base": base}, key="member-scope-due-" + key)
        tasks = {task["batch_id"]: task for task in draft["tasks"]}
        deliveries = {row["batch_id"]: row for row in draft["impacts"]}
        for batch_id, due in (("B1", "2026-09-30"), ("B2", "2026-09-25")):
            delivery = deliveries[batch_id]
            assert tasks[batch_id]["due_date"] == due, (key, batch_id)
            if batch_id == "B1":
                assert delivery["due_date"] == delivery["before"]["due_date"] == delivery["after"]["due_date"] == due
                assert tasks["B1"]["operation_effort"]["counted_in_after"] is True
                assert tasks["B1"]["operation_effort"]["frozen_reason"] is None
            else:
                assert delivery["due_date"] == delivery["before"]["due_date"] == due and delivery["after"] is None
                assert tasks["B2"]["operation_effort"]["counted_in_after"] is False
                assert tasks["B2"]["operation_effort"]["frozen_reason"] == {
                    "code": "batch_withdrawn",
                    "message": "所在批次已撤出，当前侧显示建草稿时冻结记录，不计入当前汇总。",
                }
        assert _readonly_codes(tasks["B2"]) == ["batch_withdrawn"]


def test_saved_scenario_reopens_with_the_effective_members_its_save_checked(trial_case):
    """候选含 B1（M1 上 3 小时）与 B2（M2 上 0.75 小时）；建稿后 B1 的工序才经公开同步替换，建稿时它参与本次试调、之后身份
    变了。保存时 B1 只读、说明已删除或被替换，不占资源、不计当前工时；重开已保存方案与保存时同一范围。"""
    case = trial_case
    _template_route(case)
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    created = create(case, {"base": {"candidate_ref": _candidate(case, "effective", "B1", "B2")}},
                     key="member-scope-effective-create")
    b1_op_ref = next(task["operation_ref"] for task in created["tasks"] if task["batch_id"] == "B1")
    sync_operations(case, "B1", "member-scope-sync-02")
    saved = _save(case, read_draft(case.conn, created["draft_ref"]), "effective")

    m1 = ("machine", case.ref("machine", "M1"))
    tasks = {task["batch_id"]: task for task in saved["tasks"]}
    assert _readonly_codes(tasks["B1"]) == ["operation_identity_changed", "scenario_readonly"]
    assert _readonly_codes(tasks["B2"]) == ["scenario_readonly"]
    assert tasks["B1"]["operation_effort"]["counted_in_after"] is False
    assert tasks["B1"]["operation_effort"]["frozen_reason"] == {
        "code": "operation_identity_changed",
        "message": "工序已删除或被替换，当前侧显示建草稿时冻结记录，不计入当前汇总。",
    }
    assert tasks["B2"]["operation_effort"]["counted_in_after"] is True
    assert tasks["B2"]["operation_effort"]["frozen_reason"] is None
    resources = {(row["resource_type"], row["resource_ref"]): row for row in saved["capacity"]["resources"]}
    assert resources[m1]["arranged_hours"] == 0
    coverage = saved["comparison"]["preparation_common"]["coverage"]
    assert all(b1_op_ref not in refs for refs in coverage["after"].values())
    assert any(b1_op_ref in refs for refs in coverage["before"].values())


def _merged_external_batch(case):
    """零件 P_EXT 的第 10、20 道是同一合并外协组（整组 2 天），经模板复制成批次 EXT；返回两道工序编号。"""
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT','External Part','yes');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)
        VALUES ('G1','P_EXT',10,20,'merged',172800000000,'S1');
    """)
    for seq in (10, 20):
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,"
                     "ext_group_id) VALUES ('P_EXT',?,'EXT','External','external','S1',86400000000,'G1')", (seq,))
    conn.commit()
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
                     "VALUES ('EXT','P_EXT',1,'2026-09-25','yes')")
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["part_no"] == "P_EXT" and row["status"] == "active"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P_EXT"}
        writer.copy_prepared_templates([TemplateCopyTarget("EXT", writer.prepare_templates(rows, facts=facts, groups=groups))])
    return [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='EXT' ORDER BY seq")]


def test_saved_frozen_members_are_hold_window_arrangements_not_group_derived_members(trial_case):
    """正式计划 v1 排了合并外协组两道与 B1；组第 1 道已报完工，09-11 起开 3 天不重排时段排出候选：B1 按时段原样保留
    （hold_window），组第 2 道按整组实际周期推出（group_derived），两者都是冻结种子。从这份候选建稿：B1 不再被窗口硬锁
    （可编辑），组第 2 道因合并外协组已有实绩不能改（execution_protected）；未改动 B1 直接保存并正式采用后，保存记下的
    不重排时段成员只有 B1，历史条件里的时段成员也只有 B1。"""
    case = trial_case
    first, second = _merged_external_batch(case)
    publish_official_plan(case.conn, 1, [
        {"op_id": first, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T00:00:00", "end_time": "2026-09-11T00:00:00"},
        {"op_id": second, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T00:00:00", "end_time": "2026-09-11T00:00:00"},
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-11T08:00:00", "end_time": "2026-09-11T11:00:00"},
    ])
    case.conn.commit()
    reported = case.command("create", case.task(1, first), case.external_values(
        1, actual_start="2026-09-08T00:00:00", actual_end="2026-09-10T00:00:00"))
    assert reported["result"] == "committed", reported
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    candidate_ref = _candidate(case, "frozen-members", "B1", "EXT", start_date="2026-09-11")
    retention = {task["op_id"]: task["retention_reason"] for task in CandidateStore(case.conn).tasks(candidate_ref)}
    assert (retention[case.op_id], retention[second]) == ("hold_window", "group_derived")

    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key="member-scope-frozen-create")
    b1_ref, second_ref = _operation_ref(case, case.op_id), _operation_ref(case, second)
    tasks = {task["operation_ref"]: task for task in draft["tasks"]}
    assert tasks[b1_ref]["edit_context"] == {"can_change": True, "blocked_reasons": [], "pause_constraint": None}
    assert _readonly_codes(tasks[second_ref]) == ["execution_protected"]
    saved = _save(case, draft, "frozen")
    _adopt_scenario(case, saved, "frozen")
    packet = _packet(case, saved)
    assert packet.saved["frozen_operation_refs"] == [b1_ref]
    assert _condition_entities(packet, "freeze", "frozen_member") == {b1_ref}
    source = ConditionSource(packet)
    known, path, origin, _reason = production_conditions(source)[0].families["frozen_members"]
    assert known is True and source.source(path, origin)["path"] == "saved.frozen_operation_refs"


def _delivery_counts(data):
    """草稿或方案交付对比的当前侧汇总（分母、交期评估数、逾期数）、对比里的全部批次（含只作背景的）与原安排侧分母。"""
    compared = data["comparison"]
    summary = compared["delivery_summary"]
    return (summary["batch_count"], summary["due_evaluation_count"], summary["overdue_count"], compared["late_count"],
            sorted(row["batch_id"] for row in data["impacts"]), compared["before_delivery_summary"]["batch_count"])


def _overdue_b1_candidate(case, key):
    """旧候选：B1 交期 09-08、排在 09-09，逾期；B2 在 M2 上、交期 09-25，按期。B1 的工艺模板已确认，之后可经公开同步替换。"""
    _template_route(case)
    batch_command(case, "B1", due_date="2026-09-08")
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    return _candidate(case, key, "B1", "B2")


def test_overdue_batch_replaced_before_the_draft_counts_on_no_current_delivery_total(trial_case):
    """旧候选的 B1 逾期、B2 按期；之后经公开同步替换 B1 的工序，再从旧候选建稿：B1 已在建稿前退出本次试调，只作交付
    对比的背景行。草稿、保存与重开方案的当前侧交付汇总只算参与的 B2（分母 1、逾期 0），原安排侧仍是来源的两批；正式
    采用后公开历史的逾期与延误指标也只算 B2。"""
    case = trial_case
    old = _overdue_b1_candidate(case, "overdue-exited")
    sync_operations(case, "B1", "member-scope-sync-03")

    draft = create(case, {"base": {"candidate_ref": old}}, key="member-scope-overdue-exited-create")
    saved = _save(case, draft, "overdue-exited")
    for data in (draft, saved):
        assert _delivery_counts(data) == (1, 1, 0, 0, ["B1", "B2"], 2)
        assert next(row for row in data["impacts"] if row["batch_id"] == "B1")["after"] is None
    entry = _adoption_entry(case, _adopt_scenario(case, saved, "overdue-exited"), "overdue_count",
                            "total_tardiness_hours")
    overdue, tardiness = entry["metrics"]["overdue_count"], entry["metrics"]["total_tardiness_hours"]
    assert (overdue["value"], overdue["total_count"], overdue["state"]) == (0, 1, "complete")
    assert (tardiness["value"], tardiness["total_count"]) == (0, 1)


def test_overdue_batch_replaced_after_the_draft_leaves_the_saved_current_delivery(trial_case):
    """同样的旧候选建稿时 B1 仍参与，当前侧交付汇总两批、逾期 1；之后才经公开同步替换 B1 的工序。重读草稿、保存与重开
    方案时 B1 已不是这次核对的有效成员：当前侧只算 B2（分母 1、逾期 0），交付对比仍列出两批。"""
    case = trial_case
    old = _overdue_b1_candidate(case, "overdue-replaced")
    draft = create(case, {"base": {"candidate_ref": old}}, key="member-scope-overdue-replaced-create")
    assert _delivery_counts(draft) == (2, 2, 1, 1, ["B1", "B2"], 2)
    sync_operations(case, "B1", "member-scope-sync-04")

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = _save(case, reread, "overdue-replaced")
    for data in (reread, saved):
        assert _delivery_counts(data) == (1, 1, 0, 0, ["B1", "B2"], 2)


def _replaced_middle_b1(case, key):
    """B1 三道各 1 小时的工序（1 件），先排进候选并经候选采用成正式版 v1；之后撤出 B1、按模板改第 2 道工时并同步替换它，
    再只采用 B2：从这份候选或 v1 建稿，B1 的三道工序都有排程行，第 2 道那一行已退出（工序身份已变）。返回
    ``(候选, v1, 第 2 道永久编号, 第 3 道永久编号)``。"""
    batch_command(case, "B1", quantity=1)
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op3 = case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    for seq in (1, 2, 3):
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('P1',?,'T1','Turning','internal',0,3600000000)", (seq,),
        )
    case.batch("B2", quantity=1)
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    op2_ref, op3_ref = _operation_ref(case, op2), _operation_ref(case, op3)
    cand_ref = _candidate(case, key, "B1")
    v1 = _adopt_candidate(case, key, cand_ref)
    withdraw_batch(case.conn, "B1")
    revise_template_hours(case.conn, key + "-rev-01", {2: {"unit_hours": 0.5}})
    sync_operations(case, "B1", key + "-sync-01")
    _adopt_candidate(case, key + "-v2", _candidate(case, key + "-v2", "B2"))
    return cand_ref, v1, op2_ref, op3_ref


def test_replaced_middle_predecessor_reports_predecessor_inactive_and_keeps_ancestor_bound(trial_case):
    """R6-A4 双来源回归（候选 + 正式版）：中间第 2 道经模板同步替换后建稿、编辑第 3 道、再 GET、保存并重开，第 3 道报
    predecessor_inactive（related_task_ref 指向草稿内旧第 2 道卡片，不报 predecessor_missing），saved_effective_members
    保留第 3 道为有效成员，同时第 1 道的真实完工下界仍穿透保护第 3 道。R12-A2：B1 当前交付以三道来源成员为分母，冻结退出的
    第 2 道计 1 道普通未排，已排只算仍有效的两道（op_total=2）。"""
    case = trial_case
    cand_ref, v1, op2_ref, op3_ref = _replaced_middle_b1(case, "pred-inactive")

    for base, tag in (({"candidate_ref": cand_ref}, "cand"), ({"plan_ref": v1["plan_ref"]}, "off")):
        draft = create(case, {"base": base}, key=f"pred-inactive-create-{tag}")
        by_seq = lambda d: {t["sequence"]: t for t in d["tasks"] if t["batch_id"] == "B1"}
        tasks = by_seq(draft)
        assert _readonly_codes(tasks[2])[0] == "operation_identity_changed"
        assert tasks[3]["edit_context"]["can_change"] is True
        init_inact = [i for i in draft["validation"]["issues"] if i["code"] == "predecessor_inactive"]
        assert [(i["task_ref"], i["related_task_ref"]) for i in init_inact] == [(tasks[3]["task_ref"], tasks[2]["task_ref"])]
        assert not any(i["code"] == "predecessor_missing" for i in draft["validation"]["issues"])

        idx3 = next(i for i, t in enumerate(draft["tasks"]) if t["sequence"] == 3)
        edited = changed(
            case, draft, task=idx3, start="2026-09-09T08:30:00", machine="M3", operator="O3",
            key=f"pred-inactive-edit-{tag}",
        )
        reread = read_draft(case.conn, draft["draft_ref"])
        saved = _save(case, reread, f"pred-inactive-{tag}")

        for view in (edited, reread, saved):
            vt = by_seq(view)
            issues = view["validation"]["issues"]
            inact = [i for i in issues if i["code"] == "predecessor_inactive"]
            prec = [i for i in issues if i["code"] == "precedence_violation"]
            assert [(i["task_ref"], i["related_task_ref"]) for i in inact] == [(vt[3]["task_ref"], vt[2]["task_ref"])]
            assert not any(i["code"] == "predecessor_missing" for i in issues)
            assert [(i["task_ref"], i["related_task_ref"]) for i in prec] == [(vt[3]["task_ref"], vt[1]["task_ref"])]
            b1 = next(row for row in view["impacts"] if row["batch_id"] == "B1")
            assert (b1["op_total"], b1["after"]["operation_count"], b1["after"]["scheduled_operation_count"],
                    b1["after"]["ordinary_unscheduled_operation_count"]) == (2, 3, 2, 1), b1

        scenario = load_verified_scenario(case.conn, saved["scenario_ref"])
        _rows, active_refs, effective_refs = saved_effective_members(scenario.saved, scenario.rows, scenario.origin)
        assert op3_ref in active_refs and op3_ref in effective_refs and op2_ref not in effective_refs


def test_cascade_over_a_batch_whose_every_member_has_a_row_builds_no_source_graph(trial_case, monkeypatch):
    """B-02：B1 三道工序都有排程行、第 2 道那一行已退出（工序身份已变）且没有无槽工序。勾选顺延把第 1 道拖到 10:30，
    批次前后关系直接取三行（含已退出那行）建稿时记下的前序，不按来源全批重建前序图（0 次 ``source_predecessors``）；
    第 3 道照常穿过已退出的第 2 道被推到第 1 道新完工 11:30 之后。"""
    from core.services.workbench.trial import topology as trial_topology
    from core.services.workbench.trial import validation as trial_validation

    case = trial_case
    _cand_ref, v1, _op2_ref, op3_ref = _replaced_middle_b1(case, "cascade-rows")
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="cascade-rows-create")
    b1 = {task["sequence"]: task for task in draft["tasks"] if task["batch_id"] == "B1"}
    assert b1[3]["operation_ref"] == op3_ref and b1[3]["start"] < "2026-09-09T11:30:00", b1[3]

    graph_builds = []
    build_graph = trial_topology.source_predecessors

    def counting(origin):
        graph_builds.append(origin)
        return build_graph(origin)

    monkeypatch.setattr(trial_topology, "source_predecessors", counting)
    monkeypatch.setattr(trial_validation, "source_predecessors", counting)
    trial = service(case.conn)
    outcome = trial.change(draft["draft_ref"], {
        "task_ref": b1[1]["task_ref"], "machine_ref": b1[1]["machine_ref"], "operator_ref": b1[1]["operator_ref"],
        "start": "2026-09-09T10:30:00", "cascade_downstream": True,
    }, draft["write_context"]["write_token"], "cascade-rows-change")
    assert outcome["ok"] is True, outcome
    pushed = {task["sequence"]: task for task in read_draft(case.conn, draft["draft_ref"])["tasks"] if task["batch_id"] == "B1"}
    assert (pushed[1]["start"], pushed[1]["end"]) == ("2026-09-09T10:30:00", "2026-09-09T11:30:00"), pushed[1]
    assert pushed[3]["start"] == "2026-09-09T11:30:00", pushed[3]
    assert graph_builds == []
