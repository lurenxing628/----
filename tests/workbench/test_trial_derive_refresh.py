"""T4 回归：从方案另起草稿、共用 replay_net_edits 沿用净调整、整组原子跳过与分件标签。"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime

from core.models.duration import HOUR_US
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts import candidate_archive, candidate_read_source
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import batch_route_client, post, withdraw_batch
from tests.workbench.trial_adoption_support import op_ref
from tests.workbench.trial_support import (
    BASE,
    NOW,
    api,
    batch_command,
    create,
    move,
    read_draft,
    read_scenario,
    record_template_births,
    report_internal,
    run_and_adopt,
    save_scenario,
    service,
    settle_part_template,
    sync_operations,
    task_by_op,
)
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401


def test_derive_from_scenario_carries_three_net_edits_and_keeps_originals(trial_case):
    """T4 测试 1：从含 3 条调整的方案 S 另起草稿，新稿原安排=根来源安排，3 条净编辑全部沿用，修订号 1 无修改日志，
    S 与原草稿不受影响；根草稿 derivation 为 None，派生草稿 derivation 带 kind/from/from_name/carried/skipped。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.batch("B3")
    op3 = case.operation("B3", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "t1-v1", "B1", "B2", "B3", start_date="2026-09-09", evaluated_at=NOW)
    base_intent = {"base": {"plan_ref": v1["plan_ref"]}}

    root_draft = create(case, base_intent, key="derive-t1-root-0001")
    assert root_draft["derivation"] is None
    op1_ref, op2_ref, op3_ref = op_ref(case.conn, case.op_id), op_ref(case.conn, op2), op_ref(case.conn, op3)

    d = move(case, root_draft, op1_ref, machine="M2", operator="O2", start="2026-09-09T13:00:00", key="derive-t1-chg-0001")
    d = move(case, d, op2_ref, machine="M3", operator="O3", start="2026-09-09T13:00:00", key="derive-t1-chg-0002")
    d = move(case, d, op3_ref, machine="M1", operator="O1", start="2026-09-09T13:00:00", key="derive-t1-chg-0003")
    saved_s = save_scenario(case.conn, d, "三项调整方案", "derive-t1-save-0001")
    root_before = read_draft(case.conn, root_draft["draft_ref"])
    scenario_before = read_scenario(case.conn, saved_s["scenario_ref"])

    preview = service(case.conn).preview_create({"base": {"scenario_ref": saved_s["scenario_ref"]}})
    assert preview["derivation"] == {
        "kind": "trial_scenario", "from": saved_s["scenario_ref"],
        "from_name": "三项调整方案", "carried": 3, "skipped": [],
    }

    derived = create(case, scenario_ref=saved_s["scenario_ref"], key="derive-t1-child-0001")
    assert derived["base"] == {"scenario_ref": saved_s["scenario_ref"]}
    assert derived["base_identity"]["plan_ref"] == base_intent["base"]["plan_ref"]
    assert derived["change_history"] == [] and derived["derivation"] == preview["derivation"]
    db_row = case.conn.execute(
        "SELECT base_kind, base_ref, revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (derived["draft_ref"],)
    ).fetchone()
    assert (db_row["base_kind"], db_row["base_ref"], db_row["revision"]) == ("trial_scenario", saved_s["scenario_ref"], 1)

    for ref, exp_orig_m, exp_curr_m in ((op1_ref, "M1", "M2"), (op2_ref, "M2", "M3"), (op3_ref, "M3", "M1")):
        task = task_by_op(derived, ref)
        assert task["original"]["machine_ref"] == case.ref("machine", exp_orig_m)
        assert task["original"]["start"] == "2026-09-09T08:00:00"
        assert task["machine_ref"] == case.ref("machine", exp_curr_m)
        assert task["start"] == "2026-09-09T13:00:00"
        assert task["changed"] is True

    assert read_draft(case.conn, derived["draft_ref"])["derivation"] == derived["derivation"]
    assert read_draft(case.conn, root_draft["draft_ref"]) == root_before
    assert read_scenario(case.conn, saved_s["scenario_ref"]) == scenario_before

    client = api(case)
    listing = client.get(f"{BASE}/drafts?base_kind=trial_scenario&base_ref={saved_s['scenario_ref']}")
    assert listing.status_code == 200, listing.get_json()
    items = listing.get_json()["data"]["items"]
    assert len(items) == 1 and items[0]["draft_ref"] == derived["draft_ref"]
    assert items[0]["base_display_name"] == "基于试调方案《三项调整方案》"


