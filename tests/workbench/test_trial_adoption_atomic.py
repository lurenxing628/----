"""Real SQLite lock-free phases, stale rejection and single-commit adoption for trial writes and adoption."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from core.infrastructure.transaction import has_active_transaction_on_current_thread
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.history.queries import read_history_all
from core.services.workbench.trial.adoption import WorkbenchTrialSaveAndAdoptService
from data.repositories.schedule_plan_query_repo import official_adoption_entry
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_catalog_support import insert_row, publish_official_plan
from tests.workbench.wb_run_support import assert_adoption_write_pre_encoded, compute, observe_adoption_encodings
from tests.workbench.wb_trial_support import TRIAL_ADOPT_INTENT as INTENT
from tests.workbench.wb_trial_support import TRIAL_ADOPT_KEY as KEY
from tests.workbench.wb_trial_support import (
    adopt_candidate,
    official,
    read_scenario,
    save_and_adopt_service,
    saved_scenario,
    trial_service,
)
from tests.workbench.wb_trial_support import trial_adoption_preview as preview
from tests.workbench.wb_trial_support import trial_adoption_service as service
from tests.workbench.wb_trial_support import trial_case as trial_case
from tests.workbench.wb_trial_support import trial_changed as changed
from tests.workbench.wb_trial_support import trial_connect as connect
from tests.workbench.wb_trial_support import trial_create as create
from web.public_token_registry import MAX_PREVIEW_SLOTS, PreviewRecord, get_preview_registry

_HOLD_3D = {"start": "2026-09-09T00:00:00", "end": "2026-09-12T00:00:00"}


def _adopt_input(preview_ref: str, intent=INTENT):
    return {"preview_ref": preview_ref, **intent}


def _save_payload(draft, name: str):
    return {
        "name": name,
        "expected_draft_revision": draft["revision"],
        "expected_plan_version": draft["baseline"]["version"],
    }


def _change_payload(draft, payload):
    return {
        **payload,
        "expected_draft_revision": draft["revision"],
        "expected_plan_version": draft["baseline"]["version"],
    }


def test_two_connections_concurrently_adopt_same_trial_scenario_commits_once(trial_case):
    case = trial_case
    saved = saved_scenario(case)
    preview_ref = preview(case, saved)
    barrier = Barrier(2)

    def adopt(idx: int):
        conn = connect(case.path)
        try:
            with case.app.app_context():
                barrier.wait(timeout=5)
                try:
                    return ("ok", service(conn).adopt(saved["scenario_ref"], f"{KEY}-{idx}", _adopt_input(preview_ref)))
                except WorkbenchCommandRejected as exc:
                    return ("rejected", exc.code)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(adopt, idx) for idx in range(2)]
        results = [future.result(timeout=15) for future in futures]
    assert sorted(tag for tag, _ in results) == ["ok", "rejected"], results
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 2
    assert (
        case.conn.execute("SELECT COUNT(*) FROM OperationLogs WHERE action='adopt_trial_scenario'").fetchone()[0] == 1
    )


def test_trial_adoption_writes_schedule_history_and_dual_timeline_decision_history(trial_case):
    """试调采用直接写入 ScheduleHistory(plan_ref, receipt_ref, committed_at_utc)，双线决策历史返回 plan:<48hex>。"""
    case = trial_case
    _, cand_refs = compute(case)
    v1_plan_ref = adopt_candidate(case, cand_refs[0])["data"]["official_plan"]["plan_ref"]
    saved = saved_scenario(case, {"base": {"plan_ref": v1_plan_ref}})
    preview_ref = preview(case, saved)
    adopted = service(case.conn).adopt(saved["scenario_ref"], KEY, _adopt_input(preview_ref))
    assert adopted["ok"] and "replayed" not in adopted, adopted
    plan_ref = adopted["data"]["official_plan"]["plan_ref"]

    head = case.conn.execute(
        "SELECT version, plan_ref, source_kind, source_ref, receipt_ref, committed_at_utc "
        "FROM ScheduleHistory WHERE request_key=?",
        (KEY,),
    ).fetchone()
    assert head is not None
    assert (head["plan_ref"], head["source_kind"], head["source_ref"], head["receipt_ref"]) == (
        plan_ref,
        "trial_adoption",
        saved["scenario_ref"],
        adopted["receipt_ref"],
    )
    assert head["committed_at_utc"].endswith("Z")

    entry = official_adoption_entry(case.conn, source_kind="trial_adoption", ref_value=saved["scenario_ref"])
    assert entry is not None and entry["receipt_ref"] == adopted["receipt_ref"]

    history = read_history_all(case.conn, {"timeline": "official"})
    refs = {item["entry_ref"] for item in history["entries"]}
    assert {"plan:" + v1_plan_ref, "plan:" + plan_ref} <= refs


def test_trial_adoption_write_lock_encodes_no_schedule_instant(trial_case, monkeypatch):
    """排程行时间列（``stored_instants``）与计划归档 JSON 都在写锁外编好：``BEGIN IMMEDIATE`` 内除操作日志外零 JSON 与零时间编码，落库字段自洽。"""
    case = trial_case
    saved = saved_scenario(case)
    preview_ref = preview(case, saved)
    with observe_adoption_encodings(case.conn, monkeypatch) as log:
        adopted = service(case.conn).adopt(saved["scenario_ref"], KEY, _adopt_input(preview_ref))
    assert adopted["ok"] and "replayed" not in adopted, adopted
    assert_adoption_write_pre_encoded(case.conn, log, adopted, KEY)


def test_save_and_adopt_write_lock_encodes_no_schedule_instant(trial_case, monkeypatch):
    """一步保存并采用先核草稿存在与修订再走开关/业务阻断，红绿双分支均返回后端核实修订与顶层 preview_ref，且锁外预编码。"""
    case = trial_case
    draft_v1 = create(case, key="sa-encode-create-01")
    draft = changed(case, draft_v1, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="sa-encode-change-01")
    assert draft["revision"] == draft_v1["revision"] + 1
    one_step = save_and_adopt_service(case.conn)
    disabled_one_step = WorkbenchTrialSaveAndAdoptService(
        case.conn,
        integration_enabled=False,
        preview_retainer=one_step.preview_retainer,
        preview_admitter=one_step.preview_admitter,
        clock=one_step.clock,
    )

    # 开启/关闭两种状态下，不存在草稿均先返 404，旧修订均先返 409 stale_write（绝不先报未开通或回显旧修订）。
    missing_ref = "f" * 48
    for svc in (one_step, disabled_one_step):
        with pytest.raises(WorkbenchCommandRejected) as missing:
            svc.preview_save_and_adopt(missing_ref, expected_revision=1)
        assert (missing.value.code, missing.value.status) == ("entity_not_found", 404)
        with pytest.raises(WorkbenchCommandRejected) as stale:
            svc.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft_v1["revision"])
        assert (stale.value.code, stale.value.status) == ("stale_write", 409)

    # 关闭态 + 当前修订 → 红灯，返回已核实的真实修订且空 preview_ref。
    disabled_preview = disabled_one_step.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft["revision"])
    assert disabled_preview["validation"]["can_adopt"] is False
    assert disabled_preview["draft_revision"] == draft["revision"]
    assert disabled_preview["preview_ref"] is None
    assert [row["code"] for row in disabled_preview["validation"]["issues"]] == ["scenario_adoption_not_connected"]

    # 开启态 + 已关闭草稿：当前修订返红灯（带已核实修订与空 preview_ref），旧修订先返 409 stale_write。
    discarded_src = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="sa-closed-create-01")
    discarded = trial_service(case.conn).discard(
        discarded_src["draft_ref"],
        {"expected_draft_revision": discarded_src["revision"]},
        "sa-closed-discard-01",
    )["data"]
    assert discarded["revision"] == discarded_src["revision"] + 1
    with pytest.raises(WorkbenchCommandRejected) as closed_stale:
        one_step.preview_save_and_adopt(discarded["draft_ref"], expected_revision=discarded_src["revision"])
    assert (closed_stale.value.code, closed_stale.value.status) == ("stale_write", 409)
    closed_preview = one_step.preview_save_and_adopt(discarded["draft_ref"], expected_revision=discarded["revision"])
    assert closed_preview["validation"]["can_adopt"] is False
    assert closed_preview["draft_revision"] == discarded["revision"]
    assert closed_preview["preview_ref"] is None
    assert [row["code"] for row in closed_preview["validation"]["issues"]] == ["draft_closed"]

    # 开启态 + 可采用当前修订 → 绿灯，返回真实修订与有效 preview_ref，确认落库符合锁外预编码。
    previewed = one_step.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft["revision"])
    assert previewed["draft_revision"] == draft["revision"]
    assert previewed["validation"]["can_adopt"] is True, previewed["validation"]
    assert previewed["preview_ref"] is not None
    key = "sa-encode-commit-01"
    with observe_adoption_encodings(case.conn, monkeypatch) as log:
        committed = one_step.save_and_adopt(
            draft["draft_ref"],
            key,
            {"preview_ref": previewed["preview_ref"], "name": "一步采用", "declared_operator": "计划员"},
        )
    assert committed["result"] == "committed", committed
    assert_adoption_write_pre_encoded(case.conn, log, committed, key)


def test_all_frozen_scenario_with_live_violation_blocks_as_constraint_unproven(trial_case):
    case = trial_case
    case.plan(1, [case.op_id], start="2026-09-09T08:00:00", end="2026-09-09T11:00:00", hold_window=_HOLD_3D)
    saved = saved_scenario(case, {"base": {"plan_ref": case.plan_ref(1)}}, changed=False, suffix="frozen-01")
    clean_preview = service(case.conn).preview(saved["scenario_ref"])
    assert clean_preview["validation"]["can_adopt"] is False
    assert [row["code"] for row in clean_preview["blocked_reasons"]] == ["scenario_nothing_to_adopt"]

    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O1'")
    case.conn.commit()
    frozen_invalid = saved_scenario(case, {"base": {"plan_ref": case.plan_ref(1)}}, changed=False, suffix="frozen-02")
    violated_preview = service(case.conn).preview(frozen_invalid["scenario_ref"])
    assert violated_preview["validation"]["status"] == "blocked"
    assert violated_preview["validation"]["can_adopt"] is False
    blocked_codes = {row["code"] for row in violated_preview["blocked_reasons"]}
    assert blocked_codes == {"operator_missing"}
    issues = violated_preview["validation"]["issues"]
    assert len(issues) > 0 and all(row["severity"] == "blocker" for row in issues)

    with pytest.raises(WorkbenchCommandRejected) as bad_ref:
        service(case.conn).adopt(
            frozen_invalid["scenario_ref"],
            "trial-adopt-frozen-bad-ref-01",
            _adopt_input("z" * 32),
        )
    assert bad_ref.value.code == "stale_write"

    # 真实预检场景：在 O1 停用前对含冻结窗内 B1 与冻结窗外 B2 的正式计划微调 B2 并通过 preview() 拿合法 preview_ref，
    # 随后停用 O1，再提交该合法 preview_ref，验证锁外复核按 scenario_constraint_unproven 拦下冻结窗内资源失效。
    case.conn.execute("UPDATE Operators SET status='active' WHERE operator_id='O1'")
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": b2_op,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-15T08:00:00",
                "end_time": "2026-09-15T11:00:00",
            },
        ],
        hold_window=_HOLD_3D,
    )
    case.conn.commit()
    mixed_draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="cq-trial-create-mixed-01")
    b2_index = next(idx for idx, row in enumerate(mixed_draft["tasks"]) if row["batch_id"] == "B2")
    mixed_changed = changed(
        case,
        mixed_draft,
        start="2026-09-15T13:00:00",
        machine="M3",
        operator="O3",
        task=b2_index,
        key="cq-trial-change-mixed-01",
    )
    mixed_saved = trial_service(case.conn).save(
        mixed_changed["draft_ref"],
        _save_payload(mixed_changed, "Mixed frozen and live"),
        "cq-trial-save-mixed-01",
    )["data"]
    live_preview_ref = preview(case, mixed_saved)
    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O1'")
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service(case.conn).adopt(
            mixed_saved["scenario_ref"],
            "trial-adopt-frozen-violation-01",
            _adopt_input(live_preview_ref),
        )
    assert rejected.value.code == "scenario_constraint_unproven"


def test_adopted_trial_records_hold_window_retention_by_the_candidate_rule(trial_case):
    """采用复核按来源排产不重排时段原样保留的安排写进正式计划时，与候选采用同一条规则记为时段保留；挪过的安排没有保留原因。"""
    case = trial_case
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": b2_op,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-15T08:00:00",
                "end_time": "2026-09-15T11:00:00",
            },
        ],
        hold_window=_HOLD_3D,
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="cq-trial-create-held-01")
    b2_index = next(idx for idx, row in enumerate(draft["tasks"]) if row["batch_id"] == "B2")
    moved = changed(
        case,
        draft,
        start="2026-09-15T13:00:00",
        machine="M3",
        operator="O3",
        task=b2_index,
        key="cq-trial-change-held-01",
    )
    saved = trial_service(case.conn).save(
        moved["draft_ref"],
        _save_payload(moved, "Held B1, moved B2"),
        "cq-trial-save-held-01",
    )["data"]
    adopted = service(case.conn).adopt(saved["scenario_ref"], KEY, _adopt_input(preview(case, saved)))
    version = adopted["data"]["official_plan"]["version"]
    assert dict(case.conn.execute("SELECT op_id,retention_reason FROM Schedule WHERE version=?", (version,))) == {
        case.op_id: "hold_window",
        b2_op: "none",
    }


def _active_op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
    ).fetchone()[0]


def test_hold_window_split_closure_avoids_false_warning(trial_case):
    """单批线性链改动中段后沿非冻结已完工工序传递释放下游冻窗，前道保持冻结、未动后道不亮假黄灯，正式采用保留原因同步落账。"""
    case = trial_case

    # 普通单批 4 序线性链：s10 -> s20 -> s30（已完工非冻结）-> s40；仅改 s20，前道 s10 保留冻结，
    # 下游 s40 随拓扑闭包穿过 s30 释放冻窗且自身原位未动不亮假黄灯，正式采用保留原因同步落账。
    case.batch("B_SPLIT", quantity=2, due_date="2026-09-25")
    s10 = case.operation(
        "B_SPLIT",
        seq=10,
        op_code="BS-10",
        machine_id="M1",
        operator_id="O1",
        setup_us=0,
        unit_us=HOUR_US // 2,
    )
    s20 = case.operation(
        "B_SPLIT",
        seq=20,
        op_code="BS-20",
        machine_id="M2",
        operator_id="O2",
        setup_us=0,
        unit_us=HOUR_US // 2,
    )
    s30 = case.operation(
        "B_SPLIT",
        seq=30,
        op_code="BS-30",
        machine_id="M1",
        operator_id="O1",
        setup_us=0,
        unit_us=HOUR_US // 2,
    )
    s40 = case.operation(
        "B_SPLIT",
        seq=40,
        op_code="BS-40",
        machine_id="M2",
        operator_id="O2",
        setup_us=0,
        unit_us=HOUR_US,
    )
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": s10,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T09:00:00",
            },
            {
                "op_id": s20,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-09T09:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": s30,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": s40,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-09T13:00:00",
                "end_time": "2026-09-09T15:00:00",
            },
        ],
        hold_window=_HOLD_3D,
    )
    case.conn.commit()
    rep = case.command(
        "create",
        case.task(1, s30),
        {
            "actual_start": "2026-09-09T10:00:00",
            "actual_end": "2026-09-09T11:00:00",
            "completed_quantity": 2,
            "effective_processing_hours": 1.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    assert rep["result"] == "committed", rep
    split_draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="fz-split-create-0001")
    s10_ref = _active_op_ref(case.conn, s10)
    s20_ref = _active_op_ref(case.conn, s20)
    s20_idx = next(idx for idx, row in enumerate(split_draft["tasks"]) if row["operation_ref"] == s20_ref)
    s20_task_ref = split_draft["tasks"][s20_idx]["task_ref"]
    split_moved = changed(
        case,
        split_draft,
        start="2026-09-09T09:00:00",
        machine="M3",
        operator="O3",
        task=s20_idx,
        key="fz-split-move-0001",
    )
    assert split_moved["validation"]["constraints_status"] == "warning", split_moved["validation"]
    assert all(i["severity"] == "warning" for i in split_moved["validation"]["issues"])
    override_refs = [i["task_ref"] for i in split_moved["validation"]["issues"] if i["code"] == "hold_window_override"]
    assert override_refs == [s20_task_ref]
    split_saved = trial_service(case.conn).save(
        split_moved["draft_ref"],
        _save_payload(split_moved, "Split closure"),
        "fz-split-save-0001",
    )["data"]
    assert read_scenario(case.conn, split_saved["scenario_ref"])["frozen_operation_refs"] == [s10_ref]
    adopted = service(case.conn).adopt(
        split_saved["scenario_ref"], "fz-split-adopt-0001", _adopt_input(preview(case, split_saved))
    )
    version = adopted["data"]["official_plan"]["version"]
    assert dict(case.conn.execute("SELECT op_id,retention_reason FROM Schedule WHERE version=?", (version,))) == {
        s10: "hold_window",
        s20: "none",
        s30: "report_protected",
        s40: "none",
    }


def test_hold_window_merged_external_group_releases_earlier_sibling_and_downstream_without_false_warning(trial_case):
    """改动合并外协组后位成员时，双向释放同组前位兄弟并沿批内后继释放下游冻窗，仅改动的成员亮黄灯。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=? WHERE id=?", (HOUR_US, case.op_id))
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(
        case.conn,
        "ExternalGroups",
        dict(
            group_id="EG", part_no="P1", start_seq=2, end_seq=3, merge_mode="merged", total_us=DAY_US, supplier_id="S1"
        ),
    )
    case.ref("template_external_group", "EG")
    for seq in (2, 3):
        insert_row(
            case.conn,
            "PartOperations",
            dict(
                part_no="P1",
                seq=seq,
                op_type_id="EXT",
                op_type_name="Heat treatment",
                source="external",
                supplier_id="S1",
                ext_group_id="EG",
                ext_us=None,
                setup_us=None,
                unit_us=None,
                status="active",
            ),
        )
        tpl_id = case.conn.execute("SELECT id FROM PartOperations WHERE part_no='P1' AND seq=?", (seq,)).fetchone()[0]
        case.ref("template_operation", str(tpl_id))
    op2 = case.operation(
        "B1",
        seq=2,
        op_type_id="EXT",
        op_type_name="Heat treatment",
        source="external",
        machine_id=None,
        operator_id=None,
        supplier_id="S1",
        setup_us=None,
        unit_us=None,
        ext_us=None,
    )
    op3 = case.operation(
        "B1",
        seq=3,
        op_type_id="EXT",
        op_type_name="Heat treatment",
        source="external",
        machine_id=None,
        operator_id=None,
        supplier_id="S1",
        setup_us=None,
        unit_us=None,
        ext_us=None,
    )
    op4 = case.operation("B1", seq=4, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": op2,
                "machine_id": None,
                "operator_id": None,
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-10T10:00:00",
            },
            {
                "op_id": op3,
                "machine_id": None,
                "operator_id": None,
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-10T10:00:00",
            },
            {
                "op_id": op4,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-10T13:00:00",
                "end_time": "2026-09-10T15:00:00",
            },
        ],
        hold_window=_HOLD_3D,
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="fz-ext-create-0001")
    op1_ref = _active_op_ref(case.conn, case.op_id)
    op3_ref = _active_op_ref(case.conn, op3)
    op3_idx = next(idx for idx, row in enumerate(draft["tasks"]) if row["operation_ref"] == op3_ref)
    op3_task_ref = draft["tasks"][op3_idx]["task_ref"]
    moved = changed(
        case,
        draft,
        start="2026-09-10T10:00:00",
        machine=None,
        operator=None,
        task=op3_idx,
        key="fz-ext-move-0001",
    )
    override_refs = [i["task_ref"] for i in moved["validation"]["issues"] if i["code"] == "hold_window_override"]
    assert override_refs == [op3_task_ref]
    saved = trial_service(case.conn).save(
        moved["draft_ref"],
        _save_payload(moved, "Merged group bidirectional release"),
        "fz-ext-save-0001",
    )["data"]
    assert read_scenario(case.conn, saved["scenario_ref"])["frozen_operation_refs"] == [op1_ref]


