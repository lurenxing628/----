"""从正式版建试调只读这一版自己的归档（铁律①），试调核对与采用只认当前在用底盘（铁律②）。

正式版 v1 排了 B1（未开工）与 B2，B3 整批待料。之后 B1 从 v1 撤出、撤出后删除，或删除后以同一批号重建（新永久编号、
新交期）：从 v1 建稿时 B1 的原安排、交期与永久编号都按 v1 原样只读列出，不串到新 B1，也不参与本次试调（不能改、不占资源、
不报核对问题）；B3 照常按 v1 记下的待料列出；B2 照常能改，保存、核对与正式采用都正常，新正式版只写 B2，不复活 B1。
建稿时 B1 仍在用、建稿后才撤出的，旧方案的采用按现场已变拦下。

撤出、删除与重建都走公开批次命令：在当前正式计划里的批次要先撤出才能删除。
"""

from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import batch_route_client, delete_batch, post, withdraw_batch
from tests.workbench.process_commands_support import source_input
from tests.workbench.resource_entity_support import WRITE_NOW, run_resource
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
from tests.workbench.trial_adoption_support import external_operation
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import (
    changed,
    create,
    process_command,
    read_draft,
    read_scenario,
    service,
    settle_part_template,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case

V1_DUE = "2026-09-25"
REBUILT_DUE = "2026-10-30"
DEFERRED_MESSAGE = "这道工序在基础方案中因待料暂缓安排。"
EXIT_CODES = {"deleted": "operation_identity_changed", "rebuilt": "operation_identity_changed",
              "withdrawn": "batch_withdrawn"}


def _operation_ref(case, op_id):
    return case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                             (str(op_id),)).fetchone()[0]


def _candidate(case, key, *batch_ids, **settings):
    accepted = case.accept(key="archive-trial-run-" + key, settings=case.settings(*batch_ids, **settings))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    return run["candidates"][0]["candidate_ref"]


def _adopt_candidate(case, key, candidate_ref):
    adopter = candidate_adoption_service(case.conn)
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    outcome = adopter.adopt(candidate_ref, checked["write_context"]["write_token"], "archive-trial-adopt-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def _publish_v1(case):
    """v1 按阶段齐套排产：B1、B2 排进计划，B3 那道工序缺钢材、整批待料。返回 v1、它采用的候选与 B2、B3 的工序编号。"""
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.batch("B3")
    waiting = case.operation("B3", machine_id="M3", operator_id="O3")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    b3_ref = case.ref("batch", "B3")
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b3_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b3_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 3, "available_quantity": 0,
                                          "operation_ref": _operation_ref(case, waiting), "arrivals": []}]}))
    candidate_ref = _candidate(case, "v1", "B1", "B2", "B3", material_strategy="stage")
    return _adopt_candidate(case, "v1", candidate_ref), candidate_ref, b2, waiting


def _remove_b1(case, mode):
    """经公开批次命令把未开工的 B1 移出当前正式版：``withdrawn`` 只撤出；``deleted`` 撤出后删除（工序与身份随之失效）；
    ``rebuilt`` 删除后再以同一批号重建一批新交期的 B1。"""
    withdraw_batch(case.conn, "B1")
    if mode != "withdrawn":
        delete_batch(case.conn, "B1")
    if mode == "rebuilt":
        case.batch("B1", due_date=REBUILT_DUE)
        case.operation("B1")
    case.conn.commit()


def _task_index(draft, batch_id):
    return next(index for index, task in enumerate(draft["tasks"]) if task["batch_id"] == batch_id)


def _save(case, draft, key):
    return written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Retired B1 " + key},
                                   draft["write_context"]["write_token"], "archive-trial-save-" + key))


def _adopt_scenario(case, saved, key):
    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "archive-trial-adopt-scenario-" + key, INTENT)
    assert adopted["result"] == "committed", adopted
    return adopted["data"]["official_plan"]["version"]


