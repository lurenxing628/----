"""合并外协组的周期证据：建稿按组周期固定的成员，只要这次核对的现场仍能证明这个组的实际周期，就一直按这个周期定型。

组外后道按现场组周期的终点受约束；后来按同一周期报齐、或只报了一部分的成员仍随组固定；建稿之后整批结案的批次，
原组锚成员按结案的组周期固定。旧稿重读与保存后方案重开读到同样的结论。"""

from contextlib import nullcontext
from datetime import date, datetime
from typing import NamedTuple

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts import eval_frame
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial import effort as trial_effort
from core.services.workbench.trial import topology as trial_topology
from core.services.workbench.trial import validation as trial_validation
from core.services.workbench.trial.adoption import WorkbenchTrialAdoptionService
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption
from tests.workbench.trial_adoption_support import op_ref, set_shift
from tests.workbench.trial_support import (
    NOW,
    change,
    changed,
    create,
    read_draft,
    record_template_births,
    service,
    settle_part_template,
    sync_operations,
    written_draft,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case
from web.routes.workbench.write_context import admit_write_context, issue_write_context

#: 第 2 道外协实际送出与回厂的时刻，也是整组的实际周期。
CYCLE = ("2026-09-09T11:00:00", "2026-09-10T10:30:00")


class GroupDraft(NamedTuple):
    version: int
    #: 按工序号 1～5 的工序编号：第 1 道车削，第 2～4 道合并外协组 G，第 5 道车削。
    ops: tuple
    #: 第 2 道的完工报工。
    second_report: dict
    draft: dict


def _group_route(case, internal=((1, HOUR_US), (5, HOUR_US // 3))):
    """P1 的工艺：第 1 道车削 3 小时，第 2～4 道送同一供应商的合并外协组 G（周期 1 天），第 5 道车削 1 小时（``internal``
    是各车削工序的工序号与单件工时）；B1 原有的第 1 道生于这份工艺、与它一致，经公开的批次工序同步原样保留，其余按模板
    新建；返回按工序号排列的工序编号。"""
    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
                      "VALUES ('G','P1',2,4,'merged',86400000000,'S1')")
    for seq, unit_us in internal:
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us)"
                          " VALUES ('P1',?,'T1','Turning','internal',0,?)", (seq, unit_us))
    for seq in (2, 3, 4):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,"
                          "ext_group_id,setup_us,unit_us) "
                          "VALUES ('P1',?,'T1','Turning','external','S1','G',0,0)", (seq,))
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    return tuple(sync_operations(case, "B1", "group-cycle-sync-0001"))


def _adopted_plan(case, start_date):
    """按 B1 真实排产（从 ``start_date`` 排起）并经公开候选采用成为正式计划，返回版本号。"""
    accepted = case.accept(key="group-cycle-run-00000001", settings=case.settings("B1", start_date=start_date))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run is not None and run["state"] == "complete", run
    ref = run["candidates"][0]["candidate_ref"]
    checked = candidate_adoption(case.conn).preview(ref)
    assert checked["validation"]["can_adopt"], checked["validation"]
    adopted = candidate_adoption(case.conn).adopt(ref, checked["write_context"]["write_token"],
                                                  "group-cycle-adopt-00000001", INTENT)
    assert adopted["result"] == "committed", adopted
    return adopted["data"]["official_plan"]["version"]


def _report(case, version, op_id, payload):
    """经公开报工给这一版正式计划里的工序登记一笔报工。"""
    outcome = case.command("create", case.task(version, op_id), payload)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["rows"][-1]


def _external(case, version, op_id, quantity, start, end):
    """外协报工只填起止与数量。"""
    return _report(case, version, op_id, case.external_values(quantity, actual_start=start, actual_end=end))