def test_adoption_records_a_new_slot_type_name_as_the_scenario_saved_it(trial_case):
    # 工种名与资源名同一准入：合法名称首尾的空白原样写进正式计划，不裁剪。
    case = trial_case
    case.conn.execute("UPDATE OpTypes SET name=' Turning ' WHERE op_type_id='T1'")
    case.conn.commit()
    saved = saved_scenario(case, official(case))
    service(case.conn).adopt(saved["scenario_ref"], KEY, _adopt_input(preview(case, saved)))
    assert [
        row[0]
        for row in case.conn.execute(
            "SELECT op_type_label FROM Schedule WHERE version=(SELECT MAX(version) FROM Schedule)"
        )
    ] == [" Turning "]


def test_adoption_preview_omits_scope_complete_and_evicted_preview_writes_nothing(trial_case, monkeypatch):
    """采用预检不输出恒真死字段 scope_complete；preview_ref 在锁外准备期间因 128 槽 LRU 淘汰或恢复清空而失活时，
    锁内复核拒 409 stale_write 且 0 正式计划写入（彻底脱离时钟 TTL）。"""
    from core.services.workbench.trial import adoption as trial_adoption_mod

    case = trial_case
    saved = saved_scenario(case, official(case))
    svc = service(case.conn)
    preview_data = svc.preview(saved["scenario_ref"])
    assert "scope_complete" not in preview_data
    preview_ref = preview_data["preview_ref"]
    assert isinstance(preview_ref, str) and len(preview_ref) == 32
    history_before = case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0]
    real_prepare = trial_adoption_mod._prepare_trial_adoption
    evicted = []

    def evict_while_preparing(*args, **kwargs):
        # 第二阶段锁外准备期间通过真实 128 槽 OrderedDict LRU 淘汰该 preview_ref。
        registry = get_preview_registry(case.app)
        for idx in range(MAX_PREVIEW_SLOTS):
            registry.register(
                PreviewRecord(
                    scope="evict-trial-preview-lru",
                    target_identity=idx,
                    normalized_input=None,
                    preview_output_digest=f"{idx:064x}",
                )
            )
        evicted.append(preview_ref)
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(trial_adoption_mod, "_prepare_trial_adoption", evict_while_preparing)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        svc.adopt(saved["scenario_ref"], "adopt-evicted-in-lock-01", _adopt_input(preview_ref))
    assert (rejected.value.code, rejected.value.status) == ("stale_write", 409)
    assert evicted == [preview_ref]
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == history_before