def _published(case, version):
    """一版正式计划写下的排程行（工序与开始时间）、待料工序的永久编号与版本批头。"""
    rows = [tuple(row) for row in case.conn.execute(
        "SELECT op_id,start_time FROM Schedule WHERE version=? ORDER BY id", (version,))]
    deferred = [row[0] for row in case.conn.execute(
        "SELECT operation_ref FROM ScheduleDeferredOperations WHERE version=?", (version,))]
    batches = sorted(row[0] for row in case.conn.execute(
        "SELECT batch_id FROM ScheduleVersionBatches WHERE version=?", (version,)))
    return rows, deferred, batches


@pytest.mark.parametrize("mode", ["deleted", "rebuilt", "withdrawn"])
def test_trial_from_published_version_keeps_a_batch_retired_before_the_draft_as_background(trial_case, mode):
    """先删除、重建或撤出 B1，再从 v1 建稿：B1 只读列出、不参与本次试调，调整 B2 后保存、核对、正式采用都成功，
    新正式版只写 B2 与 B3 的待料，不复活 B1。"""
    case = trial_case
    v1, _candidate_ref, b2, waiting = _publish_v1(case)
    b1_ref, b2_ref, b3_ref = (case.ref("batch", code) for code in ("B1", "B2", "B3"))
    (b1_op_ref, b1_start, b1_end), = case.conn.execute(
        "SELECT operation_ref,start_time,end_time FROM Schedule WHERE version=? AND batch_id='B1'", (v1["version"],))
    _remove_b1(case, mode)

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="archive-trial-create-" + mode)
    tasks = {task["batch_id"]: task for task in draft["tasks"]}
    assert set(tasks) == {"B1", "B2"}
    b1 = tasks["B1"]
    # B1 按 v1 的原样只读：原安排、永久编号与发布时的交期，不串到重建的新 B1；它不参与本次试调，
    # 只说明为什么不能改，不报核对问题。
    assert (b1["batch_ref"], b1["operation_ref"]) == (b1_ref, b1_op_ref)
    assert (b1["original"]["start"], b1["original"]["end"]) == (b1_start, b1_end)
    assert b1["due_date"] == V1_DUE
    assert b1["edit_context"]["can_change"] is False
    assert b1["edit_context"]["blocked_reasons"][0]["code"] == EXIT_CODES[mode]
    assert tasks["B2"]["edit_context"] == {"can_change": True, "blocked_reasons": [], "pause_constraint": None}
    assert draft["validation"]["issues"] == [], draft["validation"]
    deliveries = {row["batch_ref"]: row for row in draft["impacts"]}
    assert set(deliveries) == {b1_ref, b2_ref, b3_ref}
    assert deliveries[b1_ref]["due_date"] == V1_DUE
    assert deliveries[b3_ref]["after"]["completion_state"] == "deferred"
    # B3 的待料按 v1 自己记下的待料工序列出。
    pending, = draft["unplanned_operations"]
    assert (pending["operation_ref"], pending["reason"]["message"]) == (_operation_ref(case, waiting), DEFERRED_MESSAGE)
    if mode == "rebuilt":
        assert case.ref("batch", "B1") != b1_ref

    movable = _task_index(draft, "B2")
    moved = changed(case, draft, task=movable, start="2026-09-09T13:00:00", machine="M2", operator="O2",
                    key="archive-trial-change-" + mode)
    moved_b2 = moved["tasks"][movable]
    assert moved_b2["operation_ref"] == _operation_ref(case, b2) and moved_b2["start"] == "2026-09-09T13:00:00"
    assert moved["validation"]["issues"] == [], moved["validation"]
    version = _adopt_scenario(case, _save(case, moved, mode), mode)
    assert version == v1["version"] + 1
    assert _published(case, version) == ([(b2, "2026-09-09T13:00:00")], [_operation_ref(case, waiting)], ["B2", "B3"])