def test_grandchild_candidate_and_official_roots(trial_case, monkeypatch):
    """T4 测试 2：从派生稿保存的方案再另起孙代草稿，根仍是最初的候选或正式计划，两代净编辑均沿用；
    候选根孙代读回走候选分支（锁 load_draft_source 按来源文档身份分派）；A15：候选根派生仅单次 load_saved_candidate。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    accepted = case.accept(
        key="derive-t2-run-0001", settings=case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-20")
    )
    run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "complete", run
    cand_ref = run["candidates"][0]["candidate_ref"]
    op1_ref, op2_ref = op_ref(case.conn, case.op_id), op_ref(case.conn, op2)

    d1 = create(case, {"base": {"candidate_ref": cand_ref}}, key="derive-t2-d1-0001")
    d1 = move(case, d1, op1_ref, machine="M3", operator="O3", start="2026-09-10T13:00:00", key="derive-t2-chg-0001")
    s1 = save_scenario(case.conn, d1, "候选一代方案", "derive-t2-s1-0001")

    # A15：从候选根已存方案派生新草稿时，preview_create 与 create 各自仅调用 1 次 load_saved_candidate（不再双读）
    orig_load = candidate_read_source.load_saved_candidate
    load_calls = []

    def count_load(*args, **kwargs):
        load_calls.append((args, kwargs))
        return orig_load(*args, **kwargs)

    svc = service(case.conn)
    with monkeypatch.context() as mp:
        mp.setattr(candidate_read_source, "load_saved_candidate", count_load)
        mp.setattr(candidate_archive, "load_saved_candidate", count_load)
        d2_preview = svc.preview_create({"base": {"scenario_ref": s1["scenario_ref"]}})
        assert len(load_calls) == 1
        load_calls.clear()
        d2_res = svc.create(
            {"base": {"scenario_ref": s1["scenario_ref"]}}, d2_preview["write_context"]["write_token"], "derive-t2-d2-0001"
        )
        assert d2_res["ok"] is True and len(load_calls) == 1
    d2 = read_draft(case.conn, d2_res["data"]["draft_ref"])
    assert d2["base_identity"]["kind"] == "candidate" and d2["base_identity"]["candidate_ref"] == cand_ref
    assert d2["derivation"]["carried"] == 1

    d2 = move(case, d2, op2_ref, machine="M1", operator="O1", start="2026-09-10T13:00:00", key="derive-t2-chg-0002")
    s2 = save_scenario(case.conn, d2, "候选二代方案", "derive-t2-s2-0001")

    d3 = create(case, scenario_ref=s2["scenario_ref"], key="derive-t2-d3-0001")
    assert d3["base"] == {"scenario_ref": s2["scenario_ref"]}
    assert d3["base_identity"]["kind"] == "candidate" and d3["base_identity"]["candidate_ref"] == cand_ref
    assert d3["derivation"]["carried"] == 2 and d3["derivation"]["skipped"] == []
    assert task_by_op(d3, op1_ref)["machine_ref"] == case.ref("machine", "M3")
    assert task_by_op(d3, op2_ref)["machine_ref"] == case.ref("machine", "M1")

    reread_d3 = read_draft(case.conn, d3["draft_ref"])
    assert reread_d3["base_identity"]["kind"] == "candidate" and reread_d3["base_identity"]["candidate_ref"] == cand_ref

    _, v1 = run_and_adopt(case, "t2-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)
    od1 = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="derive-t2-od1-001")
    od1 = move(case, od1, op1_ref, machine="M3", operator="O3", start="2026-09-10T13:00:00", key="derive-t2-ochg-01")
    os1 = save_scenario(case.conn, od1, "正式一代方案", "derive-t2-os1-001")
    od2 = create(case, scenario_ref=os1["scenario_ref"], key="derive-t2-od2-001")
    od2 = move(case, od2, op2_ref, machine="M1", operator="O1", start="2026-09-10T13:00:00", key="derive-t2-ochg-02")
    os2 = save_scenario(case.conn, od2, "正式二代方案", "derive-t2-os2-001")
    od3 = create(case, scenario_ref=os2["scenario_ref"], key="derive-t2-od3-001")
    assert od3["base"] == {"scenario_ref": os2["scenario_ref"]}
    assert od3["base_identity"]["plan_ref"] == v1["plan_ref"]
    assert od3["derivation"]["carried"] == 2
    assert task_by_op(od3, op1_ref)["machine_ref"] == case.ref("machine", "M3")
    assert task_by_op(od3, op2_ref)["machine_ref"] == case.ref("machine", "M1")


def test_replay_skips_wip_protected_and_excludes_execution_anchors(trial_case):
    """T4 测试 3（Batch 5 在制保护与执行锚排除）：续占工序与暂停释放时刻前的编辑均跳过并写明原因，
    未开工工序照常沿用；带建稿执行锚的行不被当作手调重放。"""
    case = trial_case
    batch_command(case, "B1", quantity=100)
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=3)
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.batch("B3", quantity=3)
    b3_op = case.operation("B3", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    _, v1 = run_and_adopt(
        case, "t3-v1", "B1", "B2", "B3", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0)
    )
    op1_ref, op2_ref, op3_ref = op_ref(case.conn, case.op_id), op_ref(case.conn, b2_op), op_ref(case.conn, b3_op)

    d1 = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="derive-t3-d1-0001")
    d1 = move(case, d1, op1_ref, machine="M1", operator="O1", start="2026-09-10T09:00:00", key="derive-t3-chg-b101")
    d1 = move(case, d1, op2_ref, machine="M2", operator="O2", start="2026-09-10T11:00:00", key="derive-t3-chg-b201")
    d1 = move(case, d1, op3_ref, machine="M3", operator="O3", start="2026-09-10T13:00:00", key="derive-t3-chg-b301")
    s1 = save_scenario(case.conn, d1, "在制前调整", "derive-t3-s1-0001")

    report_internal(case, v1["version"], case.op_id, 60, start="2026-09-10T08:00:00", end="2026-09-10T10:00:00", hours=2.0, machine="M1", operator="O1")
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 10, 0)).register_pause(
        op1_ref, {"reason": "紧急让机", "declared_operator": "班长"}, request_key="derive-t3-pause-b1"
    )["result"] == "committed"

    report_internal(case, v1["version"], b2_op, 1, start="2026-09-10T08:00:00", end="2026-09-10T09:00:00", hours=1.0, machine="M2", operator="O2")
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: NOW).set_finish_estimate(
        op2_ref, {"estimated_finish_at": "2026-09-10T15:00:00", "declared_operator": "班长"}, request_key="derive-t3-eta-b2"
    )["result"] == "committed"

    d2 = create(case, scenario_ref=s1["scenario_ref"], key="derive-t3-d2-0001")
    deriv = d2["derivation"]
    assert deriv["carried"] == 1
    skipped_by_op = {item["operation_ref"]: item for item in deriv["skipped"]}
    assert set(skipped_by_op) == {op1_ref, op2_ref}
    assert "B1" in skipped_by_op[op1_ref]["label"] and "暂停" in skipped_by_op[op1_ref]["reason"]
    assert "B2" in skipped_by_op[op2_ref]["label"] and "连续占机" in skipped_by_op[op2_ref]["reason"]
    assert task_by_op(d2, op3_ref)["start"] == "2026-09-10T13:00:00"
    assert task_by_op(d2, op2_ref)["start"] == "2026-09-10T09:00:00"

    # d2 中 B2 带建稿执行锚（wip_continuation），其 current != original.arrangement，保存后再派生时不被当作手调重放
    s2 = save_scenario(case.conn, d2, "带执行锚方案", "derive-t3-s2-0001")
    d3 = create(case, scenario_ref=s2["scenario_ref"], key="derive-t3-d3-0001")
    assert d3["derivation"]["carried"] == 1 and d3["derivation"]["skipped"] == []
    assert task_by_op(d3, op3_ref)["start"] == "2026-09-10T13:00:00"


def test_replay_skips_whole_merged_external_group_when_one_member_fails(trial_case):
    """T4 测试 3（合并外协组整组原子跳过）：组内 2~4 道均被手调，现场第 2 道出现部分外协报工导致无法沿用时，
    第 3、4 道也不重放并记“同组有工序不能沿用”，组外第 5 道照常沿用。"""
    case = trial_case
    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute(
        "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
        "VALUES ('G','P1',2,4,'merged',86400000000,'S1')"
    )
    for seq, unit_us in ((1, HOUR_US), (5, HOUR_US // 3)):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) VALUES ('P1',?,'T1','Turning','internal',0,?)", (seq, unit_us))
    for seq in (2, 3, 4):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,setup_us,unit_us) VALUES ('P1',?,'T1','Turning','external','S1','G',0,0)", (seq,))
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    ops = tuple(sync_operations(case, "B1", "derive-grp-sync-01"))
    _, v1 = run_and_adopt(case, "grp-v1", "B1", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    op_refs = [op_ref(case.conn, op_id) for op_id in ops]

    d = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="derive-grp-d1-01")
    orig_seq3_start, orig_seq4_start = task_by_op(d, op_refs[2])["start"], task_by_op(d, op_refs[3])["start"]
    for idx in (1, 2, 3):
        d = move(case, d, op_refs[idx], machine=None, operator=None, start="2026-09-10T11:00:00", key=f"derive-grp-chg-{idx}")
    d = move(case, d, op_refs[4], machine="M2", operator="O2", start="2026-09-14T08:00:00", key="derive-grp-chg-5")
    saved = save_scenario(case.conn, d, "合并外协组调整", "derive-grp-save-01")
    assert case.command("create", case.task(v1["version"], ops[1]),
                        case.external_values(1, actual_start="2026-09-09T11:00:00", actual_end="2026-09-10T10:30:00"))["result"] == "committed"

    derived = create(case, scenario_ref=saved["scenario_ref"], key="derive-grp-d2-01")
    deriv = derived["derivation"]
    skipped_by_op = {item["operation_ref"]: item for item in deriv["skipped"]}
    assert deriv["carried"] == 1 and set(skipped_by_op) == {op_refs[1], op_refs[2], op_refs[3]}
    assert "同组有工序不能沿用" in skipped_by_op[op_refs[2]]["reason"] and "同组有工序不能沿用" in skipped_by_op[op_refs[3]]["reason"]
    assert task_by_op(derived, op_refs[2])["start"] == orig_seq3_start and task_by_op(derived, op_refs[3])["start"] == orig_seq4_start
    assert task_by_op(derived, op_refs[4])["start"] == "2026-09-14T08:00:00" and task_by_op(derived, op_refs[4])["machine_ref"] == case.ref("machine", "M2")


def test_derive_from_scenario_with_blocker_succeeds(trial_case):
    """T4 测试 5：含 blocker（如资源重叠）的方案仍可另起草稿，不经采用门槛拦阻。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "t5-v1", "B1", "B2", start_date="2026-09-09", evaluated_at=NOW)
    op2_ref = op_ref(case.conn, op2)

    d = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="derive-t5-root-0001")
    assert d["validation"]["constraints_status"] == "valid"
    d = move(case, d, op2_ref, machine="M1", operator="O1", start="2026-09-09T08:00:00", key="derive-t5-overlap-01")
    assert d["validation"]["constraints_status"] == "blocked"
    saved = save_scenario(case.conn, d, "带冲突方案", "derive-t5-save-0001")

    derived = create(case, scenario_ref=saved["scenario_ref"], key="derive-t5-child-0001")
    assert derived["derivation"]["carried"] == 1 and derived["derivation"]["skipped"] == []
    assert derived["validation"]["constraints_status"] == "blocked"
    assert any(item["code"] == "machine_overlap" for item in derived["validation"]["issues"])


