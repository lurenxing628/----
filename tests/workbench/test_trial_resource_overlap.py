"""Trial conflict checks retain ordered evidence without outside/outside work."""

from contextlib import nullcontext
from datetime import date, datetime, timedelta

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_trial import issue
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.run.schedule_occupancy_constraints import scan_resource_overlaps
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_support import candidate_case as candidate_case  # noqa: F401
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import changed, create, read_draft, service
from tests.workbench.trial_support import trial_case as trial_case


def test_overlap_issues_preserve_order_same_operation_exclusion_and_touching_edges():
    start = datetime(2026, 10, 17, 8)

    def interval(left, right, operation, task):
        return start + timedelta(hours=left), start + timedelta(hours=right), operation, task, None if task else "outside"

    intervals = [
        interval(0, 4, "outside-a", None),
        interval(1, 3, "trial-a", "task-a"),
        interval(1, 4, "trial-a", "task-a"),
        interval(2, 5, "outside-b", None),
        interval(4, 6, "trial-b", "task-b"),
    ]
    expected = [
        issue("machine_overlap", "设备安排重叠。", "task-a"),
        issue("machine_overlap", "设备安排重叠。", "task-a"),
        issue("machine_overlap", "设备安排重叠。", "task-a"),
        issue("machine_overlap", "设备安排重叠。", "task-a"),
        issue("machine_overlap", "设备安排重叠。", "task-b"),
    ]
    found = []
    scan_resource_overlaps({("machine", "M1"): list(reversed(intervals))}, found.append)
    assert found == expected


def test_outside_intervals_are_never_paired_with_each_other():
    class Operation:
        def __init__(self, key, *, trial=False):
            self.key, self.trial = key, trial

        def __eq__(self, other):
            assert self.trial or other.trial, "Outside work must not be compared with outside work"
            return self.key == other.key

        def __ne__(self, other):
            assert self.trial or other.trial, "Outside work must not be compared with outside work"
            return self.key != other.key

    start = datetime(2026, 10, 17, 8)
    outside = [(start, start + timedelta(hours=4), Operation(index), None, "outside") for index in range(100)]
    trial = (start + timedelta(hours=4), start + timedelta(hours=5), Operation("trial", trial=True), "task", None)
    found = []
    scan_resource_overlaps({("machine", "unused"): outside, ("machine", "used"): outside + [trial]}, found.append)
    assert found == []


def test_real_production_ended_before_trial_work_is_never_compared():
    class Production:
        def __eq__(self, other):
            raise AssertionError("Real production that ended before trial work must not be compared")

        __ne__ = __eq__

    start = datetime(2026, 10, 17, 8)
    # 1000 段互相重叠的真实生产都在 1000 段互不重叠的试调开始前结束：一次时间扫描不做任何配对比较。
    actual = [(start, start + timedelta(hours=1), Production(), None, "actual") for _ in range(1000)]
    trial = [
        (
            start + timedelta(hours=1, minutes=index),
            start + timedelta(hours=1, minutes=index + 1),
            "trial-" + str(index),
            "task-" + str(index),
            None,
        )
        for index in range(1000)
    ]
    found = []
    scan_resource_overlaps({("machine", "M1"): actual + trial}, found.append)
    assert found == []