def test_trial_adoption_validates_preview_ref_before_feature_gate_and_accepts_enabled_adoption(trial_case):
    """BM-5：未开通时坏 preview_ref 先返 stale_write、合法 preview_ref 返 409 scenario_adoption_not_connected；开通后可正常采用。"""
    case = trial_case
    saved = saved_scenario(case, official(case))
    valid_preview_ref = preview(case, saved)

    disabled_svc = service(case.conn, enabled=False)
    with pytest.raises(WorkbenchCommandRejected) as bad:
        disabled_svc.adopt(saved["scenario_ref"], "bm5-trial-bad-ref-01", _adopt_input("z" * 32))
    assert (bad.value.code, bad.value.status) == ("stale_write", 409)
    with pytest.raises(WorkbenchCommandRejected) as disabled:
        disabled_svc.adopt(saved["scenario_ref"], "bm5-trial-valid-ref-01", _adopt_input(valid_preview_ref))
    assert (disabled.value.code, disabled.value.status) == ("scenario_adoption_not_connected", 409)

    adopted = service(case.conn).adopt(saved["scenario_ref"], "aod3-trial-once-01", _adopt_input(valid_preview_ref))
    assert adopted["ok"] and "replayed" not in adopted


class _HeldPhase2:
    """命令第二阶段的一个纯计算函数，挡在 ``threading.Event`` 上：每轮进入时记下当前线程有没有事务、命令连接有没有
    事务，以及从挡住到算完命令连接上执行的 SQL；主线程放行后照常计算。"""

    def __init__(self, conn, real):
        self.conn, self.real = conn, real
        self.entered, self.release = Event(), Event()
        self.rounds = []

    def __call__(self, *args, **kwargs):
        statements = []
        self.conn.set_trace_callback(statements.append)
        try:
            state = (has_active_transaction_on_current_thread(), self.conn.in_transaction)
            self.entered.set()
            assert self.release.wait(timeout=10)
            self.release.clear()
            result = self.real(*args, **kwargs)
        finally:
            self.conn.set_trace_callback(None)
        self.rounds.append((*state, tuple(statements)))
        return result