def test_old_candidate_drafted_after_its_batch_was_withdrawn_adopts_the_rest(trial_case):
    """先撤出后建稿也适用于候选来源：v1 采用的候选排过 B1，B1 在 v1 撤出后再从这个候选建稿，B1 同样只读、不参与，
    调整 B2 后可正式采用，新正式版不复活 B1。"""
    case = trial_case
    v1, candidate_ref, b2, waiting = _publish_v1(case)
    _remove_b1(case, "withdrawn")
    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key="archive-trial-create-candidate")
    tasks = {task["batch_id"]: task for task in draft["tasks"]}
    assert [reason["code"] for reason in tasks["B1"]["edit_context"]["blocked_reasons"]] == ["batch_withdrawn"]
    assert draft["validation"]["issues"] == [], draft["validation"]
    moved = changed(case, draft, task=_task_index(draft, "B2"), start="2026-09-09T13:00:00", machine="M2", operator="O2",
                    key="archive-trial-change-candidate")
    version = _adopt_scenario(case, _save(case, moved, "candidate"), "candidate")
    assert _published(case, version) == ([(b2, "2026-09-09T13:00:00")], [_operation_ref(case, waiting)], ["B2", "B3"])


def test_withdrawal_after_the_draft_blocks_adopting_the_old_scenario(trial_case):
    """先建稿后撤出：建稿时 B1 仍在用、参与本次试调并占着资源；方案保存后 B1 才在 v1 撤出，旧方案的采用按现场已变
    拦下，正式计划不变。"""
    case = trial_case
    v1, _candidate_ref, _b2, _waiting = _publish_v1(case)
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="late-withdraw-create")
    tasks = {task["batch_id"]: task for task in draft["tasks"]}
    assert tasks["B1"]["edit_context"] == {"can_change": True, "blocked_reasons": [], "pause_constraint": None}
    moved = changed(case, draft, task=_task_index(draft, "B2"), start="2026-09-09T13:00:00", machine="M2", operator="O2",
                    key="late-withdraw-change")
    saved = _save(case, moved, "late-withdraw")
    created = {row["batch_id"]: row for row in moved["impacts"]}
    assert created["B1"]["after"]["risk"] == created["B2"]["after"]["risk"] == "on_time"
    _remove_b1(case, "withdrawn")
    # 撤出后读回草稿：当前侧不再替撤出的 B1 担保完工，标为待核；对比基准的 B1 与健康的 B2 照旧按期。
    reread = {row["batch_id"]: row for row in read_draft(case.conn, draft["draft_ref"])["impacts"]}
    assert reread["B1"]["after"]["completion_state"] == "unknown" and "trial_constraints_blocked" in reread["B1"]["after"]["issues"]
    assert reread["B1"]["new_finish_at"] is None and reread["B1"]["after"]["partial_planned_finish"] is None
    assert reread["B1"]["before"]["risk"] == "on_time" and reread["B1"]["old_finish_at"] == created["B1"]["old_finish_at"]
    assert reread["B2"]["after"]["risk"] == "on_time" and reread["B2"]["new_finish_at"] == created["B2"]["new_finish_at"]
    checked = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert [item["code"] for item in checked["validation"]["issues"]] == ["snapshot_stale"]
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleVersionBatches").fetchone()[0] == v1["version"]