def test_a3_outside_paused_remainder_claimed_by_frozen_pause_ref_across_backfilled_report(candidate_case):
    """A3：正式版 v2 按暂停 p1 排出余段预约后，向 v2 补登暂停前班次（p1 仍未关闭）仍保住 v2 余段占用；
    一旦复工并重开新暂停 p2（pause_ref 变更），不再沿用旧 p1 的正式余段预约。"""
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.preflight import PreflightService
    from tests.workbench.run_candidate_adoption_support import INTENT, preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service
    from tests.workbench.run_candidate_support import compute
    from tests.workbench.run_jobs_support import service as run_service
    from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

    case = candidate_case
    case.conn.executescript(
        """
        UPDATE WorkbenchCalendarDefaults SET periods_json='[{"start":"08:00","end":"18:00","day_offset":0}]' WHERE singleton=1;
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
        """
    )
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0.0, unit_hours=0.4 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=5)
    case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_hours=0.0, unit_hours=0.4)
    case.conn.commit()

    # 先在无正式计划时生成只含 B2 的候选，再发布含 B1/B2 的正式计划，使试调只含 B2、B1 留在范围外底盘。
    cand_b2 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 7, 0)).execute(
        case.accept(key="a3-b2-cand-req-0001", settings=case.settings("B2", start_date="2026-09-09", end_date="2026-09-20", hold_window=None))["run_ref"],
        admit_claim=nullcontext(True),
    )["candidates"][0]["candidate_ref"]
    # v1 排 B1(M1/O1) 与 B2(M2/O2)。
    settings = case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20", hold_window=None)
    _, v1_refs = compute(case, settings)
    v1 = adoption_service(case.conn).adopt(v1_refs[0], preview(case, v1_refs[0]), "a3-pause-v1-req-0001", INTENT)["data"]["official_plan"]["version"]
    b1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]

    # B1 报 08:00-09:00 完工 5 件（余 5 件需 2 小时），09:00 登记暂停 p1。
    assert case.command("create", case.task(v1, case.op_id), {
        "actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T09:00:00",
        "completed_quantity": 5, "effective_processing_hours": 1.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })["result"] == "committed"
    p1 = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 9, 0)
    ).register_pause(
        b1_ref,
        {"reason": "让急单", "declared_operator": "调度员"},
        request_key="a3-pause-p1-req-0001",
    )
    assert p1["result"] == "committed", p1

    # v2 在 09:10 排产并采用：B1 暂停余段排在 M1/O1 的 09:00-11:00，并在 v2 甘特图冻结 p1 的 pause_ref。
    t_v2 = datetime(2026, 9, 9, 9, 10)
    pf = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=t_v2)
    assert pf.data["blockers"] == [], pf.data["blockers"]
    input_ref = issue_preflight_input_token(pf)[0]
    rsvc = run_service(case.conn, clock=lambda: t_v2)
    rp = rsvc.preview(admit_preflight_input_token(input_ref), now=t_v2)
    acc = rsvc.accept(input_ref, rp["write_context"]["write_token"], "a3-pause-run-v2-0001")
    comp = WorkbenchRunWorker(case.conn, clock=lambda: t_v2).execute(acc["run_ref"], admit_claim=nullcontext(True))
    assert comp["state"] == "complete", comp
    v2_cand = comp["candidates"][0]["candidate_ref"]
    v2 = adoption_service(case.conn, clock=lambda: t_v2).adopt(
        v2_cand, preview(case, v2_cand, clock=lambda: t_v2), "a3-pause-adopt-v2-0001", INTENT
    )["data"]["official_plan"]["version"]
    b1_v2 = case.conn.execute("SELECT start_time, end_time FROM Schedule WHERE version=? AND op_id=?", (v2, case.op_id)).fetchone()
    assert tuple(b1_v2) == ("2026-09-09T09:00:00", "2026-09-09T11:00:00")

    # 1) 向 v2 补登暂停前 07:00-07:30 班次（recorded_against_plan_ref == v2），p1 未关且 pause_ref 不变：
    #    仅试调 B2 并把 B2 拖到 M1/O1 的 09:30-11:30，仍与范围外 B1 的 v2 正式余段 09:00-11:00 冲突！
    assert case.command("create", case.task(v2, case.op_id), {
        "actual_start": "2026-09-09T07:00:00", "actual_end": "2026-09-09T07:30:00",
        "completed_quantity": 0, "effective_processing_hours": 0.5,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })["result"] == "committed"
    draft1 = create(case, {"base": {"candidate_ref": cand_b2}}, key="a3-trial-create-0001")
    moved1 = changed(case, draft1, start="2026-09-09T09:30:00", machine="M1", operator="O1", key="a3-trial-move-0001")
    codes1 = {item["code"] for item in moved1["validation"]["issues"]}
    assert "machine_overlap" in codes1 and "operator_overlap" in codes1, moved1["validation"]

    # 2) B1 在 11:30 复工报工 11:30-12:00（自动关闭 p1），并在 12:30 重开新暂停 p2（pause_ref 变更）：
    #    v2 冻结的是 p1，不是 p2，旧 09:00-11:00 预约不再占 M1/O1，B2 拖到 09:30-11:30 不再报重叠！
    assert case.command("create", case.task(v2, case.op_id), {
        "actual_start": "2026-09-09T11:30:00", "actual_end": "2026-09-09T12:00:00",
        "completed_quantity": 1, "effective_processing_hours": 0.5,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })["result"] == "committed"
    p2 = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 12, 30)
    ).register_pause(
        b1_ref,
        {"reason": "二次让单", "declared_operator": "调度员"},
        request_key="a3-pause-p2-req-0001",
    )
    assert p2["result"] == "committed", p2
    draft2 = create(case, {"base": {"candidate_ref": cand_b2}}, key="a3-trial-create-0002")
    moved2 = changed(case, draft2, start="2026-09-09T09:30:00", machine="M1", operator="O1", key="a3-trial-move-0002")
    codes2 = {item["code"] for item in moved2["validation"]["issues"]}
    assert not (codes2 & {"machine_overlap", "operator_overlap", "execution_resource_overlap"}), moved2["validation"]