def _group_draft(case, start_date="2026-09-09"):
    """第 1 道 9 月 9 日 08:00–11:00 在 M1/O1 报齐、第 2 道按 ``CYCLE`` 报齐后，从正式计划建稿：第 2 道按自己的完工实绩
    固定，未报的第 3、4 道随组按同一实际周期固定。"""
    ops = _group_route(case)
    version = _adopted_plan(case, start_date)
    case.command("create", case.task(version, ops[0]), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=3))
    second = _external(case, version, ops[1], 3, *CYCLE)
    draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="group-cycle-draft-0001")
    anchors = {task["sequence"]: (task["execution_anchor"]["basis"], task["start"], task["end"])
               for task in draft["tasks"] if task["sequence"] in (2, 3, 4)}
    assert anchors == {2: ("completed_actuals", *CYCLE), 3: ("merged_external_actuals", *CYCLE),
                       4: ("merged_external_actuals", *CYCLE)}
    return GroupDraft(version, ops, second, draft)


def _task(data, sequence):
    return next(task for task in data["tasks"] if task["batch_id"] == "B1" and task["sequence"] == sequence)


def _task_issues(data, sequence):
    task_ref = _task(data, sequence)["task_ref"]
    return [item["code"] for item in data["validation"]["issues"] if item.get("task_ref") == task_ref]


def _changes(data):
    """各道工序（按工序号）任务的 ``(changed, change_kind, machine_change_pending)``、批次影响行的
    ``(op_changed, machine_change_count)`` 与对比汇总的 ``(changed_operations, moved_operations)``。"""
    return (
        {task["sequence"]: (task["changed"], task["change_kind"], task["machine_change_pending"]) for task in data["tasks"]},
        {row["batch_id"]: (row["op_changed"], row["machine_change_count"]) for row in data["impacts"]},
        (data["comparison"]["changed_operations"], data["comparison"]["moved_operations"]),
    )


def _reread_and_reopened(case, draft, key):
    """旧稿重读与保存后方案重开两处的结果。"""
    reread = read_draft(case.conn, draft["draft_ref"])
    svc = service(case.conn)
    saved = svc.save(draft["draft_ref"], {"name": "Group cycle " + key}, reread["write_context"]["write_token"],
                     "group-cycle-save-" + key)
    return reread, written_scenario(svc, saved)


def test_delayed_group_cycle_bounds_its_outside_successor_by_the_live_cycle_end(trial_case):
    """正式计划把整组排在 9 月 9 日 11:00 至 10 日 11:00。试调把第 5 道挪到 9 月 10 日 10:40，紧跟组周期 10:30 的终点；
    之后第 2 道回厂时刻更正为 10:50，现场仍证明同一组的周期，只是终点变了。第 3、4 道仍随组固定，按现场组周期终点 10:50
    约束组外后道：第 5 道报 precedence_violation，重读与保存后方案重开都一样；随组固定的成员另报锚过期。第 2～4 道与正式
    计划的周期不同，计实绩变化，连同试调挪动的第 5 道共 4 道。再把回厂更正回正式计划的 11:00：现场组周期与正式计划相同，
    第 2～4 道都回到未变，只剩第 5 道；重开按保存时的组周期判定，与重读的变更、账单逐项相同。"""
    case = trial_case
    group = _group_draft(case)
    assert {(_task(group.draft, sequence)["original"]["start"], _task(group.draft, sequence)["original"]["end"])
            for sequence in (2, 3, 4)} == {("2026-09-09T11:00:00", "2026-09-10T11:00:00")}
    fifth = next(index for index, task in enumerate(group.draft["tasks"]) if task["sequence"] == 5)
    moved = changed(case, group.draft, task=fifth, start="2026-09-10T10:40:00", machine="M2", operator="O2",
                    key="group-cycle-change-0001")
    assert moved["validation"]["issues"] == [], moved["validation"]
    report = group.second_report
    corrected = case.command("correct", report["report_ref"], {
        "original_revision_ref": report["revision_ref"], "actual_end": "2026-09-10T10:50:00",
        "reason": "外协实际 10:50 才回厂"})
    assert corrected["result"] == "committed", corrected

    edit, actual, same = (True, "trial_edit", False), (True, "execution_change", False), (False, "unchanged", False)
    for data in _reread_and_reopened(case, moved, "delayed"):
        assert [(item["task_ref"], item["related_task_ref"]) for item in data["validation"]["issues"]
                if item["code"] == "precedence_violation"] == [(_task(data, 5)["task_ref"], _task(data, 4)["task_ref"])]
        for sequence in (3, 4):
            assert _task_issues(data, sequence) == ["scenario_execution_anchor_outdated"], data["validation"]
        assert _changes(data) == ({1: same, 2: actual, 3: actual, 4: actual, 5: edit}, {"B1": (4, 0)}, (4, 0))

    on_plan = case.command("correct", report["report_ref"], {
        "original_revision_ref": corrected["data"]["rows"][0]["revision_ref"], "actual_end": "2026-09-10T11:00:00",
        "reason": "外协按计划 11:00 回厂"})
    assert on_plan["result"] == "committed", on_plan
    for data in _reread_and_reopened(case, moved, "on-plan"):
        assert [(item["task_ref"], item["related_task_ref"]) for item in data["validation"]["issues"]
                if item["code"] == "precedence_violation"] == [(_task(data, 5)["task_ref"], _task(data, 4)["task_ref"])]
        assert _changes(data) == ({1: same, 2: same, 3: same, 4: same, 5: edit}, {"B1": (1, 0)}, (1, 0))