def _concurrent_writer(case):
    """另一条独立连接：短锁等待，命令那边若还握着锁，它等不到 200 毫秒就报 database is locked。"""
    conn = open_test_connection(case.path, timeout=0.2)
    conn.execute("PRAGMA busy_timeout=200")
    return conn


def _unrelated_commit(conn):
    """立刻拿写锁提交一行与试调无关的操作日志：不推进试调/预检域修订。"""
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO OperationLogs(log_level, module, action) VALUES ('INFO', 'test', 'unrelated-drift')")
    conn.commit()


def _domain_commit(conn, tag):
    """立刻拿写锁提交一行域内非工作字段变更（批次备注）：推进 PREFLIGHT_SOURCE_KEYS / TRIAL_DRAFT_READ_SOURCE_KEYS。"""
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE Batches SET remark=? WHERE batch_id='B1'", (f"domain-drift-{tag}",))
    conn.commit()


def _drive(held, command, actions, writer):
    """在工作线程里跑 ``command``；它第二阶段的每一轮挡住时，按 ``actions`` 执行对应并发写动作后放行。"""
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(command)
        for action in actions:
            assert held.entered.wait(timeout=10)
            held.entered.clear()
            if action is not None:
                action(writer)
            held.release.set()
        return future.result(timeout=30)