def test_preflight_overlap_short_circuit_blames_each_op_once_and_keeps_active_witness():
    """Perf 2：预检归责短路保证每道归责工序只取首证，且已取证的续占在结束前仍能撞出第二道保留安排。"""
    from core.services.workbench.run.preflight_held import _first_preflight_overlap_conflicts

    t = datetime(2026, 9, 9, 8)
    timelines = {
        ("machine_id", "M1"): (
            (t, t + timedelta(hours=1), 99, True),       # 历史实占撞出续占 10
            (t, t + timedelta(hours=4), 10, False),      # 续占 10（已被历史实占取证，但 08:00-12:00 仍活跃）
            (t + timedelta(hours=1), t + timedelta(hours=2), 20, False),  # 保留安排 20
            (t + timedelta(hours=2), t + timedelta(hours=3), 30, False),  # 保留安排 30
        )
    }
    conflicts = _first_preflight_overlap_conflicts(timelines, held_op_ids=frozenset({20, 30}))
    assert [(c.op_id, c.other_op_id, c.other_is_history) for c in conflicts] == [
        (10, 99, True),
        (20, 10, False),
        (30, 10, False),
    ]


def _operation_ref(case, op_id):
    return case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?", (str(op_id),)
    ).fetchone()[0]


def test_trial_sandbox_releases_deferred_old_reservation_but_keeps_actual_and_adoption_gate(trial_case):
    """T8：参与批次里本次明确待料的未安排工序，在试调沙盘里释放它在最新正式计划里的计划预约；
    但该工序已有报工实占的时段照常冲突，正式采用仍按官方范围覆盖门槛拦下。"""
    case = trial_case
    case.batch("B2")
    waiting = case.operation(batch="B2", setup_hours=0, unit_hours=1)
    waiting_ref = _operation_ref(case, waiting)
    # 最新正式计划 v1 里 B1 占 M1/O1 08:00-11:00，B2 占 M2/O2 08:00-11:00。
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
                "op_id": waiting,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
        ],
    )
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B2")
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=batch_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            batch_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": None,
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 3,
                    "available_quantity": 0,
                    "operation_ref": waiting_ref,
                    "arrivals": [],
                }],
            }),
        )

    # 新排产 B1 + B2（stage）：B1 已安排，B2 的 waiting 参与、未安排、本次明确待料。
    accepted = case.accept(settings=case.settings("B1", "B2", material_strategy="stage"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "partial", run
    candidate_ref = run["candidates"][0]["candidate_ref"]

    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key="t8-deferred-create-01")
    # 把 B1 拖到 M2/O2 08:00-11:00（覆盖 waiting 在 v1 里的旧正式计划预约）：沙盘释放旧预约，不报冲突。
    updated = changed(
        case,
        draft,
        start="2026-09-09T08:00:00",
        machine="M2",
        operator="O2",
        key="t8-deferred-move-01",
    )
    assert {item["code"] for item in updated["validation"]["issues"]} == set()

    # 正式采用照旧按范围覆盖门槛拦下（official_scope_not_covered）。
    saved = service(case.conn).save(
        updated["draft_ref"],
        {"name": "待料释放旧预约方案"},
        updated["write_context"]["write_token"],
        "t8-deferred-save-01",
    )["data"]
    checked = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert "official_scope_not_covered" in {item["code"] for item in checked["validation"]["issues"]}

    # 若 waiting 在 M2/O2 08:00-09:00 已有真实报工实占，新草稿里把 B1 拖进 08:00-11:00 照常报实占冲突；
    # 拖到 09:00-12:00（避开实占、仍覆盖 08:00-11:00 旧计划预约）则无冲突。
    draft2 = create(case, {"base": {"candidate_ref": candidate_ref}}, key="t8-deferred-create-02")
    moved2 = changed(
        case,
        draft2,
        start="2026-09-09T08:00:00",
        machine="M2",
        operator="O2",
        key="t8-deferred-move-02",
    )
    m2, o2 = case.ref("machine", "M2"), case.ref("operator", "O2")
    case.command(
        "create",
        case.task(1, waiting),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1,
            actual_machine_ref=m2,
            actual_operator_ref=o2,
        ),
    )
    with_actual = read_draft(case.conn, moved2["draft_ref"])
    actual_codes = {item["code"] for item in with_actual["validation"]["issues"]}
    assert "execution_resource_overlap" in actual_codes

    after_actual = changed(
        case,
        with_actual,
        start="2026-09-09T09:00:00",
        machine="M2",
        operator="O2",
        key="t8-deferred-move-03",
    )
    after_codes = {item["code"] for item in after_actual["validation"]["issues"]}
    assert {"machine_overlap", "operator_overlap", "execution_resource_overlap"}.isdisjoint(after_codes)