def test_group_member_reported_later_at_the_same_cycle_stays_fixed_with_its_group(trial_case):
    """建稿时随组固定的第 3 道之后按同一周期报齐：它仍随组固定，不按外协标准周期重算，重读与保存后方案重开都不报
    calendar_duration_conflict 或锚过期。"""
    case = trial_case
    group = _group_draft(case)
    _external(case, group.version, group.ops[2], 3, *CYCLE)

    for data in _reread_and_reopened(case, group.draft, "same-cycle"):
        for sequence in (2, 3, 4):
            assert _task_issues(data, sequence) == [], data["validation"]


def test_group_member_partly_reported_later_only_reports_its_unproven_anchor(trial_case):
    """建稿时随组固定的第 3 道之后在共同开工时刻报了 1/3（这笔的结束时刻不是整道完工），第 2 道仍证明原周期：第 3 道只报
    execution_anchor_unproven，不连带锚过期与 calendar_duration_conflict。"""
    case = trial_case
    group = _group_draft(case)
    _external(case, group.version, group.ops[2], 1, CYCLE[0], "2026-09-10T10:00:00")

    for data in _reread_and_reopened(case, group.draft, "partial"):
        assert _task_issues(data, 3) == ["execution_anchor_unproven"], data["validation"]
        assert _task_issues(data, 4) == [], data["validation"]


def test_group_anchored_members_of_a_batch_closed_out_since_keep_the_closed_out_cycle(trial_case):
    """来源排产从 9 月 12 日排起，建稿时第 2 道已按 ``CYCLE`` 报齐，第 3、4 道随组固定；之后第 3、4 道按同一周期报齐，
    第 5 道 9 月 10 日报齐，整批在来源起日前完工结案。原组锚成员按结案的组周期固定，旧稿重读不报
    calendar_duration_conflict 或锚过期。"""
    case = trial_case
    group = _group_draft(case, start_date="2026-09-12")
    for op_id in group.ops[2:4]:
        _external(case, group.version, op_id, 3, *CYCLE)
    _report(case, group.version, group.ops[4], case.values(
        3, actual_start="2026-09-10T11:00:00", actual_end="2026-09-10T12:00:00", effective_processing_hours=1,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))

    reread = read_draft(case.conn, group.draft["draft_ref"])
    for sequence in (3, 4):
        assert _task_issues(reread, sequence) == [], reread["validation"]