def _drift_count(conn):
    return conn.execute("SELECT COUNT(*) FROM OperationLogs WHERE action='unrelated-drift'").fetchone()[0]


def test_trial_adoption_phase2_holds_no_lock_and_domain_drift_is_retried_once_then_stale(trial_case, monkeypatch):
    """试调采用的第二阶段（核对之后备好正式计划）零事务、零 SQL：DELETE 模式下另一连接此时立刻拿写锁提交成功；
    域外操作日志写入不触发重算（一轮直接提交），域内修订连推两轮报 409 snapshot_stale 且零脏写，推一轮重读一次后提交。"""
    from core.services.workbench.trial import adoption as trial_adoption_mod

    case = trial_case
    assert case.conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    saved = saved_scenario(case)
    preview_ref = preview(case, saved)
    history_before = case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0]
    conn, writer = connect(case.path), _concurrent_writer(case)
    held = _HeldPhase2(conn, trial_adoption_mod._prepare_trial_adoption)
    monkeypatch.setattr(trial_adoption_mod, "_prepare_trial_adoption", held)

    def adopt(target_saved, target_preview_ref, key):
        def command():
            with case.app.app_context():
                return service(conn).adopt(target_saved["scenario_ref"], key, _adopt_input(target_preview_ref))

        return command

    try:
        # 1) 域内修订连推两轮 -> 409 snapshot_stale 且零脏写
        with pytest.raises(WorkbenchCommandRejected) as stale:
            _drive(
                held,
                adopt(saved, preview_ref, KEY + "-stale"),
                (lambda w: _domain_commit(w, "a1"), lambda w: _domain_commit(w, "a2")),
                writer,
            )
        assert (stale.value.code, stale.value.status) == ("snapshot_stale", 409)
        assert held.rounds == [(False, False, ())] * 2
        assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == history_before

        # 2) 域内修订推一轮 -> 锁外重读一次后照常提交
        held.rounds.clear()
        adopted = _drive(held, adopt(saved, preview_ref, KEY), (lambda w: _domain_commit(w, "a3"), None), writer)
        assert adopted["ok"] and "replayed" not in adopted, adopted
        assert held.rounds == [(False, False, ())] * 2
        assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == history_before + 1

        # 3) 域外操作日志写入 -> 不推进域修订，一轮直接提交（零重算）
        draft2 = create(
            case,
            {"base": {"plan_ref": adopted["data"]["official_plan"]["plan_ref"]}},
            key="phase2-unrelated-create",
        )
        saved2 = trial_service(case.conn).save(
            draft2["draft_ref"],
            _save_payload(draft2, "Unrelated drift scenario"),
            "phase2-unrelated-save",
        )["data"]
        preview_ref2 = preview(case, saved2)
        held.rounds.clear()
        adopted2 = _drive(held, adopt(saved2, preview_ref2, KEY + "-unrelated"), (_unrelated_commit,), writer)
        assert adopted2["ok"] and "replayed" not in adopted2, adopted2
        assert held.rounds == [(False, False, ())]
        assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == history_before + 2
        assert _drift_count(case.conn) == 1
    finally:
        conn.close()
        writer.close()


