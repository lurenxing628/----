"""计划首屏的原安排对照摘要只读原安排的 Schedule 摘要列，数量与按需明细恒等；采用必须覆盖原安排的活跃正式范围，
原安排里有、所选版本里没有的工序只会是采用时整批结案退出的批次。"""

from contextlib import nullcontext
from datetime import datetime

import pytest

from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_plan_scope import PlanReadScope
from core.services.workbench.plan import baseline as baseline_mod
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.plan.read_context import PlanReadContext
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import END, START, publish_official_plan
from tests.workbench.execution_ledger_support import ledger_case as _ledger_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401

MOVED_START, MOVED_END = "2026-09-10T08:00:00", "2026-09-10T10:00:00"
ADDED_START, ADDED_END = "2026-09-10T10:00:00", "2026-09-10T12:00:00"


@pytest.fixture
def versions(ledger_case):
    """原安排 v2：B1（在 M2/O2 上）、B2（在 M1/O1 上）各一道工序；当前 v3：B2 挪到次日、新增 B5。
    B1 在 v2 期间按台账整批完工，v3 从次日起排，B1 结案退出。"""
    case, conn = ledger_case, ledger_case.conn
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator 2')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    conn.executemany("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',1)", (("B2",), ("B5",)))
    ops = {"closed": case.op_id, "moved": case.op("OP2", batch="B2"), "added": case.op("OP5", batch="B5")}

    def row(name, machine="M1", operator="O1", start=START, end=END):
        return {"op_id": ops[name], "machine_id": machine, "operator_id": operator, "start_time": start, "end_time": end}

    publish_official_plan(conn, 2, [row("closed", "M2", "O2"), row("moved")])
    conn.commit()
    case.command(
        "create",
        case.task(2, ops["closed"]),
        case.values(10, actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")),
    )
    publish_official_plan(conn, 3, [row("moved", start=MOVED_START, end=MOVED_END),
                                    row("added", start=ADDED_START, end=ADDED_END)])
    conn.execute("UPDATE Machines SET name='Mill renamed' WHERE machine_id='M2'")
    conn.commit()
    operation_refs = {name: conn.execute("SELECT operation_ref FROM Schedule WHERE op_id=? LIMIT 1", (op,)).fetchone()[0]
                      for name, op in ops.items()}
    return case, operation_refs


def _read(case, scope_range, monkeypatch):
    whole_versions, summary_versions, paged_versions, frozen_projections = [], [], [], []
    schedule_rows = PlanReadContext.schedule_rows
    read_summary = SchedulePlanQueryRepository.read_baseline_summary
    page_pairs = SchedulePlanQueryRepository.page_baseline_pairs
    project_tasks = baseline_mod.project_tasks
    base_ref = case.plan_ref(2)

    def tracked_rows(context, version):
        whole_versions.append(version)
        return schedule_rows(context, version)

    def tracked_summary(repo, *, base_version, selected_version, window, **kwargs):
        summary_versions.append((base_version, selected_version))
        return read_summary(
            repo, base_version=base_version, selected_version=selected_version, window=window, **kwargs
        )

    def tracked_pairs(repo, *, base_version, selected_version, window, offset, limit, **kwargs):
        paged_versions.append((base_version, selected_version))
        return page_pairs(
            repo,
            base_version=base_version,
            selected_version=selected_version,
            window=window,
            offset=offset,
            limit=limit,
            **kwargs,
        )

    def tracked_projection(plan_ref, rows, seed_segments, *, efforts=None):
        if plan_ref == base_ref:
            frozen_projections.append(len(rows))
        return project_tasks(plan_ref, rows, seed_segments, efforts=efforts)

    monkeypatch.setattr(PlanReadContext, "schedule_rows", tracked_rows)
    monkeypatch.setattr(SchedulePlanQueryRepository, "read_baseline_summary", tracked_summary)
    monkeypatch.setattr(SchedulePlanQueryRepository, "page_baseline_pairs", tracked_pairs)
    monkeypatch.setattr(baseline_mod, "project_tasks", tracked_projection)
    reader = WorkbenchPlanQueryService(case.conn)
    scope = PlanReadScope(case.plan_ref(3), *scope_range)
    with reader.read_snapshot() as context:
        loaded = reader.workspace(context, scope)
    workspace = loaded.project()
    light_reads = (list(whole_versions), list(summary_versions), list(frozen_projections))
    with reader.read_snapshot() as context:
        loaded = reader.baseline_comparison(context, scope)
    detail = loaded.project()
    return workspace, light_reads, detail, (
        whole_versions[len(light_reads[0]):],
        paged_versions,
        frozen_projections[len(light_reads[2]):],
    )


@pytest.mark.parametrize("scope_range, expected", [
    ((None, None), {"closed": "removed", "moved": "changed", "added": "added"}),
    # 只看原安排那两个小时：当前挪走与新增的安排都不在范围内，挪走的工序仍因原安排在范围内而列出。
    ((START, END), {"closed": "removed", "moved": "changed"}),
])
def test_summary_count_matches_detail_without_reading_baseline_rows(versions, monkeypatch, scope_range, expected):
    case, operation_refs = versions
    workspace, (whole, summary, frozen), detail, (detail_whole, detail_paged, detail_frozen) = _read(
        case, scope_range, monkeypatch
    )
    summary_baseline = workspace["projections"]["baseline"]
    assert summary_baseline["state"] == "available"
    assert summary_baseline["items"] == [] and summary_baseline["items_complete"] is False
    assert summary_baseline["item_count"] == detail["item_count"] == len(detail["items"]) == len(expected)
    # 首屏走窄 SQL 汇总原安排与当前版的差集与目录增量，绝不整版读取原安排 v2（有窗时当前版 v3 也不整版读）；按需明细走分页配对查询。
    assert whole == ([3] if scope_range == (None, None) else []) and summary == [(2, 3)] and frozen == []
    assert detail_whole == [] and detail_paged == [(2, 3)]
    assert detail_frozen == [sum(change != "added" for change in expected.values())]
    by_ref = {item["operation_ref"]: item for item in detail["items"]}
    assert {name: by_ref[operation_refs[name]]["change"] for name in expected} == expected
    assert by_ref[operation_refs["moved"]]["changed_fields"] == ["start", "end"]
    # 只出现在原安排里的 M2 用原安排冻结的名称；当前计划的资源用实时名称。
    directory = {(entry["kind"], entry["business_code"]): entry["label"] for entry in workspace["resources"]}
    assert directory[("machine", "M2")] == "Mill" and directory[("machine", "M1")] == "Lathe"


def test_frozen_resource_entries_preserve_four_tier_priority_and_pre_dedupe(ledger_case, monkeypatch):
    """原安排冻结资源严格遵循“窗内当前安排 → 实占段 → 窗外当前安排 → 原安排冻结项”四级优先级：
    前三层已登记的 (kind, ref) 以及原安排自身重复冻结项在构造冻结条目之前即被跳过。"""
    case, conn = ledger_case, ledger_case.conn
    for machine_id, name in (("M2", "Mill Old"), ("M3", "Grinder Old"), ("M4", "Drill Old")):
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (machine_id, name))
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", (machine_id,))
    for operator_id, name in (("O2", "Op 2 Old"), ("O3", "Op 3 Old"), ("O4", "Op 4 Old")):
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)", (operator_id, name))
    for operator_id, machine_id in (("O2", "M2"), ("O3", "M3"), ("O4", "M4")):
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", (operator_id, machine_id))
    conn.executemany(
        "INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',?)",
        (("B2", 1), ("B3", 2), ("B4", 1)),
    )
    ops = {
        "closed_1": case.op_id,
        "closed_2": case.op("OP1-2", batch="B1", seq=2),
        "moved": case.op("OP2", batch="B2"),
        "seed": case.op("OP3", batch="B3"),
        "in_scope": case.op("OP4", batch="B4"),
    }

    def row(name, machine, operator, start=START, end=END, basis_kind="planned"):
        return {
            "op_id": ops[name],
            "machine_id": machine,
            "operator_id": operator,
            "start_time": start,
            "end_time": end,
            "basis_kind": basis_kind,
        }

    # v2 原安排：
    # - closed_1 / closed_2 两道工序同用历史独有 M2/O2（测试冻结项前置去重）
    # - moved 用 M1/O1（v3 挪到窗外，测试第 3 级窗外当前安排优先于第 4 级冻结项）
    # - seed 用 M3/O3（v3 为窗内 execution_seed，主资源与 in_scope 同在 M3/O3，测试第 1 级窗内当前安排优先于冻结项）
    # - in_scope 用 M4/O4（v3 改排到 M3/O3，M4/O4 只剩 seed 的后段实占，测试第 2 级实占段优先于冻结项）
    mid = "2026-09-09T09:00:00"
    publish_official_plan(
        conn,
        2,
        [
            row("closed_1", "M2", "O2", start=START, end=mid),
            row("closed_2", "M2", "O2", start=mid, end=END),
            row("moved", "M1", "O1"),
            row("seed", "M3", "O3"),
            row("in_scope", "M4", "O4"),
        ],
    )
    conn.commit()
    # B1 两道工序按先后顺序在 M2/O2 完工并整批结案退出 v3；
    # B3（数量 2）的 seed 工序登记真实两段正时长报工（前段 M3/O3、后段 M4/O4），使两段均经执行种子分段路径进入目录；
    # v3 执行种子行与正式落库同规则以最早正时长报工段 M3/O3 为主资源，in_scope 排在 M3/O3 的后半段，
    # M4/O4 仅由第 2 级执行种子实占段登记。
    for op_key, start_ts, end_ts in (("closed_1", START, mid), ("closed_2", mid, END)):
        outcome = case.command(
            "create",
            case.task(2, ops[op_key]),
            case.values(
                10,
                actual_start=start_ts,
                actual_end=end_ts,
                effective_processing_hours=0.5,
                actual_machine_ref=case.ref("machine", "M2"),
                actual_operator_ref=case.ref("operator", "O2"),
            ),
        )
        assert outcome["result"] == "committed", outcome
    for start_ts, end_ts, machine_id, operator_id in (
        (START, mid, "M3", "O3"),
        (mid, END, "M4", "O4"),
    ):
        outcome = case.command(
            "create",
            case.task(2, ops["seed"]),
            case.values(
                1,
                actual_start=start_ts,
                actual_end=end_ts,
                effective_processing_hours=0.5,
                actual_machine_ref=case.ref("machine", machine_id),
                actual_operator_ref=case.ref("operator", operator_id),
            ),
        )
        assert outcome["result"] == "committed", outcome
    publish_official_plan(
        conn,
        3,
        [
            row("moved", "M1", "O1", start=MOVED_START, end=MOVED_END),
            row("seed", "M3", "O3", basis_kind="execution_seed"),
            row("in_scope", "M3", "O3", start=mid, end=END),
        ],
    )
    # 全部设备改名：四层均严格显示该版采用时冻结的名称，不被活表改名覆盖。
    conn.execute("UPDATE Machines SET name='Lathe Live' WHERE machine_id='M1'")
    conn.execute("UPDATE Machines SET name='Mill Renamed' WHERE machine_id='M2'")
    conn.execute("UPDATE Machines SET name='Grinder Live' WHERE machine_id='M3'")
    conn.execute("UPDATE Machines SET name='Drill Live' WHERE machine_id='M4'")
    conn.commit()

    captured_frozen = []
    orig_frozen = baseline_mod.row_frozen_resource_entries

    def spy_frozen(rows, registered_keys):
        result = orig_frozen(rows, registered_keys)
        captured_frozen.append(result)
        return result

    monkeypatch.setattr(baseline_mod, "row_frozen_resource_entries", spy_frozen)
    reader = WorkbenchPlanQueryService(conn)
    scope = PlanReadScope(case.plan_ref(3), START, END)
    with reader.read_snapshot() as context:
        loaded = reader.workspace(context, scope)
    workspace = loaded.project()

    # 冻结条目只为前三层未出现的历史独有资源 M2/O2 各构造 1 条，零重复、零后置丢弃。
    assert len(captured_frozen) == 1
    assert [(entry["kind"], entry["business_code"]) for entry in captured_frozen[0]] == [
        ("machine", "M2"),
        ("operator", "O2"),
    ]
    directory = {(entry["kind"], entry["business_code"]): entry["label"] for entry in workspace["resources"]}
    assert directory[("machine", "M4")] == "Drill Old"
    assert directory[("machine", "M3")] == "Grinder Old"
    assert directory[("machine", "M1")] == "Lathe"
    assert directory[("machine", "M2")] == "Mill Old"