def test_unarranged_merged_group_same_cycle_avoids_false_precedence_and_bounds_outside_predecessor(trial_case):
    """A03 回归：第 1 道自制（07:00–08:00），第 2～4 道属同一合并外协组 G，第 3 道缺料致整组未排。
    从候选建稿后给第 2、4 道登记相同送回厂时间（08:30–次日 10:00），草稿 GET / 保存 / 重开 / 采用预检均不误报
    precedence_violation；将组外第 1 道拖晚至 09:00 完工时，顺延报 422 cascade_blocked，不顺延则对无槽首开同组准确报
    precedence_violation（指向第 1 道）。"""
    case = trial_case
    set_shift(case.conn, "07:00", "18:00")
    ops = _group_route(case)
    case.conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (HOUR_US // 3, ops[0]))
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()

    version = _adopted_plan(case, "2026-09-09")
    b1_ref, op3_ref = case.ref("batch", "B1"), op_ref(case.conn, ops[2])
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=b1_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            b1_ref,
            normalize_material_changes(
                {
                    "removed_keys": [],
                    "rows": [
                        {
                            "row_key": None,
                            "material_ref": case.ref("material", "STEEL"),
                            "required_quantity": 3,
                            "available_quantity": 0,
                            "operation_ref": op3_ref,
                            "arrivals": [],
                        }
                    ],
                }
            ),
        )

    accepted = case.accept(
        key="a03-unarr-merged-run-0001",
        settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-25", material_strategy="stage"),
    )
    run = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 7, 0), solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run is not None and run["state"] == "partial", run
    draft = create(case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key="a03-unarr-draft-0001")
    task_1, = draft["tasks"]
    assert (task_1["sequence"], task_1["start"], task_1["end"]) == (1, "2026-09-09T07:00:00", "2026-09-09T08:00:00")
    assert {item["sequence"] for item in draft["unplanned_operations"]} >= {2, 3, 4}

    same_cycle = ("2026-09-09T08:30:00", "2026-09-10T10:00:00")
    _external(case, version, ops[1], 3, *same_cycle)
    _external(case, version, ops[3], 3, *same_cycle)

    adopter = WorkbenchTrialAdoptionService(
        case.conn,
        integration_enabled=True,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=lambda: NOW,
    )
    reread, saved = _reread_and_reopened(case, draft, "a03-ok")
    preview = adopter.preview(saved["scenario_ref"])
    for view in (reread, saved, preview):
        assert [i for i in view["validation"]["issues"] if i["code"] == "precedence_violation"] == [], view["validation"]

    late_payload = {
        "task_ref": task_1["task_ref"],
        "machine_ref": task_1["machine_ref"],
        "operator_ref": task_1["operator_ref"],
        "start": "2026-09-09T08:00:00",
    }
    with pytest.raises(WorkbenchCommandRejected) as exc:
        service(case.conn).change(
            draft["draft_ref"],
            {**late_payload, "cascade_downstream": True},
            reread["write_context"]["write_token"],
            "a03-cascade-blk-01",
        )
    assert (exc.value.code, exc.value.status) == ("cascade_blocked", 422)

    moved = written_draft(service(case.conn), service(case.conn).change(
        draft["draft_ref"],
        {**late_payload, "cascade_downstream": False},
        reread["write_context"]["write_token"],
        "a03-late-chg-0001",
    ))
    reread_late, saved_late = _reread_and_reopened(case, moved, "a03-late")
    preview_late = adopter.preview(saved_late["scenario_ref"])
    saved_t1_ref = _task(saved_late, 1)["task_ref"]
    for view, expected_ref in (
        (moved, _task(moved, 1)["task_ref"]),
        (reread_late, _task(reread_late, 1)["task_ref"]),
        (saved_late, saved_t1_ref),
        (preview_late, saved_t1_ref),
    ):
        prec = [i for i in view["validation"]["issues"] if i["code"] == "precedence_violation"]
        assert len(prec) == 2, view["validation"]
        assert {i["batch_id"] for i in prec} == {"B1"}
        assert {i["related_task_ref"] for i in prec} == {expected_ref}
        assert any("第2道" in i["message"] for i in prec) and any("第4道" in i["message"] for i in prec)