def test_derive_and_refresh_skipped_labels_distinguish_split_pieces(trial_case):
    """R9-A9：同批 A/B 两分件在派生（derive）与按现场刷新（refresh）时未能沿用调整，skipped 标签分别显示分件 A / 分件 B。"""
    case = trial_case
    batch_command(case, "B1", quantity=1)
    case.batch("B2", quantity=2)
    op_a = case.operation("B2", seq=1, piece_id="A", op_code="B2-A", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op_b = case.operation("B2", seq=1, piece_id="B", op_code="B2-B", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "piece-skip-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)
    op1_ref, op_a_ref, op_b_ref = op_ref(case.conn, case.op_id), op_ref(case.conn, op_a), op_ref(case.conn, op_b)

    d1 = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="piece-skip-d1-01")
    d1 = move(case, d1, op1_ref, machine="M1", operator="O1", start="2026-09-10T13:00:00", key="piece-skip-chg-01")
    d1 = move(case, d1, op_a_ref, machine="M2", operator="O2", start="2026-09-10T13:00:00", key="piece-skip-chg-02")
    d1 = move(case, d1, op_b_ref, machine="M3", operator="O3", start="2026-09-10T13:00:00", key="piece-skip-chg-03")
    saved = save_scenario(case.conn, d1, "双分件调整方案", "piece-skip-save-01")

    report_internal(case, v1["version"], op_a, 1, start="2026-09-10T08:00:00", end="2026-09-10T09:00:00", hours=1.0, machine="M2", operator="O2")
    report_internal(case, v1["version"], op_b, 1, start="2026-09-10T08:00:00", end="2026-09-10T09:00:00", hours=1.0, machine="M3", operator="O3")

    derived = create(case, scenario_ref=saved["scenario_ref"], key="piece-skip-derive-01")
    assert derived["derivation"]["carried"] == 1
    derive_skipped = {item["operation_ref"]: item for item in derived["derivation"]["skipped"]}
    assert set(derive_skipped) == {op_a_ref, op_b_ref}
    assert derive_skipped[op_a_ref]["label"] == "B2（分件 A）第1道（Turning）"
    assert derive_skipped[op_b_ref]["label"] == "B2（分件 B）第1道（Turning）"

    _, v2 = run_and_adopt(case, "piece-skip-v2", "B1", start_date="2026-09-11", evaluated_at=NOW)
    svc = service(case.conn)
    refresh_prev = svc.preview_refresh(d1["draft_ref"])
    assert refresh_prev["baseline"]["version"] == v2["version"] and refresh_prev["derivation"]["carried"] == 1
    refresh_skipped = {item["operation_ref"]: item for item in refresh_prev["derivation"]["skipped"]}
    assert set(refresh_skipped) == {op_a_ref, op_b_ref}
    assert refresh_skipped[op_a_ref]["label"] == "B2（分件 A）第1道（Turning）"
    assert refresh_skipped[op_b_ref]["label"] == "B2（分件 B）第1道（Turning）"
    refreshed = svc.refresh(d1["draft_ref"], {}, refresh_prev["write_context"]["write_token"], "piece-skip-ref-01")
    assert refreshed["result"] == "committed", refreshed
    assert read_draft(case.conn, refreshed["data"]["draft_ref"])["derivation"] == refresh_prev["derivation"]


def test_historical_point_now_positive_work_drags_and_replays_on_its_current_work(trial_case):
    """A-01：正式计划 V1 把 B2 的零工时自制工序（3 件，M2/O2）排成点；撤出 B2，经公开工序维护把单件工时改为 1 小时
    （永久工序身份不变），再采用只排 B1 的 V2，从历史 V1 建稿。V1 的点见证只证明原安排，当前侧按现在的 3 小时正工时
    估时：班表 08:00–16:00 下拖到 09:00 成 09:00–12:00；再拖到 07:00 保留 07:00、按日历估到 11:00 完工，核对报
    calendar_duration_conflict 而不是拒为点冲突。保存 09:00 那次调整，把 O2 当天个人班表改为 10:00–16:00 再派生：
    净调照常沿用（carried=1），按正工时估到 13:00 并进入正常核对。"""
    case = trial_case
    case.batch("B2")
    point = case.operation("B2", setup_us=0, unit_us=0, machine_id="M2", operator_id="O2")
    case.conn.commit()
    _, v1 = run_and_adopt(case, "a01-v1", "B1", "B2", start_date="2026-09-09")
    target = op_ref(case.conn, point)
    assert case.conn.execute(
        "SELECT is_point_event FROM Schedule WHERE version=? AND op_id=?", (v1["version"], point)
    ).fetchone()[0] == 1
    withdraw_batch(case.conn, "B2")
    response = post(batch_route_client(case.conn), "operation_update",
                    {"operation_ref": target, "fields": {"unit_hours": 1}},
                    key="a01-point-hours-0001", ref=case.ref("batch", "B2"))
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    assert op_ref(case.conn, point) == target
    run_and_adopt(case, "a01-v2", "B1", start_date="2026-09-09")

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="a01-point-create-0001")
    original = task_by_op(draft, target)["original"]
    assert original["start"] == original["end"] and original["event_kind"] == "point", original
    moved = move(case, draft, target, machine="M2", operator="O2", start="2026-09-10T09:00:00", key="a01-point-move-0001")
    task = task_by_op(moved, target)
    assert (task["start"], task["end"], task["hours"]["total_hours"]) == ("2026-09-10T09:00:00", "2026-09-10T12:00:00", 3)
    saved = save_scenario(case.conn, moved, "历史点改正工时", "a01-point-save-0001")

    off_shift = move(case, moved, target, machine="M2", operator="O2", start="2026-09-10T07:00:00",
                     key="a01-point-move-0002")
    task = task_by_op(off_shift, target)
    assert (task["start"], task["end"]) == ("2026-09-10T07:00:00", "2026-09-10T11:00:00")
    task_codes = {item["code"] for item in off_shift["validation"]["issues"] if item.get("task_ref") == task["task_ref"]}
    assert "calendar_duration_conflict" in task_codes and "point_calendar_conflict" not in task_codes, task_codes

    case.conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
        "VALUES ('O2','2026-09-10','workday',10000,'yes','yes','[{\"start\":\"10:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    case.conn.commit()
    derived = create(case, scenario_ref=saved["scenario_ref"], key="a01-point-derive-0001")
    assert (derived["derivation"]["carried"], derived["derivation"]["skipped"]) == (1, []), derived["derivation"]
    task = task_by_op(derived, target)
    assert (task["start"], task["end"]) == ("2026-09-10T09:00:00", "2026-09-10T13:00:00")
    task_codes = {item["code"] for item in derived["validation"]["issues"] if item.get("task_ref") == task["task_ref"]}
    assert "calendar_duration_conflict" in task_codes, derived["validation"]