def test_trial_original_side_keeps_the_supplier_its_official_version_froze(trial_case):
    """正式版 v1 冻结 B1 外协工序的供应商 S1；之后 B1 撤出，再经公开命令把这道工序改派给 S2。从 v1 建稿、保存方案、
    重开方案、由方案派生新草稿，四处这道外协任务的当前侧都是 S2，原安排都是 v1 冻结的 S1。"""
    case = trial_case
    ext_op = external_operation(case)
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S2','Second supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S2','EXT')")
    case.conn.commit()
    v1 = _adopt_candidate(case, "supplier", _candidate(case, "supplier", "B1"))
    s1, s2, ext_ref = case.ref("supplier", "S1"), case.ref("supplier", "S2"), _operation_ref(case, ext_op)
    assert tuple(case.conn.execute("SELECT supplier_ref,supplier_label FROM Schedule WHERE version=? AND operation_ref=?",
                                   (v1["version"], ext_ref)).fetchone()) == (s1, "Supplier")
    withdraw_batch(case.conn, "B1")
    response = post(batch_route_client(case.conn), "operation_update",
                    {"operation_ref": ext_ref, "fields": {"supplier_ref": s2}},
                    key="trial-supplier-reassign-01", ref=case.ref("batch", "B1"))
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="trial-supplier-create-01")
    saved = _save(case, draft, "supplier")
    derived = create(case, scenario_ref=saved["scenario_ref"], key="trial-supplier-derive-01")
    reopened = read_scenario(case.conn, saved["scenario_ref"])
    for label, view in (("draft", draft), ("saved", saved), ("reopened", reopened), ("derived", derived)):
        task = next(task for task in view["tasks"] if task["operation_ref"] == ext_ref)
        assert (task["supplier_ref"], task["supplier_label"]) == (s2, "Second supplier"), (label, task)
        assert (task["original"]["supplier_ref"], task["original"]["supplier_label"]) == (s1, "Supplier"), (label, task)


REBUILT_SUPPLIER = "Rebuilt supplier"


def _create_supplier(conn, code, *, key):
    """经供应商的公开新增命令（``supplier.create`` 同一条准备与写入）新建一家能做外协工种 EXT 的供应商，返回它的永久编号。"""
    reader = WorkbenchResourceQueryService(conn, "supplier")
    op_type_ref = WorkbenchIdentityRepository(conn).active_map("op_type", ["EXT"])["EXT"].ref
    normalized = reader.domain.normalize_input("create", {
        "business_code": code, "label": REBUILT_SUPPLIER, "fields": {"default_days": 2},
        "relationships": {"op_type_refs": [op_type_ref]},
    })
    outcome = WorkbenchCommandService(conn).execute(
        request_key=key, action="supplier.create", context_ref="supplier.collection", normalized_input=normalized,
        admit_ticket=lambda: None,
        guard=lambda _ticket: reader.domain.prepare(
            "create", normalized, None, reader.preparation_for("create", normalized, ref=None)),
        mutate=lambda change: reader.domain.apply_prepared(change, now=WRITE_NOW),
    )
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["entity_ref"]


def rebuild_supplier_under_its_code(case, op_ids, *, key):
    """经公开命令把外协工序 ``op_ids``（各自所在批次都不在当前正式计划里）与零件 P1 的外协工艺（已结算确认章，
    ``settle_part_template``）都从 S1 改派给 S2、解除 P1 的外协段，删掉已无引用的旧 S1，再以同一编号 S1 新建一家能做这道外协的供应商（新永久编号、新名称），把这些外协工序
    改派回新 S1：业务编号没变，永久身份已换。返回新 S1 的永久编号。"""
    conn = case.conn
    targets = [
        (_operation_ref(case, op_id),
         case.ref("batch", conn.execute("SELECT batch_id FROM BatchOperations WHERE id=?", (op_id,)).fetchone()[0]))
        for op_id in op_ids
    ]

    def reassign(supplier_ref, step):
        for index, (op_ref, batch_ref) in enumerate(targets):
            response = post(batch_route_client(conn), "operation_update",
                            {"operation_ref": op_ref, "fields": {"supplier_ref": supplier_ref}},
                            key=f"{key}-{step}-{index:02d}", ref=batch_ref)
            assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()

    reassign(case.ref("supplier", "S2"), "away")
    source = source_input(conn, "P1")
    for operation in source["operations"]:
        if operation["source"] == "external":
            operation["supplier_ref"] = case.ref("supplier", "S2")
    process_command(conn, "P1", "source_confirm", source, key + "-template")
    process_command(conn, "P1", "groups_confirm",
                    {"groups": [], "discard_group_refs": [case.ref("template_external_group", "EG")]}, key + "-groups")
    assert run_resource(conn, "supplier", "delete", {}, code="S1")["result"] == "committed"
    rebuilt = _create_supplier(conn, "S1", key=key + "-create")
    reassign(rebuilt, "back")
    return rebuilt