def _adopt(case, key, *batches, **settings):
    """真实受理、计算并采用算法选中的方案。"""
    accepted = case.accept(key="baseline-run-request-" + key, settings=case.settings(*batches, **settings))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    ref = run["candidates"][0]["candidate_ref"]
    outcome = service(case.conn).adopt(ref, preview(case, ref), "baseline-adopt-request-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def test_operation_of_a_batch_closed_out_at_adoption_is_removed_from_that_version(candidate_case):
    """v1 排 B1、B2，B1 随后按台账整批完工；v2 从 B1 完工之后起排、只排 B2：B1 在 v2 采用时结案退出，
    回看 v2 的原安排对照里只有 B1 的工序是移除项。"""
    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "v1", "B1", "B2")
    outcome = case.command("create", case.task(v1["version"], case.op_id), case.values(3))
    assert outcome["result"] == "committed", outcome
    v2 = _adopt(case, "v2", "B2", start_date="2026-09-10")
    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        loaded = reader.baseline_comparison(context, PlanReadScope(v2["plan_ref"]))
    detail = loaded.project()
    closed_ref = case.conn.execute("SELECT operation_ref FROM Schedule WHERE op_id=? LIMIT 1", (case.op_id,)).fetchone()[0]
    assert [item["operation_ref"] for item in detail["items"] if item["change"] == "removed"] == [closed_ref]