def test_plain_draft_get_skips_source_predecessors_and_reuses_normalized_slot_work_cache(trial_case, monkeypatch):
    """Non-A #1 + #4 计数回归：普通全有槽、无缺口、无无槽首开草稿 GET 调 source_predecessors 为 0 次；
    未报工 3 件候选行（未改与移动后）及暂停余段行单次投影均仅调 1 次 prepare_slot_work。"""
    case = trial_case
    accepted = case.accept(
        key="perf-cache-run-0001", settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")
    )
    run = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 7, 0), solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run is not None and run["state"] == "complete", run
    cand_ref = run["candidates"][0]["candidate_ref"]
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="perf-cache-draft-0001")

    pred_calls = 0
    prep_calls = 0
    orig_preds = trial_topology.source_predecessors
    orig_prep = trial_effort.prepare_slot_work

    def counting_preds(*args, **kwargs):
        nonlocal pred_calls
        pred_calls += 1
        return orig_preds(*args, **kwargs)

    def counting_prep(*args, **kwargs):
        nonlocal prep_calls
        prep_calls += 1
        return orig_prep(*args, **kwargs)

    monkeypatch.setattr(trial_topology, "source_predecessors", counting_preds)
    monkeypatch.setattr(trial_validation, "source_predecessors", counting_preds)
    monkeypatch.setattr(trial_effort, "prepare_slot_work", counting_prep)

    # 1) 未改候选 3 件行单次 GET：0 次构前序图，1 次 prepare_slot_work（[None, 3] 归一化命中同一键）
    plain = read_draft(case.conn, draft["draft_ref"])
    assert plain["tasks"][0]["hours"]["quantity"] == 3
    assert pred_calls == 0 and prep_calls == 1

    # 2) 移动候选行后：改稿核对与再次 GET 均 0 次构前序图、1 次 prepare_slot_work
    pred_calls = prep_calls = 0
    receipt = change(case, plain, start="2026-09-09T12:00:00", key="perf-cache-chg-0001")
    assert receipt["result"] == "committed", receipt
    assert pred_calls == 0 and prep_calls == 1

    pred_calls = prep_calls = 0
    after_move = read_draft(case.conn, draft["draft_ref"])
    assert after_move["tasks"][0]["hours"]["quantity"] == 3
    assert pred_calls == 0 and prep_calls == 1

    # 3) 暂停余段行：单次草稿 GET 中校验、暂停余段账本与展示共享同一缓存（1 次 prepare_slot_work，0 次构前序图）
    checked = candidate_adoption(case.conn).preview(cand_ref)
    adopted = candidate_adoption(case.conn).adopt(
        cand_ref, checked["write_context"]["write_token"], "perf-cache-adopt-0001", INTENT
    )
    assert adopted["result"] == "committed", adopted
    version = adopted["data"]["official_plan"]["version"]
    _report(
        case,
        version,
        case.op_id,
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
        ),
    )
    paused_res = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 9, 0)).register_pause(
        op_ref(case.conn, case.op_id),
        {"reason": "临时让机", "declared_operator": "班长"},
        request_key="perf-cache-pause-0001",
    )
    assert paused_res["result"] == "committed", paused_res
    paused_draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="perf-cache-paused-draft-0001")

    pred_calls = prep_calls = 0
    paused_get = read_draft(case.conn, paused_draft["draft_ref"])
    assert paused_get["tasks"][0]["hours"]["total_hours"] == pytest.approx(2.0)
    assert paused_get["operation_effort"]["items"][0]["slot_quantity"] == 2
    assert pred_calls == 0 and prep_calls == 1