@pytest.mark.parametrize("branch", ["withdrawn", "historical"])
def test_trial_supplier_rebuilt_under_its_code_shows_the_new_supplier_beside_the_retired_original(trial_case, branch):
    """正式版 v1 排了 B1（含 S1 承接的外协工序）与 B2，冻结这道外协的供应商 S1。B1 撤出后经公开命令把它改派给 S2、删掉
    已无引用的旧 S1、以同一编号 S1 新建一家供应商并改派回新 S1。``withdrawn`` 直接从 v1 建稿（B1 已撤出、只读）；
    ``historical`` 先只排 B2 发布 v2，再从历史 v1 建稿（B1 不在 v2 的撤出名单，照常参与）。草稿、保存后重开的方案与由方案
    派生的新草稿里，这道外协任务的原安排都是退役的旧 S1（旧永久编号与旧名），当前侧都是新 S1（新永久编号与新名）；
    ``historical`` 从仍有参与资格的 v1 试调正式采用后，新正式版的这道排程行写入新 S1。"""
    case = trial_case
    ext_op = external_operation(case)
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S2','Second supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S2','EXT')")
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    settle_part_template(case.conn)
    v1 = _adopt_candidate(case, "rebuilt-v1-" + branch, _candidate(case, "rebuilt-v1-" + branch, "B1", "B2"))
    retired, ext_ref = case.ref("supplier", "S1"), _operation_ref(case, ext_op)
    withdraw_batch(case.conn, "B1")
    rebuilt = rebuild_supplier_under_its_code(case, [ext_op], key="rebuilt-supplier-" + branch)
    assert rebuilt != retired
    if branch == "historical":
        _adopt_candidate(case, "rebuilt-v2-" + branch, _candidate(case, "rebuilt-v2-" + branch, "B2"))

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="rebuilt-supplier-create-" + branch)
    saved = _save(case, draft, "rebuilt-" + branch)
    derived = create(case, scenario_ref=saved["scenario_ref"], key="rebuilt-supplier-derive-" + branch)
    for label, view in (("draft", draft), ("saved", saved), ("derived", derived)):
        task = next(task for task in view["tasks"] if task["operation_ref"] == ext_ref)
        assert (task["supplier_ref"], task["supplier_label"]) == (rebuilt, REBUILT_SUPPLIER), (label, task)
        assert (task["original"]["supplier_ref"], task["original"]["supplier_label"]) == (retired, "Supplier"), (label, task)
        withdrawn = "batch_withdrawn" in {reason["code"] for reason in task["edit_context"]["blocked_reasons"]}
        assert withdrawn is (branch == "withdrawn"), (label, task["edit_context"])
    if branch == "historical":
        version = _adopt_scenario(case, saved, "rebuilt-supplier")
        assert tuple(case.conn.execute("SELECT supplier_ref,supplier_label FROM Schedule WHERE version=? AND operation_ref=?",
                                       (version, ext_ref)).fetchone()) == (rebuilt, REBUILT_SUPPLIER)