def test_baseline_detail_compares_each_versions_frozen_gantt_segments_independently_of_live_ledger(
    candidate_case, monkeypatch
):
    """MIN6 + OD-19：经真实多段报工与正式采用生成冻结图，原安排对照按两版各自冻结的 gantt_graph 节点 segments
    比较次段换机/换人并投影 occupied_segments；主数据改名绝不篡改旧版正式计划的「原安排」展示名，首屏摘要保持轻量不解码 gantt_graph。"""
    from types import SimpleNamespace

    from core.services.workbench.execution.production_report import WorkbenchProductionReportService

    case, conn = candidate_case, candidate_case.conn
    for machine_id, name in (("M2", "Mill 2"), ("M3", "Mill 3")):
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (machine_id, name))
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", (machine_id,))
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Op 2')")
    for machine_id in ("M2", "M3"):
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2',?)", (machine_id,))
    conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    conn.execute("UPDATE BatchOperations SET seq=1, setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.operation(batch="B1", seq=2, op_code="OP-TAIL", machine_id="M1", operator_id="O1", setup_us=HOUR_US, unit_us=0)
    conn.commit()

    def adopt_run(key: str):
        accepted = case.accept(
            key=f"baseline-frozen-{key}-run-0001",
            settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-12"),
        )
        finished = WorkbenchRunWorker(conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
            accepted["run_ref"], admit_claim=nullcontext(True)
        )
        assert finished is not None and finished["state"] == "complete", finished
        candidate_ref = finished["candidates"][0]["candidate_ref"]
        return service(conn).adopt(
            candidate_ref, preview(case, candidate_ref), f"baseline-frozen-{key}-adopt-01", INTENT
        )["data"]["official_plan"]

    v1 = adopt_run("seg-v1")
    v1_task_ref = conn.execute("SELECT task_ref FROM Schedule WHERE version=? AND op_id=?", (v1["version"], case.op_id)).fetchone()[0]
    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")
    m1_name = conn.execute("SELECT name FROM Machines WHERE machine_id='M1'").fetchone()[0]
    o1_name = conn.execute("SELECT name FROM Operators WHERE operator_id='O1'").fetchone()[0]

    writer = WorkbenchProductionReportService(conn, clock=lambda: datetime(2026, 9, 9, 12, 0), actor_provider=lambda: "tester")
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    admit = lambda *_args: noop
    r1 = writer.execute(
        "create",
        v1_task_ref,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T09:00:00",
            "completed_quantity": 1,
            "effective_processing_hours": 1.0,
            "actual_machine_ref": m1,
            "actual_operator_ref": o1,
            "remark": "",
        },
        request_key="baseline-frozen-seg-rep-0001",
        admit_context=admit,
    )
    r2 = writer.execute(
        "create",
        v1_task_ref,
        {
            "actual_start": "2026-09-09T09:00:00",
            "actual_end": "2026-09-09T10:00:00",
            "completed_quantity": 1,
            "effective_processing_hours": 1.0,
            "actual_machine_ref": m2,
            "actual_operator_ref": o2,
            "remark": "",
        },
        request_key="baseline-frozen-seg-rep-0002",
        admit_context=admit,
    )
    assert r1["result"] == "committed" and r2["result"] == "committed"

    # 采用 v2：冻结两段实占（M1/O1 -> M2/O2，此时 M2 名为 "Mill 2"）；
    # 对比 v1（原安排仅 M1/O1）与 v2（两段实占含次段 M2/O2）检出次段换机/换人。
    from data.repositories.schedule_version_archive_repo import ScheduleVersionArchiveRepository

    v2 = adopt_run("seg-v2")
    reader = WorkbenchPlanQueryService(conn)
    seg_reads = []
    rel_reads = []
    orig_segs = ScheduleVersionArchiveRepository.list_frozen_segments
    orig_rels = ScheduleVersionArchiveRepository.get_version_relations_json

    def tracked_segs(repo, version, *, operation_refs=None):
        seg_reads.append(version)
        return orig_segs(repo, version, operation_refs=operation_refs)

    def tracked_rels(repo, version):
        rel_reads.append(version)
        return orig_rels(repo, version)

    monkeypatch.setattr(ScheduleVersionArchiveRepository, "list_frozen_segments", tracked_segs)
    monkeypatch.setattr(ScheduleVersionArchiveRepository, "get_version_relations_json", tracked_rels)
    scope_v2 = PlanReadScope(v2["plan_ref"])
    with reader.read_snapshot() as context:
        reader.workspace(context, scope_v2)
    assert seg_reads == [v2["version"]] and rel_reads == []

    seg_reads.clear()
    with reader.read_snapshot() as context:
        loaded = reader.baseline_comparison(context, scope_v2)
    detail_v2 = loaded.project()
    assert sorted(seg_reads) == [v1["version"], v2["version"]] and rel_reads == []
    op_ref = conn.execute(
        "SELECT operation_ref FROM Schedule WHERE version=? AND op_id=?", (v2["version"], case.op_id)
    ).fetchone()[0]
    item_v2 = next(row for row in detail_v2["items"] if row["operation_ref"] == op_ref)
    assert item_v2["change"] == "changed"
    assert item_v2["changed_fields"] == ["machine_ref", "operator_ref"]
    assert item_v2["before_resources"] == {
        "machine": [{"ref": m1, "label": m1_name}],
        "operator": [{"ref": o1, "label": o1_name}],
    }
    assert item_v2["after_resources"] == {
        "machine": [{"ref": m1, "label": m1_name}, {"ref": m2, "label": "Mill 2"}],
        "operator": [{"ref": o1, "label": o1_name}, {"ref": o2, "label": "Op 2"}],
    }

    # 主数据改名 M2 -> "Mill 2 Renamed" 并再采用 v3：v2 的原安排冻结段展示名保持 "Mill 2" 不被篡改，
    # 而当前对照侧（v3）使用最新主数据名称 "Mill 2 Renamed"，且首屏工作区仍不解码 gantt_graph。
    conn.execute("UPDATE Machines SET name='Mill 2 Renamed' WHERE machine_id='M2'")
    conn.commit()
    v3 = adopt_run("seg-v3")
    seg_reads.clear()
    scope_v3 = PlanReadScope(v3["plan_ref"])
    with reader.read_snapshot() as context:
        reader.workspace(context, scope_v3)
    assert seg_reads == [v3["version"]] and rel_reads == []

    seg_reads.clear()
    with reader.read_snapshot() as context:
        loaded = reader.baseline_comparison(context, scope_v3)
    detail_v3 = loaded.project()
    assert sorted(seg_reads) == [v2["version"], v3["version"]] and rel_reads == []
    item_v3 = next(row for row in detail_v3["items"] if row["operation_ref"] == op_ref)
    assert item_v3["change"] == "unchanged"
    assert item_v3["changed_fields"] == []
    assert [seg["machine"]["ref"] for seg in item_v3["before"]["occupied_segments"]] == [m1, m2]
    assert [seg["machine"]["label"] for seg in item_v3["before"]["occupied_segments"]] == [m1_name, "Mill 2"]
    assert [seg["operator"]["ref"] for seg in item_v3["before"]["occupied_segments"]] == [o1, o2]
    assert [seg["operator"]["label"] for seg in item_v3["before"]["occupied_segments"]] == [o1_name, "Op 2"]
    assert item_v3["before_resources"] == {
        "machine": [{"ref": m1, "label": m1_name}, {"ref": m2, "label": "Mill 2"}],
        "operator": [{"ref": o1, "label": o1_name}, {"ref": o2, "label": "Op 2"}],
    }
    assert item_v3["after_resources"] == {
        "machine": [{"ref": m1, "label": m1_name}, {"ref": m2, "label": "Mill 2 Renamed"}],
        "operator": [{"ref": o1, "label": o1_name}, {"ref": o2, "label": "Op 2"}],
    }

    # 定案 6：v3 正式采用之后再次修改次段设备/人员主数据名称，重读 v3 的原安排对照（v2 vs v3）时，
    # v2 保持 v2 冻结名 "Mill 2"，v3 也保持 v3 采用时冻结在 ScheduleFrozenSegments 里的 "Mill 2 Renamed"，不被事后改名漂移。
    conn.execute("UPDATE Machines SET name='Mill 2 Post-v3 Renamed' WHERE machine_id='M2'")
    conn.execute("UPDATE Operators SET name='Op 2 Post-v3 Renamed' WHERE operator_id='O2'")
    conn.commit()
    with reader.read_snapshot() as context:
        loaded = reader.baseline_comparison(context, scope_v3)
    reread_v3 = loaded.project()
    reread_item = next(row for row in reread_v3["items"] if row["operation_ref"] == op_ref)
    assert reread_item["before_resources"] == {
        "machine": [{"ref": m1, "label": m1_name}, {"ref": m2, "label": "Mill 2"}],
        "operator": [{"ref": o1, "label": o1_name}, {"ref": o2, "label": "Op 2"}],
    }
    assert reread_item["after_resources"] == {
        "machine": [{"ref": m1, "label": m1_name}, {"ref": m2, "label": "Mill 2 Renamed"}],
        "operator": [{"ref": o1, "label": o1_name}, {"ref": o2, "label": "Op 2"}],
    }