def _move(case, draft, sequence, start, *, cascade, key):
    task = _task(draft, sequence)
    payload = {
        "task_ref": task["task_ref"],
        "machine_ref": task["machine_ref"],
        "operator_ref": task["operator_ref"],
        "start": start,
        "cascade_downstream": cascade,
    }
    svc = service(case.conn)
    return written_draft(svc, svc.change(draft["draft_ref"], payload, draft["write_context"]["write_token"], key))


def test_merged_group_rejoin_cascade_is_symmetric_for_fourth_vs_second_member(trial_case):
    """R5-A2 回归 1：先单拖第 4 道再推第 1 道顺延与先单拖第 2 道再推第 1 道顺延，整组重聚后第 2～5 道起止完全一致；
    第 5 道受保护时两条路径均原子返回 422 cascade_blocked。"""
    case = trial_case
    ops = _group_route(case)
    version = _adopted_plan(case, "2026-09-09")

    def _run_rejoin(tag, pre_drag_seq):
        draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key=f"sym-rejoin-draft-{tag}")
        split = _move(case, draft, pre_drag_seq, "2026-09-10T08:00:00", cascade=False, key=f"sym-rejoin-split-{tag}")
        return _move(case, split, 1, "2026-09-09T09:00:00", cascade=True, key=f"sym-rejoin-push-{tag}")

    rejoined_from_4 = _run_rejoin("op4", 4)
    rejoined_from_2 = _run_rejoin("op2", 2)
    spans = lambda data: [(_task(data, s)["start"], _task(data, s)["end"]) for s in (2, 3, 4, 5)]
    assert spans(rejoined_from_4) == spans(rejoined_from_2)
    assert spans(rejoined_from_4)[:3] == [("2026-09-10T08:00:00", "2026-09-11T08:00:00")] * 3
    assert spans(rejoined_from_4)[3] == ("2026-09-11T08:00:00", "2026-09-11T09:00:00")
    assert rejoined_from_4["validation"]["constraints_status"] == "valid", rejoined_from_4["validation"]
    assert rejoined_from_2["validation"]["constraints_status"] == "valid", rejoined_from_2["validation"]

    _report(case, version, ops[4], case.values(
        1, actual_start="2026-09-10T11:00:00", actual_end="2026-09-10T11:20:00", effective_processing_hours=1 / 3,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2"),
    ))
    for tag, pre_drag_seq in (("prot-op4", 4), ("prot-op2", 2)):
        draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key=f"sym-rejoin-draft-{tag}")
        split = _move(case, draft, pre_drag_seq, "2026-09-10T08:00:00", cascade=False, key=f"sym-rejoin-split-{tag}")
        with pytest.raises(WorkbenchCommandRejected) as exc:
            _move(case, split, 1, "2026-09-09T09:00:00", cascade=True, key=f"sym-rejoin-block-{tag}")
        assert (exc.value.code, exc.value.status) == ("cascade_blocked", 422)