def test_candidate_background_row_keeps_the_archived_name_of_a_machine_deleted_before_the_draft(trial_case):
    """候选排了 B1 与只在 M3/O3 上做的 B2。之后经公开命令删掉 B2、解除 O3 的设备授权并删掉已无引用的 M3，再从这个候选
    建稿：B2 只作只读背景（身份已失效），它的当前侧仍是候选排的 M3，名称取候选运行归档的，不因准入里已没有 M3 而留空。"""
    from core.services.workbench.resource.operator_machine_permissions import WorkbenchOperatorMachinePermissions

    case = trial_case
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M3", operator_id="O3")
    case.conn.commit()
    candidate_ref = _candidate(case, "deleted-machine", "B1", "B2")
    b2_ref, m3_ref = _operation_ref(case, b2), case.ref("machine", "M3")
    delete_batch(case.conn, "B2")
    permissions = WorkbenchOperatorMachinePermissions(case.conn)
    revoked = permissions.preview(case.ref("operator", "O3"), [])
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        permissions.confirm(revoked)
    assert run_resource(case.conn, "machine", "delete", {}, code="M3")["result"] == "committed"

    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key="deleted-machine-create")
    task = next(task for task in draft["tasks"] if task["operation_ref"] == b2_ref)
    assert task["edit_context"]["blocked_reasons"][0]["code"] == "operation_identity_changed"
    assert (task["machine_ref"], task["machine_label"]) == (m3_ref, "Lathe 3"), task
    assert (task["operator_ref"], task["operator_label"]) == (case.ref("operator", "O3"), "Operator 3"), task


@pytest.mark.parametrize("mode", ["deleted", "withdrawn"])
def test_batch_retired_before_the_draft_frees_its_machine_operator_and_time(trial_case, mode):
    """B1 建稿前已删除或撤出，不占试调资源：把 B2 调到 B1 在 v1 的原设备、原人员和原时段，不报设备或人员冲突，
    照常可采用。"""
    case = trial_case
    v1, _candidate_ref, b2, _waiting = _publish_v1(case)
    (machine, operator, start), = case.conn.execute(
        "SELECT machine_id,operator_id,start_time FROM Schedule WHERE version=? AND batch_id='B1'", (v1["version"],))
    _remove_b1(case, mode)
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="freed-slot-create-" + mode)
    moved = changed(case, draft, task=_task_index(draft, "B2"), start=start, machine=machine, operator=operator,
                    key="freed-slot-change-" + mode)
    assert moved["validation"]["issues"] == [], moved["validation"]
    version = _adopt_scenario(case, _save(case, moved, "freed-" + mode), "freed-" + mode)
    assert _published(case, version)[0] == [(b2, start)]


@pytest.mark.parametrize("mode", ["deleted", "rebuilt", "withdrawn"])
def test_trial_of_remaining_batch_checks_and_adopts_against_the_active_chassis(trial_case, mode):
    case = trial_case
    v1, _candidate_ref, b2, _waiting = _publish_v1(case)
    _remove_b1(case, mode)

    candidate_ref = _candidate(case, "b2-" + mode, "B2", material_strategy="stage")
    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key="chassis-trial-create-" + mode)
    assert [task["batch_id"] for task in draft["tasks"]] == ["B2"]
    assert draft["validation"]["issues"] == [], draft["validation"]
    moved = changed(case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2",
                    key="chassis-trial-change-" + mode)
    assert moved["validation"]["issues"] == [], moved["validation"]
    saved = service(case.conn).save(moved["draft_ref"], {"name": "Remaining B2"}, moved["write_context"]["write_token"],
                                    "chassis-trial-save-" + mode)["data"]
    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "chassis-trial-adopt-" + mode, INTENT)
    assert adopted["result"] == "committed", adopted
    version = adopted["data"]["official_plan"]["version"]
    assert version == v1["version"] + 1
    rows = case.conn.execute("SELECT op_id,start_time FROM Schedule WHERE version=?", (version,)).fetchall()
    assert [tuple(row) for row in rows] == [(b2, "2026-09-09T13:00:00")]