def test_ordered_resources_merges_adjacent_duplicates_and_preserves_non_adjacent_revisits():
    from core.services.workbench.facts.history_documents import FrozenSegment
    from core.services.workbench.plan.occupancy import VersionOccupancy

    row = {"operation_ref": "op1", "source": "internal", "basis_kind": "execution_seed", "is_point_event": 0}
    t0, t1 = datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0)
    segs = tuple(
        FrozenSegment(t0, t1, m_ref, m_lbl, o_ref, o_lbl, f"rep-{idx}")
        for idx, (m_ref, m_lbl, o_ref, o_lbl) in enumerate((
            ("m1", "M1", "o1", "O1"),
            ("m1", "M1", "o1", "O1"),
            ("m2", "M2", "o2", "O2"),
            ("m1", "M1", "o1", "O1"),
        ))
    )
    occ = VersionOccupancy({"op1": segs}, {}, {"machine": {}, "operator": {}}, {})
    ordered = baseline_mod._ordered_resources(row, occupancy=occ)
    assert ordered["machine"] == [
        {"ref": "m1", "label": "M1"},
        {"ref": "m2", "label": "M2"},
        {"ref": "m1", "label": "M1"},
    ]


def test_plan_tasks_expose_each_versions_frozen_supplier_and_resource_labels_across_adoptions(candidate_case):
    """R6-MIN02 / R11：原安排与当前版任务同一份任务 DTO，都直接携带本版冻结的 machine_label / operator_label /
    supplier_label；两次正式采用间修改供应商与设备/人员名称时，原安排保留旧版冻结名、当前版展示新名。"""
    case, conn = candidate_case, candidate_case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','表面处理','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('S1','外协一厂旧名',86400000000)")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T_EXT')")
    conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('P1',2,'T_EXT','表面处理','external','S1',86400000000)"
    )
    ext_op_id = case.operation(
        seq=2,
        op_code="OP-EXT",
        op_type_id="T_EXT",
        op_type_name="表面处理",
        source="external",
        supplier_id="S1",
        ext_us=DAY_US,
        machine_id=None,
        operator_id=None,
    )
    conn.commit()
    m1_old = conn.execute("SELECT name FROM Machines WHERE machine_id='M1'").fetchone()[0]
    o1_old = conn.execute("SELECT name FROM Operators WHERE operator_id='O1'").fetchone()[0]

    v1 = _adopt(case, "sup-rename-v1", "B1", start_date="2026-09-09", end_date="2026-09-14")
    conn.execute("UPDATE Suppliers SET name='外协一厂新名' WHERE supplier_id='S1'")
    conn.execute("UPDATE Machines SET name='主设备新名' WHERE machine_id='M1'")
    conn.execute("UPDATE Operators SET name='操作员新名' WHERE operator_id='O1'")
    conn.commit()
    v2 = _adopt(case, "sup-rename-v2", "B1", start_date="2026-09-09", end_date="2026-09-14")

    int_op_ref = conn.execute(
        "SELECT operation_ref FROM Schedule WHERE version=? AND op_id=?", (v2["version"], case.op_id)
    ).fetchone()[0]
    ext_op_ref = conn.execute(
        "SELECT operation_ref FROM Schedule WHERE version=? AND op_id=?", (v2["version"], ext_op_id)
    ).fetchone()[0]

    reader = WorkbenchPlanQueryService(conn)
    scope = PlanReadScope(v2["plan_ref"])
    with reader.read_snapshot() as context:
        loaded = reader.workspace(context, scope)
    workspace = loaded.project()
    with reader.read_snapshot() as context:
        loaded = reader.baseline_comparison(context, scope)
    detail = loaded.project()

    assert v1["version"] < v2["version"]
    by_op = {item["operation_ref"]: item for item in detail["items"]}
    assert by_op[int_op_ref]["before"]["machine_label"] == m1_old
    assert by_op[int_op_ref]["before"]["operator_label"] == o1_old
    assert by_op[int_op_ref]["before"]["supplier_label"] is None
    assert by_op[ext_op_ref]["before"]["supplier_label"] == "外协一厂旧名"
    assert by_op[ext_op_ref]["before"]["machine_label"] is None
    assert by_op[ext_op_ref]["before"]["operator_label"] is None
    # 同一家供应商只是改名：供应商永久编号没变，不算安排变化。
    assert "supplier_ref" not in by_op[ext_op_ref]["changed_fields"]
    current = {task["operation_ref"]: task for task in workspace["tasks"]}
    assert current[ext_op_ref]["supplier_ref"] == by_op[ext_op_ref]["before"]["supplier_ref"] is not None
    assert current[ext_op_ref]["supplier_label"] == "外协一厂新名"
    assert current[int_op_ref]["supplier_ref"] is None and current[int_op_ref]["supplier_label"] is None
    directory = {(entry["kind"], entry["business_code"]): entry["label"] for entry in workspace["resources"]}
    assert directory[("supplier", "S1")] == "外协一厂新名"
    assert directory[("machine", "M1")] == "主设备新名"
    assert directory[("operator", "O1")] == "操作员新名"