def test_wip_continuation_and_planned_span_dedup_unordered_pair_and_attach_both_drawers(trial_case):
    """B4 Bug 3：分段报工在制续占兼具历史实占段与续占尾段，另一道预约横跨两段时：
    ① 全局 validation['issues'] 按 (code, frozenset({a, b})) 无序去重，各只出 1 条 machine_overlap / operator_overlap；
    ② 对称冲突挂入两端任务的单工序抽屉 task['issues']。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0.0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=3)
    op2 = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_hours=0.0, unit_hours=1.0)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": op2, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        ],
    )
    case.conn.commit()
    # B1 报工 08:00-09:00 完工 1 件，余 1 件仍在制续占（续占尾段 10:00-11:00）。
    m1, o1 = case.ref("machine", "M1"), case.ref("operator", "O1")
    assert case.command(
        "create",
        case.task(1, case.op_id),
        case.values(1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00",
                    effective_processing_hours=1.0, actual_machine_ref=m1, actual_operator_ref=o1),
    )["result"] == "committed"
    # 登记预计完工 11:00，让 B1 在 M1/O1 上同时持有 08:00-09:00 历史实占与 10:00-11:00 在制续占尾段。
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 10, 0)).set_finish_estimate(
        _operation_ref(case, case.op_id),
        {"estimated_finish_at": "2026-09-09T11:00:00", "declared_operator": "调度员"},
        request_key="b4-bug3-wip-est-001",
    )["result"] == "committed"

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="b4-bug3-create-001")
    b2_idx = next(idx for idx, task in enumerate(draft["tasks"]) if task["batch_id"] == "B2")
    # 将 B2（3 小时）拖到 M1/O1 08:30-11:30，同时横跨 B1 的 08:00-09:00 历史实占段与 10:00-11:00 续占尾段。
    moved = changed(
        case, draft, task=b2_idx, start="2026-09-09T08:30:00", machine="M1", operator="O1", key="b4-bug3-move-001"
    )
    by_batch = {task["batch_id"]: task for task in moved["tasks"]}
    t1, t2 = by_batch["B1"]["task_ref"], by_batch["B2"]["task_ref"]

    for code in ("machine_overlap", "operator_overlap"):
        matched = [item for item in moved["validation"]["issues"] if item["code"] == code]
        assert len(matched) == 1, f"{code} must deduplicate unordered pair (A,B)/(B,A): {matched}"
        assert {matched[0]["task_ref"], matched[0]["related_task_ref"]} == {t1, t2}
        # 对称冲突同时挂入两端任务的单工序抽屉。
        assert any(i["code"] == code for i in by_batch["B1"]["issues"])
        assert any(i["code"] == code for i in by_batch["B2"]["issues"])