@pytest.mark.parametrize("mode", ["withdrawn_resized", "deleted"])
def test_a05_exited_official_cards_keep_published_quantity_across_internal_external_and_pieces(trial_case, mode):
    """A05：正式版原量 3 件（覆盖自制整批、外协整批与分件工序）→ 撤出后改为 6 件或删除批次再从旧版建稿；
    草稿 GET、普通保存与方案重开的只读任务卡 quantity 恒为发布原量（整批 3、分件 1），与来源交付账单一致。"""
    from tests.workbench.piece_adoption_support import split
    from tests.workbench.trial_adoption_support import external_operation
    from tests.workbench.trial_support import batch_command

    case = trial_case
    # B1：自制整批 seq=10 + 外协整批 seq=2（原量 3）；BP：分件批次原量 3（分件卡发布目标 1）；B2：留在场内。
    external_operation(case)
    case.batch("BP", quantity=3)
    bp_whole = case.operation("BP", seq=10, machine_id="M2", operator_id="O2", unit_us=HOUR_US // 4)
    bp_pieces = [
        case.operation("BP", seq=20, piece_id=piece, op_code=f"BP-{piece}", machine_id="M2", operator_id="O2", unit_us=HOUR_US // 4)
        for piece in ("item-A", "item-B", "item-C")
    ]
    case.batch("B2", quantity=3)
    case.operation("B2", machine_id="M3", operator_id="O3", unit_us=HOUR_US // 2)
    if mode == "deleted":
        # deleted 场景让 B1 同时覆盖自制整批、外协整批与分件工序。
        split(case)
    case.conn.commit()

    cand_ref = _candidate(case, "a05-" + mode, "B1", "BP", "B2")
    v1 = _adopt_candidate(case, "a05-" + mode, cand_ref)
    b1_ref, bp_ref = case.ref("batch", "B1"), case.ref("batch", "BP")

    withdraw_batch(case.conn, "B1")
    withdraw_batch(case.conn, "BP")
    if mode == "withdrawn_resized":
        batch_command(case, "B1", quantity=6)
        # BP 含分件工序：经公开批次命令改为 6 件不可行则只删除或保留撤出；若 B1 改 6 件已验整批自制+外协，BP 删后验分件。
        delete_batch(case.conn, "BP")
    else:
        delete_batch(case.conn, "B1")
        delete_batch(case.conn, "BP")
    case.conn.commit()

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="a05-create-" + mode)
    saved = _save(case, draft, "a05-" + mode)

    bp_piece_refs = {
        row[0]
        for row in case.conn.execute(
            "SELECT operation_ref FROM Schedule WHERE version=? AND op_id IN (?,?,?)",
            (v1["version"], *bp_pieces),
        )
    }
    bp_whole_ref = case.conn.execute(
        "SELECT operation_ref FROM Schedule WHERE version=? AND op_id=?", (v1["version"], bp_whole)
    ).fetchone()[0]

    for label, view in (("draft_get", draft), ("scenario_get", saved)):
        b1_tasks = [task for task in view["tasks"] if task["batch_id"] == "B1"]
        bp_tasks = [task for task in view["tasks"] if task["batch_id"] == "BP"]
        assert any(task["source"] == "internal" and task["piece_id"] is None for task in b1_tasks), label
        assert any(task["source"] == "external" and task["piece_id"] is None for task in b1_tasks), label
        for task in b1_tasks:
            expected_qty = 1 if task["piece_id"] is not None else 3
            assert task["quantity"] == expected_qty, (label, mode, task)
            assert task["batch_quantity"] == 3, (label, mode, task)
        by_op = {task["operation_ref"]: task for task in bp_tasks}
        assert by_op[bp_whole_ref]["quantity"] == 3, (label, by_op[bp_whole_ref])
        assert by_op[bp_whole_ref]["batch_quantity"] == 3, (label, by_op[bp_whole_ref])
        for op_ref in bp_piece_refs:
            assert by_op[op_ref]["quantity"] == 1, (label, by_op[op_ref])
            assert by_op[op_ref]["batch_quantity"] == 3, (label, by_op[op_ref])
        impacts = {row["batch_ref"]: row for row in view["impacts"]}
        assert impacts[b1_ref]["before"]["quantity"] == 3, (label, impacts[b1_ref])
        assert impacts[bp_ref]["before"]["quantity"] == 3, (label, impacts[bp_ref])