def test_baseline_compares_outsourcing_supplier_by_each_versions_frozen_ref(candidate_case):
    """R11：原安排对照把外协供应商纳入比较字段：两次正式采用间工序换了外协供应商，按两版各自冻结的供应商永久编号
    判为变化；原安排与当前版任务各带本版冻结的供应商名称。"""
    case, conn = candidate_case, candidate_case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','表面处理','external')")
    conn.executemany("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES (?,?,86400000000)",
                     (("S1", "外协一厂"), ("S2", "外协二厂")))
    conn.executemany("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES (?,'T_EXT')", (("S1",), ("S2",)))
    conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('P1',2,'T_EXT','表面处理','external','S1',86400000000)"
    )
    ext_op_id = case.operation(seq=2, op_code="OP-EXT", op_type_id="T_EXT", op_type_name="表面处理", source="external",
                               supplier_id="S1", ext_us=DAY_US, machine_id=None, operator_id=None)
    conn.commit()
    _adopt(case, "supplier-switch-v1", "B1", start_date="2026-09-09", end_date="2026-09-14")
    conn.execute("UPDATE BatchOperations SET supplier_id='S2' WHERE id=?", (ext_op_id,))
    conn.commit()
    v2 = _adopt(case, "supplier-switch-v2", "B1", start_date="2026-09-09", end_date="2026-09-14")
    ext_op_ref, int_op_ref = (
        conn.execute("SELECT operation_ref FROM Schedule WHERE version=? AND op_id=?", (v2["version"], op_id)).fetchone()[0]
        for op_id in (ext_op_id, case.op_id)
    )

    reader = WorkbenchPlanQueryService(conn)
    scope = PlanReadScope(v2["plan_ref"])
    with reader.read_snapshot() as context:
        loaded = reader.workspace(context, scope)
    workspace = loaded.project()
    with reader.read_snapshot() as context:
        loaded = reader.baseline_comparison(context, scope)
    detail = loaded.project()

    assert "supplier_ref" in detail["compared_fields"]
    by_op = {item["operation_ref"]: item for item in detail["items"]}
    assert "supplier_ref" in by_op[ext_op_ref]["changed_fields"] and by_op[ext_op_ref]["change"] == "changed"
    assert "supplier_ref" not in by_op[int_op_ref]["changed_fields"]
    current = {task["operation_ref"]: task for task in workspace["tasks"]}
    assert (by_op[ext_op_ref]["before"]["supplier_ref"], by_op[ext_op_ref]["before"]["supplier_label"]) == (
        case.ref("supplier", "S1"), "外协一厂")
    assert (current[ext_op_ref]["supplier_ref"], current[ext_op_ref]["supplier_label"]) == (
        case.ref("supplier", "S2"), "外协二厂")