def test_trial_draft_change_phase2_holds_no_lock_and_domain_drift_and_same_draft_mutation(trial_case, monkeypatch):
    """改稿的第二阶段（按读出的现场排出改动与顺延）零事务、零 SQL：DELETE 模式下另一连接此时立刻拿写锁提交成功；
    域外操作日志一轮直接提交，域内修订连推两轮 409 snapshot_stale、推一轮重读后提交；
    同草稿并发修改（仅推进 trial_records）被 TRIAL_DRAFT_READ_SOURCE_KEYS 捕获并拒绝旧修订 409 stale_write。"""
    from core.services.workbench.trial import service as trial_service_mod

    case = trial_case
    assert case.conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    draft = create(case, key="phase2-change-create")
    value = {
        "task_ref": draft["tasks"][0]["task_ref"],
        "machine_ref": case.ref("machine", "M2"),
        "operator_ref": case.ref("operator", "O2"),
        "start": "2026-09-09T13:00:00",
        "cascade_downstream": False,
    }
    alt_value = {**value, "start": "2026-09-09T14:00:00"}
    conn, writer = connect(case.path), _concurrent_writer(case)
    held = _HeldPhase2(conn, trial_service_mod.plan_edit)
    monkeypatch.setattr(trial_service_mod, "plan_edit", held)

    def written():
        revision = case.conn.execute(
            "SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)
        ).fetchone()[0]
        changes = case.conn.execute(
            "SELECT COUNT(*) FROM WorkbenchTrialChanges WHERE draft_ref=?", (draft["draft_ref"],)
        ).fetchone()[0]
        return revision, changes

    def change(target_draft, key, payload=value):
        def command():
            with case.app.app_context():
                return trial_service(conn).change(
                    target_draft["draft_ref"], _change_payload(target_draft, payload), key
                )

        return command

    try:
        before = written()
        # 1) 域内修订连推两轮 -> 409 snapshot_stale 且零写入
        with pytest.raises(WorkbenchCommandRejected) as stale:
            _drive(
                held,
                change(draft, "phase2-change-stale"),
                (lambda w: _domain_commit(w, "c1"), lambda w: _domain_commit(w, "c2")),
                writer,
            )
        assert (stale.value.code, stale.value.status) == ("snapshot_stale", 409)
        assert held.rounds == [(False, False, ())] * 2
        assert written() == before

        # 2) 域外操作日志写入 -> 不推进试调草稿修订，一轮直接提交
        held.rounds.clear()
        receipt_unrel = _drive(held, change(draft, "phase2-change-unrelated"), (_unrelated_commit,), writer)
        assert receipt_unrel["result"] == "committed" and receipt_unrel["data"]["revision"] == before[0] + 1
        assert held.rounds == [(False, False, ())]
        assert written() == (before[0] + 1, before[1] + 1)
        assert _drift_count(case.conn) == 1

        # 3) 域内修订推一轮 -> 锁外重读一次后照常提交
        refreshed = trial_service(case.conn).draft(
            trial_service(case.conn).load_draft(
                draft["draft_ref"],
                header=trial_service(case.conn).require_draft_header(draft["draft_ref"]),
                source_state=trial_service_mod.trial_source_state(case.conn),
            )
        )
        held.rounds.clear()
        receipt = _drive(
            held,
            change(refreshed, "phase2-change-commit", alt_value),
            (lambda w: _domain_commit(w, "c3"), None),
            writer,
        )
        assert receipt["result"] == "committed" and receipt["data"]["revision"] == before[0] + 2, receipt
        assert held.rounds == [(False, False, ())] * 2
        assert written() == (before[0] + 2, before[1] + 2)

        # 4) 同草稿并发修改（仅推进 trial_records）-> 被 TRIAL_DRAFT_READ_SOURCE_KEYS 捕获并拒绝旧修订 409 stale_write
        refreshed2 = trial_service(case.conn).draft(
            trial_service(case.conn).load_draft(
                draft["draft_ref"],
                header=trial_service(case.conn).require_draft_header(draft["draft_ref"]),
                source_state=trial_service_mod.trial_source_state(case.conn),
            )
        )
        held.rounds.clear()

        def mutate_same_draft(w):
            monkeypatch.setattr(trial_service_mod, "plan_edit", held.real)
            try:
                with case.app.app_context():
                    res = trial_service(w).change(
                        draft["draft_ref"], _change_payload(refreshed2, value), "phase2-same-draft-winner"
                    )
                    assert res["result"] == "committed"
            finally:
                monkeypatch.setattr(trial_service_mod, "plan_edit", held)

        with pytest.raises(WorkbenchCommandRejected) as draft_stale:
            _drive(held, change(refreshed2, "phase2-same-draft-loser", alt_value), (mutate_same_draft,), writer)
        assert (draft_stale.value.code, draft_stale.value.status) == ("stale_write", 409)
        assert held.rounds == [(False, False, ())]
        assert written() == (before[0] + 3, before[1] + 3)
    finally:
        conn.close()
        writer.close()


_WITHDRAWN = "试调方案里的批次已在当前正式计划撤出，请基于当前正式计划重新试调。"
_BASELINE_CHANGED = "正式计划已更新，请基于当前正式计划重新试调。"