def test_pure_external_cascade_runs_without_the_work_calendar(trial_case, monkeypatch):
    """P1 只有第 1 道车削与第 2～4 道合并外协组。第 1 道报齐后建稿，勾选顺延把第 2 道拖到 9 月 10 日 08:00：第 1 道已完工
    受保护、不随顺延，准入的行全是外协，顺延按外协周期估时，拖动与写后重读都不读工作日历；第 2 道按一天周期回厂，第 3、4
    道留在原周期，核对报合并外协组拆开。"""
    case = trial_case
    ops = _group_route(case, internal=((1, HOUR_US),))
    version = _adopted_plan(case, "2026-09-09")
    case.command("create", case.task(version, ops[0]), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=3))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="pure-external-cascade-draft")
    group_span = (_task(draft, 3)["start"], _task(draft, 3)["end"])

    work_calendar_reads = []
    real_work = eval_frame.EvalCalendar.work

    def counting_work(calendar):
        work_calendar_reads.append(calendar)
        return real_work.func(calendar)

    monkeypatch.setattr(eval_frame.EvalCalendar, "work", property(counting_work))
    moved = _move(case, draft, 2, "2026-09-10T08:00:00", cascade=True, key="pure-external-cascade-move")
    monkeypatch.undo()
    assert work_calendar_reads == []
    assert (_task(moved, 2)["start"], _task(moved, 2)["end"]) == ("2026-09-10T08:00:00", "2026-09-11T08:00:00")
    assert [(_task(moved, seq)["start"], _task(moved, seq)["end"]) for seq in (3, 4)] == [group_span] * 2
    assert any(item["code"] == "external_group_split" for item in moved["validation"]["issues"]), moved["validation"]


def test_single_member_drag_protects_outside_successor_and_checks_split_group_bound(trial_case):
    """R5-A2 回归 2：第 5 道已实际开工受保护时，勾选顺延把第 2 道拖晚越过第 5 道返回 422 cascade_blocked 且草稿零改；
    不勾顺延拖晚时，除 external_group_split 外第 5 道报 precedence_violation 且 related_task_ref 指向第 2 道。"""
    case = trial_case
    ops = _group_route(case)
    version = _adopted_plan(case, "2026-09-09")
    _report(case, version, ops[4], case.values(
        1, actual_start="2026-09-10T11:00:00", actual_end="2026-09-10T11:20:00", effective_processing_hours=1 / 3,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2"),
    ))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="drag-op2-draft-01")
    orig_op2_start = _task(draft, 2)["start"]

    with pytest.raises(WorkbenchCommandRejected) as exc:
        _move(case, draft, 2, "2026-09-10T08:00:00", cascade=True, key="drag-op2-blk-01")
    assert (exc.value.code, exc.value.status) == ("cascade_blocked", 422)
    unchanged = read_draft(case.conn, draft["draft_ref"])
    assert _task(unchanged, 2)["start"] == orig_op2_start
    assert case.conn.execute("SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)).fetchone()[0] == 1

    moved = _move(case, draft, 2, "2026-09-10T08:00:00", cascade=False, key="drag-op2-split-01")
    issues = moved["validation"]["issues"]
    assert any(i["code"] == "external_group_split" for i in issues), issues
    prec = [(i["task_ref"], i["related_task_ref"]) for i in issues if i["code"] == "precedence_violation"]
    assert prec == [(_task(moved, 5)["task_ref"], _task(moved, 2)["task_ref"])], issues


def test_full_arranged_merged_group_skips_source_predecessors_on_get_and_plan_edit(trial_case, monkeypatch):
    """Non-A #7 计数回归：全有槽含合并外协链草稿在 GET 与顺延 plan_edit 下 source_predecessors 调用次数均为 0。"""
    case = trial_case
    _group_route(case)
    version = _adopted_plan(case, "2026-09-09")
    draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="zero-graph-draft-01")

    pred_calls = 0
    orig_preds = trial_topology.source_predecessors

    def counting_preds(*args, **kwargs):
        nonlocal pred_calls
        pred_calls += 1
        return orig_preds(*args, **kwargs)

    monkeypatch.setattr(trial_topology, "source_predecessors", counting_preds)
    monkeypatch.setattr(trial_validation, "source_predecessors", counting_preds)

    fetched = read_draft(case.conn, draft["draft_ref"])
    assert pred_calls == 0 and fetched["validation"]["constraints_status"] == "valid"

    cascaded = _move(case, fetched, 1, "2026-09-09T09:00:00", cascade=True, key="zero-graph-chg-01")
    assert pred_calls == 0 and cascaded["validation"]["constraints_status"] == "valid"
    assert _task(cascaded, 5)["start"] == "2026-09-10T12:00:00"
