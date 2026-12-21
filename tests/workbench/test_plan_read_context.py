"""One request captures plan facts once and keeps input bindings strict."""

import gc
import json
import types
from collections import Counter
from copy import deepcopy
from datetime import date, datetime, timedelta

import pytest

from core.models.content import StoredJsonCorrupt
from core.models.duration import HOUR_US
from core.models.enums import OperationEffortBasis
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_run_effort import OperationEffort
from core.services.workbench.facts.calendar_facts import CalendarFacts, calendar_read_span
from core.services.workbench.plan import calendar_context, projection, queries
from core.services.workbench.plan.calendar import read_plan_calendar
from core.services.workbench.plan.read_context import PlanReadContext
from core.services.workbench.plan.workspace_dto import plan_capacity_projections
from core.shared.local_datetime import LocalWindow, datetime_to_us
from core.shared.strict_json import canonical_json
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from tests._support.gantt_current_js import run_current_js
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.plan_catalog_support import insert_schedule_rows, update_schedule_rows
from tests.workbench.plan_read_support import (  # noqa: F401
    NIGHT_END,
    NIGHT_START,
    add_tasks,
    assert_error,
    plan_read_api,
)
from tests.workbench.plan_transport_support import follow_up_fixture, run_probe, workspace_fixture


def test_read_context_owns_capture_and_next_request_observes_change(plan_api, monkeypatch):
    with plan_api.db() as conn:
        add_tasks(conn, 1, start="2026-09-10T08:00:00", end="2026-09-10T09:00:00")
    ref, captures, selected_calls = plan_api.ref(), Counter(), []
    original_rows_fn = SchedulePlanQueryRepository.list_schedule_rows
    selected = PlanReadContext.calendar_selection

    def storage_rows(repo, *, version, window=None, page=None, **kwargs):
        captures["raw", version, window is not None] += 1
        return original_rows_fn(repo, version=version, window=window, page=page, **kwargs)

    def selection(context, entry, scope):
        result = selected(context, entry, scope)
        selected_calls.append((scope.plan_ref, result))
        return result

    monkeypatch.setattr(SchedulePlanQueryRepository, "list_schedule_rows", storage_rows)
    monkeypatch.setattr(PlanReadContext, "calendar_selection", selection)
    scope = PlanReadScope(ref, NIGHT_START, NIGHT_END)
    with plan_api.db() as conn:
        conn.execute("PRAGMA query_only=1")
        conn.execute("BEGIN")
        reader = queries.WorkbenchPlanQueryService(conn)
        statements, changes = [], conn.total_changes
        conn.set_trace_callback(statements.append)
        with reader.read_snapshot() as context:
            loaded = reader.workspace(context, scope)
            assert captures["raw", 3, True] == 1 and captures["raw", 3, False] == 0
            entry, _ = context.selected(ref)
            rows = context.schedule_rows(entry.version)
        conn.rollback()
        data = loaded.project()
        assert data["task_count"] == 1 and len(rows) == 2
        assert data["tasks"][0]["task_ref"] == rows[0]["task_ref"]
        conn.set_trace_callback(None)
        assert conn.total_changes == changes
        assert captures["raw", 3, True] == 1 and captures["raw", 3, False] == 1
        assert [item[0] for item in selected_calls] == [ref]
        captured_ctx = selected_calls[0][1]
        assert isinstance(captured_ctx, calendar_context.SelectedPlanContext)
        # 所选范围直接用准入时解析好的请求时间窗，不再把字符串转回时间。
        assert captured_ctx.window is scope.window
        assert calendar_read_span(captured_ctx.window)[:3] == (
            scope.window.start.date() - timedelta(days=1),
            (scope.window.end - timedelta(microseconds=1)).date(),
            3,
        )
        assert statements
        assert not any(sql.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}
                       for sql in statements)
    with plan_api.db() as conn:
        update_schedule_rows(
            conn, 3, where="op_id != 1",
            start_time="2026-09-11T08:00:00", end_time="2026-09-11T09:00:00",
        )
        update_schedule_rows(
            conn, 3, where="operator_id = 'PRIVATE-O1'",
            start_time="2026-09-11T11:00:00", end_time="2026-09-11T12:00:00",
        )
    ordered = plan_api.read("/" + ref + "/workspace")
    assert [t["start"] for t in ordered["data"]["tasks"]] == ["2026-09-11T08:00:00", "2026-09-11T11:00:00"]
    with plan_api.db() as conn:
        update_schedule_rows(
            conn, 3, where="operator_id = 'PRIVATE-O1'",
            start_time=NIGHT_START, end_time="2026-09-10T05:30:00",
        )
    changed = plan_api.read("/" + ref + "/workspace", range_start=NIGHT_START, range_end=NIGHT_END)
    assert changed["data"]["tasks"][0]["end"] == "2026-09-10T05:30:00"
    assert run_current_js(r"""
const M = h.module('PlanGanttModel.js'), taskFacts = M.prepareTasks(sourceData);
const occFacts = M.prepareOccupancy(sourceData, null);
const combined = M.combinePrepared(taskFacts, M.prepareBaseline(sourceData, taskFacts), occFacts);
assert.strictEqual(combined.labels, taskFacts.labels, 'Combined initial preparation keeps taskFacts.labels without cloning');
return true;
""", changed["data"])["result"] is True


def test_default_range_reuses_the_selected_window(plan_api):
    ref = plan_api.ref()
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        try:
            context = PlanReadContext(conn)
            with context.read_scope():
                entry, span = context.selected(ref)
                window = context.selected_window(ref)
                selection = context.calendar_selection(entry, PlanReadScope(ref))
                # 不带时间窗时 calendar_selection 复用 selected_window() 按需解析并缓存的 LocalWindow，公开跨度直接取 selected() 的规范文本。
                assert selection.window is window
                assert (window.start.isoformat(), window.end.isoformat()) == (span["start"], span["end"])
                assert selection.time_scope["range_start"] == span["start"]
                assert selection.time_scope["range_end"] == span["end"]
        finally:
            conn.rollback()


def test_plan_navigation_admits_its_time_range_once_and_rejects_null_ends(monkeypatch):
    from werkzeug.datastructures import MultiDict

    from core.models import workbench_plan_scope
    from web.routes.workbench.navigation_boot import WorkbenchNavigationInvalid, read_navigation

    parsed, original = [], workbench_plan_scope.parse_local_time

    def counted(value, **kwargs):
        parsed.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(workbench_plan_scope, "parse_local_time", counted)

    def navigate(context, **identity):
        navigation = {"version": 1, "view": "gantt", "context": dict(identity or {"plan_ref": "a" * 48}, **context)}
        return read_navigation("gantt", MultiDict({"nav": json.dumps(navigation)}))

    window = {"range_start": "2026-09-09T00:00:00", "range_end": "2026-09-10T00:00:00.500000", "return_to": {"view": "analysis", "context": {"plan_ref": "a" * 48, "query": "工" * 200}}}
    assert navigate(window)["context"] == dict(plan_ref="a" * 48, **window)
    # 两个端点各解析一次，都在计划范围准入里；返回页的搜索词与前端同用 200 字上限（is_search_text），正式与候选恢复的 201 字都按定位无效拒绝（A8）。
    assert parsed == [window["range_start"], window["range_end"]]
    back = {"return_to": {"view": "gantt", "context": {"candidate_ref": "b" * 48, "query": "工" * 200}}}
    assert navigate(back, candidate_ref="b" * 48)["context"] == dict(candidate_ref="b" * 48, **back)
    for invalid in ({"range_start": None, "range_end": None}, {"range_start": None, "range_end": window["range_end"]},
                    {"range_start": window["range_start"]}, {"range_start": window["range_end"], "range_end": window["range_start"]}, {"return_to": {"view": "analysis", "context": {"plan_ref": "a" * 48, "query": "工" * 201}}},
                    {"return_to": {"view": "gantt", "context": {"candidate_ref": "b" * 48, "query": "工" * 201}}}):
        for identity in ({}, {"candidate_ref": "b" * 48}):
            with pytest.raises(WorkbenchNavigationInvalid):
                navigate(invalid, **identity)

    # R3-OD-3b：候选导航对 run_ref / candidate_ref / batch_ref 各只验一次引用，且显式 batch_ref=null 仍按不可读拒绝。
    from core.models import workbench_run_candidate
    from web.routes.workbench import navigation_boot

    ref_checks = []
    orig_cand_ref = workbench_run_candidate.reference
    orig_nav_ref = navigation_boot.reference
    monkeypatch.setattr(
        workbench_run_candidate, "reference", lambda val, **kw: (ref_checks.append(("scope", val)), orig_cand_ref(val, **kw))[1]
    )
    monkeypatch.setattr(
        navigation_boot, "reference", lambda val: (ref_checks.append(("boot", val)), orig_nav_ref(val))[1]
    )
    cand_nav = {
        "version": 1,
        "view": "gantt",
        "context": {"run_ref": "c" * 48, "candidate_ref": "b" * 48, "batch_ref": "d" * 48},
    }
    assert read_navigation("gantt", MultiDict({"nav": json.dumps(cand_nav)})) == cand_nav
    assert [val for _, val in ref_checks] == ["c" * 48, "b" * 48, "d" * 48]
    with pytest.raises(WorkbenchNavigationInvalid):
        read_navigation(
            "gantt",
            MultiDict({"nav": json.dumps({"version": 1, "view": "gantt", "context": {"candidate_ref": "b" * 48, "batch_ref": None}})}),
        )


def test_formal_batch_deep_link_opens_only_on_plan_gantt():
    from werkzeug.datastructures import MultiDict

    from web.routes.workbench.navigation_boot import WorkbenchNavigationInvalid, read_navigation

    def nav(view, context):
        return MultiDict({"nav": json.dumps({"version": 1, "view": view, "context": context})})

    plan_batch = {"plan_ref": "a" * 48, "selected_batch_ref": "b" * 48}
    assert read_navigation("gantt", nav("gantt", plan_batch)) == {"version": 1, "view": "gantt", "context": plan_batch}
    incomplete = "页面地址里的定位内容不完整或有不支持的项，页面没有打开，也没有丢掉任何条件。请从侧栏重新进入。"
    no_url = "这个页面还不支持用网址定位，页面没有打开，也没有丢掉传入的条件。请从侧栏重新进入。"
    field_target = {"plan_ref": "a" * 48, "task_ref": "c" * 48, "operation_ref": "d" * 48}
    # 交付风险与选择方案页不接正式批次冷链接；冷链接必须固定计划，不能跟随最新；批次与工序焦点互斥；现场两页不接地址定位。
    for view, context, message in (("delay", plan_batch, incomplete), ("analysis", plan_batch, incomplete),
                                   ("gantt", {"follow_latest": True, "selected_batch_ref": "b" * 48}, incomplete),
                                   ("gantt", dict(plan_batch, selected_task_ref="c" * 48), incomplete),
                                   ("field", field_target, no_url), ("fieldgantt", field_target, no_url)):
        with pytest.raises(WorkbenchNavigationInvalid) as rejected:
            read_navigation(view, nav(view, context))
        assert str(rejected.value) == message, (view, context)


def test_20k_saved_plan_is_selectable_and_window_reads_do_not_grow_with_task_count(plan_api, monkeypatch, record_property):
    batch_ids = [f"SCALE-B{index:03d}" for index in range(200)]
    with plan_api.db() as conn:
        first_extra = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM BatchOperations").fetchone()[0]
        conn.executemany(
            "INSERT INTO Batches(batch_id, part_no, quantity) VALUES (?, 'CAT-P', 1)",
            [(batch_id,) for batch_id in batch_ids],
        )
        conn.executemany(
            "INSERT INTO Machines(machine_id,name) VALUES (?,?)",
            [("M" + str(index), "Machine " + str(index)) for index in range(200)],
        )
        conn.executemany(
            "INSERT INTO Operators(operator_id,name) VALUES (?,?)",
            [("O" + str(index), "Operator " + str(index)) for index in range(200)],
        )
        op_rows = []
        schedule_items = []
        start = datetime(2026, 1, 1, 8)
        next_op_id = first_extra
        for batch_index, batch_id in enumerate(batch_ids):
            machine_id = "M" + str(batch_index)
            operator_id = "O" + str(batch_index)
            for day_index in range(100):
                seq = day_index + 1
                op_rows.append(
                    (next_op_id, f"SCALE-{batch_index:03d}-{seq:03d}", batch_id, seq, "Scale op", 0, 3_600_000_000)
                )
                schedule_items.append({
                    "op_id": next_op_id,
                    "start_time": (start + timedelta(days=day_index)).isoformat(),
                    "end_time": (start + timedelta(days=day_index, hours=1)).isoformat(),
                    "machine_id": machine_id,
                    "operator_id": operator_id,
                })
                next_op_id += 1
        conn.executemany(
            "INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_name,setup_us,unit_us) "
            "VALUES (?,?,?,?,?,?,?)",
            op_rows,
        )
        insert_schedule_rows(conn, 4, schedule_items)
    ref = plan_api.ref(4)
    with monkeypatch.context() as catalog_read:
        def no_full_capture(*args, **kwargs):
            pytest.fail("Catalog captured complete plan arrangements instead of streaming metadata")

        catalog_read.setattr(SchedulePlanQueryRepository, "list_schedule_rows", no_full_capture)
        catalog = plan_api.read(collection="history")["data"]["plans"]
    entry = next(row for row in catalog if row["plan_ref"] == ref)
    assert entry["is_current_official"]
    whole = plan_api.read("/" + ref + "/workspace")["data"]
    assert whole["task_count"] == 20000 and len(whole["tasks"]) == queries.TASK_PAGE_SIZE
    assert whole["tasks_complete"] is False

    def window_read(range_end):
        plan_api.statements.clear()
        data = plan_api.read("/" + ref + "/workspace", range_start="2026-01-01T00:00:00", range_end=range_end)["data"]
        return data, [sql for sql in plan_api.statements if sql.lstrip().upper().startswith(("SELECT", "WITH"))]

    data, one_day_reads = window_read("2026-01-02T00:00:00")
    assert data["task_count"] == len(data["tasks"]) == 200 and data["tasks_complete"]
    deliveries = data["projections"]["delivery_risks"]["items"]
    assert {item["batch_id"] for item in deliveries} == set(batch_ids)
    assert all(item["operation_count"] == 100 and item["scheduled_operation_count"] == 100 for item in deliveries)
    # 同一份 20000 道计划，窗口从 1 天（200 道）放宽到 3 天（600 道）：读库语句条数不变，不随窗内任务逐条补查。
    wider, three_day_reads = window_read("2026-01-04T00:00:00")
    assert wider["task_count"] == len(wider["tasks"]) == 600 and wider["tasks_complete"]
    assert one_day_reads and len(three_day_reads) == len(one_day_reads), (one_day_reads, three_day_reads)
    record_property("complete_source_rows", 20000)
    record_property("visible_task_count", data["task_count"])


def test_plan_endpoints_project_only_requested_slices_and_share_snapshot_state(plan_api, monkeypatch, tmp_path):
    with plan_api.db() as conn:
        first_extra = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM BatchOperations").fetchone()[0]
        extra_ids = list(range(first_extra, first_extra + 5000))
        conn.executemany(
            "INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_name,setup_us,unit_us) "
            "VALUES (?,?,'CAT-B',?,'Extra op',0,0)",
            ((op, "EXTRA-" + str(op), op) for op in extra_ids),
        )
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('TAIL-M','Tail machine')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('TAIL-O','Tail operator')")
        operation_ids = [1] + extra_ids
        start = datetime(2026, 9, 9, 8)
        insert_schedule_rows(
            conn,
            4,
            [
                {
                    "op_id": operation_id,
                    "start_time": (start + timedelta(minutes=index)).isoformat(),
                    "end_time": (start + timedelta(minutes=index + 1)).isoformat(),
                    "machine_id": "TAIL-M" if index == 5000 else "PRIVATE-M1",
                    "operator_id": "TAIL-O" if index == 5000 else "PRIVATE-O1",
                }
                for index, operation_id in enumerate(operation_ids)
            ],
        )
    ref = plan_api.ref(4)
    projected_counts = []
    storage_calls = []
    original_project_tasks = projection.project_tasks
    original_storage_rows = SchedulePlanQueryRepository.list_schedule_rows

    def tracked_project_tasks(plan_ref, rows, *args, **kwargs):
        projected_counts.append(len(rows))
        return original_project_tasks(plan_ref, rows, *args, **kwargs)

    def tracked_storage_rows(repo, *, version, window=None, page=None, **kwargs):
        storage_calls.append((version, page))
        return original_storage_rows(repo, version=version, window=window, page=page, **kwargs)

    monkeypatch.setattr(projection, "project_tasks", tracked_project_tasks)
    monkeypatch.setattr(queries, "project_tasks", tracked_project_tasks)
    monkeypatch.setattr(SchedulePlanQueryRepository, "list_schedule_rows", tracked_storage_rows)
    whole = workspace_fixture(plan_api, "5001 tasks across pages", ref)
    workspace_res = whole["payload"]
    workspace_data = workspace_res["data"]
    token = workspace_res["meta"]["snapshot_ref"]
    assert workspace_data["task_count"] == 5001
    assert len(workspace_data["tasks"]) == 5000 and workspace_data["tasks_complete"] is False
    assert projected_counts == [5000]
    assert storage_calls == [(4, None)]
    assert {item["business_code"] for item in workspace_data["resources"]} >= {"TAIL-M", "TAIL-O"}

    with plan_api.db() as conn:
        tail_key = tuple(
            conn.execute(
                "SELECT start_us, id FROM Schedule WHERE version=4 ORDER BY start_us ASC, id ASC LIMIT 1 OFFSET 5000"
            ).fetchone()
        )
    projected_counts.clear()
    storage_calls.clear()
    with monkeypatch.context() as patch:
        for attr in (
            "load_plan_baseline_page",
            "read_plan_calendar",
            "plan_capacity_projections",
            "admit_plan_delivery",
            "read_official_gantt_graph_inputs",
        ):
            patch.setattr(queries, attr, lambda *a, **kw: pytest.fail(f"tasks_page called {attr}"))
        tasks_p2 = plan_api.read("/" + ref + "/tasks", snapshot_ref=token, page=2, size=5000)
    assert tasks_p2["meta"]["snapshot_ref"] == token
    assert tasks_p2["data"]["task_count"] == 5001
    assert len(tasks_p2["data"]["tasks"]) == 1 and tasks_p2["data"]["tasks_complete"] is False
    # 续页先扫描窄窗定总数、跨度与整窗执行种子，再从当页首行锚点 (start_us, id) 起跳按 LIMIT 联查并投影本页这一道。
    assert projected_counts == [1]
    assert storage_calls == [(4, (tail_key, 5000))]

    projected_counts.clear()
    storage_calls.clear()
    with monkeypatch.context() as patch:
        for attr in ("read_plan_calendar", "plan_capacity_projections", "admit_plan_delivery",
                     "read_official_gantt_graph_inputs"):
            patch.setattr(queries, attr, lambda *a, **kw: pytest.fail(f"baseline_comparison called {attr}"))
        baseline = follow_up_fixture(plan_api, "5001-task baseline", whole, "baseline", page=1, size=5000)
    assert baseline["payload"]["meta"]["snapshot_ref"] == token
    assert projected_counts == []
    assert storage_calls == []

    storage_calls.clear()
    with monkeypatch.context() as patch:
        for attr in ("load_plan_baseline_page", "read_plan_calendar", "plan_capacity_projections", "admit_plan_delivery"):
            patch.setattr(queries, attr, lambda *a, **kw: pytest.fail(f"gantt_graph called {attr}"))
        graph = follow_up_fixture(plan_api, "5001-task gantt graph", whole, "gantt_graph")
    assert graph["payload"]["meta"]["snapshot_ref"] == token
    assert projected_counts == []
    assert storage_calls == []

    storage_calls.clear()
    with monkeypatch.context() as patch:
        for attr in ("load_plan_baseline_page", "admit_plan_delivery", "read_official_gantt_graph_inputs"):
            patch.setattr(queries, attr, lambda *a, **kw: pytest.fail(f"capacity_projections called {attr}"))
        capacity = follow_up_fixture(plan_api, "5001-task capacity", whole, "capacity")
    assert capacity["payload"]["meta"]["snapshot_ref"] == token
    assert projected_counts == []
    assert storage_calls == [(4, None)]
    # 前端读整份计划：首页之外的工序按页接上；跟进读取只核身份与范围，不再扫这 5001 道工序。
    whole["pages"] = [tasks_p2]
    whole["expected"] = deepcopy(workspace_res)
    whole["expected"]["data"]["tasks"] += tasks_p2["data"]["tasks"]
    whole["expected"]["data"]["tasks_complete"] = True
    run_probe(tmp_path, [whole, baseline, graph, capacity])

    storage_calls.clear()
    with monkeypatch.context() as patch:
        for attr in ("load_plan_baseline_page", "read_plan_calendar", "plan_capacity_projections",
                     "read_official_gantt_graph_inputs"):
            patch.setattr(queries, attr, lambda *a, **kw: pytest.fail(f"export_workspace called {attr}"))
        export_res = plan_api.get("/" + ref + "/export", snapshot_ref=token, format="csv")
    assert export_res.status_code == 200
    assert export_res.headers["X-Workbench-Snapshot-Ref"] == token
    assert export_res.headers["X-Workbench-Row-Count"] == "5001"
    assert projected_counts == [5001]
    assert storage_calls == [(4, None)]

    # 按时间窗导出窗内 60 行，交付风险按这一版排程行统计跨窗整批完工。
    window_scope = {"range_start": "2026-09-09T08:00:00", "range_end": "2026-09-09T09:00:00"}
    window_ws = plan_api.read("/" + ref + "/workspace", **window_scope)
    window_token = window_ws["meta"]["snapshot_ref"]
    storage_calls.clear()
    window_export = plan_api.get("/" + ref + "/export", snapshot_ref=window_token, format="csv", **window_scope)
    assert window_export.status_code == 200
    assert window_export.headers["X-Workbench-Row-Count"] == "60"
    assert storage_calls == [(4, None)]
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        reader = queries.WorkbenchPlanQueryService(conn)
        with reader.read_snapshot() as context:
            loaded = reader.export_workspace(context, PlanReadScope(ref, **window_scope))
        conn.rollback()
        exported_ws = loaded.project()
    exported_delivery, = exported_ws["projections"]["delivery_risks"]["items"]
    assert exported_delivery["operation_count"] == exported_delivery["scheduled_operation_count"] == 5001

    storage_calls.clear()
    with plan_api.db() as conn:
        conn.execute("UPDATE Machines SET remark='Stale machine fact' WHERE machine_id='PRIVATE-M1'")
    assert_error(plan_api.get("/" + ref + "/tasks", snapshot_ref=token, page=2, size=5000), "snapshot_stale", status=409)
    assert storage_calls == []


def test_history_documents_decode_each_document_once_per_scope_and_only_when_read(plan_api, monkeypatch):
    algorithm_text = '{"mode":"improve"}'
    with plan_api.db() as conn:
        conn.execute("UPDATE ScheduleHistory SET algorithm_json=? WHERE version=3", (algorithm_text,))
        policy_text = conn.execute("SELECT material_policy_json FROM ScheduleHistory WHERE version=3").fetchone()[0]
    ref = plan_api.ref()
    decoded = Counter()
    original_decode = json.JSONDecoder.decode

    def counted(decoder, text, *args, **kwargs):
        decoded[text] += 1
        return original_decode(decoder, text, *args, **kwargs)

    monkeypatch.setattr(json.JSONDecoder, "decode", counted)
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        context = PlanReadContext(conn)
        with context.read_scope():
            entry, _ = context.selected(ref)
            header = context.history(entry.version)
            assert header is not None
            assert set(header).isdisjoint({"algorithm_json", "material_policy_json", "operation_effort_json"})
            documents = context.history_documents(entry.version)
            assert context.history_documents(entry.version) is documents
            for _ in range(2):
                assert documents.algorithm == {"mode": "improve"}
                assert documents.operation_effort is None
        conn.rollback()
    # 同一作用域每份文档只解码一次；没读的物料策略不解码。
    assert decoded[algorithm_text] == 1
    assert decoded[policy_text] == 0


def _reaches(start, target) -> bool:
    """``start`` 经强引用能否走到 ``target``：沿实例、容器、绑定方法、``partial`` 与函数闭包走，不进类型与模块（经模块
    全局什么都可达，与读源是否被文档持有无关）。"""
    seen, pending = set(), [start]
    while pending:
        obj = pending.pop()
        if obj is target:
            return True
        if id(obj) in seen or isinstance(obj, (type, types.ModuleType)):
            continue
        seen.add(id(obj))
        if isinstance(obj, types.FunctionType):
            pending.extend(cell.cell_contents for cell in obj.__closure__ or ())
            pending.extend(obj.__defaults__ or ())
        else:
            pending.extend(gc.get_referents(obj))
    return False


def test_on_demand_history_documents_hold_no_reference_back_to_the_read_source_caching_them(plan_api):
    """按需读单列的计划头行文档只持有读取所需的连接、封存态（与在线事实的写入标记、台账作用域）：缓存它们的计划读作用域、
    排产在线事实及其捕获都不经文档可达，不成引用环；捕获缓存的版本归档也不经强引用回指捕获。计划读作用域无论正常还是
    异常退出都自动封存，之后未取出的列直接读即拒；排产读快照封存后，未经同戳补读直接读列即拒；库已变时同戳补读报
    ``FactsChanged``。"""
    from core.services.workbench.command_prefetch import FactsChanged
    from core.services.workbench.facts.production_capture import (
        ProductionFactsCapture,
        official_version,
        resolve_active_scope,
    )
    from core.services.workbench.run.preflight_facts import LivePreflightFacts

    with plan_api.db() as conn:
        conn.execute("UPDATE ScheduleHistory SET algorithm_json=? WHERE version=1", ('{"mode":"improve"}',))
        conn.commit()
        conn.execute("BEGIN")
        context = PlanReadContext(conn)
        with context.read_scope():
            planned = context.history_documents(1)
            assert planned.algorithm == {"mode": "improve"}
        conn.rollback()
        assert context.history_documents(1) is planned
        assert _reaches(planned, context.repo) and not _reaches(planned, context)
        with pytest.raises(RuntimeError, match="计划读快照已关闭"):
            _ = planned.material_policy
        # 读作用域里抛错退出同样封存：退出后再要查库的列直接拒绝，不会在作用域外补查。
        conn.execute("BEGIN")
        failed = PlanReadContext(conn)
        with pytest.raises(ZeroDivisionError):
            with failed.read_scope():
                failed_documents = failed.history_documents(1)
                1 / 0
        conn.rollback()
        with pytest.raises(RuntimeError, match="计划读快照已关闭"):
            _ = failed_documents.algorithm

        capture = ProductionFactsCapture(conn)
        with LivePreflightFacts.open(conn, capture=capture) as live:
            live.bind_scope(resolve_active_scope(conn, batch_refs=[]))
            live.materialize_preflight()
            # 在用底盘在读事务里经版本归档读这一版的排程行。
            chassis = live.active_chassis_scope(3)
        assert official_version(capture) == 3 and live.saved_history_documents(1) is None
        archive = capture.version_archive_scope(3)
        assert archive.rows and chassis.plan_rows and archive is capture.version_archive_scope(3)
        assert not _reaches(archive, capture)
        held, lazy = live.history_documents(3), live.history_documents(1)
        assert held is capture.saved_history_documents(3) and lazy is live.history_documents(1)
        assert lazy.algorithm == {"mode": "improve"}
        assert _reaches(lazy, conn) and _reaches(lazy, capture.read_seal)
        for documents in (held, lazy):
            assert not _reaches(documents, live) and not _reaches(documents, capture)
        with pytest.raises(RuntimeError, match="sealed production facts capture"):
            capture.history_column_reader(1)("material_policy_json")
        conn.execute("UPDATE ScheduleHistory SET plan_ref=plan_ref WHERE version=1")
        conn.commit()
        with pytest.raises(FactsChanged):
            _ = lazy.material_policy


@pytest.mark.parametrize("variant", ["saved", "duplicate_operation", "unknown_role"])
def test_history_operation_effort_is_admitted_once_into_entries_by_operation_ref(plan_api, variant):
    ref = plan_api.ref()
    with plan_api.db() as conn:
        op_id, operation_ref = conn.execute("SELECT op_id, operation_ref FROM Schedule WHERE version=3").fetchone()
        item = dict(
            OperationEffort(op_id=op_id, batch_id="CAT-B", piece_id=None, source="internal", target_quantity=2,
                            remaining_quantity=2, execution_target_quantity=2, execution_quantity_basis="batch",
                            setup_standard_us=HOUR_US // 2, processing_standard_us=3 * HOUR_US,
                            required_standard_us=7 * HOUR_US // 2).to_dict(),
            operation_ref=operation_ref,
        )
        items = {"saved": [item], "duplicate_operation": [item, item],
                 "unknown_role": [dict(item, requirement_role="guessed")]}[variant]
        conn.execute(
            "UPDATE ScheduleHistory SET operation_effort_json=? WHERE version=3",
            (canonical_json({"effort_basis": OperationEffortBasis.RUNTIME_REQUIREMENT_V1.value, "items": items}),),
        )
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        context = PlanReadContext(conn)
        with context.read_scope():
            entry, _ = context.selected(ref)
            documents = context.history_documents(entry.version)
            if variant == "saved":
                assert documents.operation_effort == {operation_ref: item}
            else:
                # 条目损坏与文档读不出是同一种存储损坏。
                with pytest.raises(StoredJsonCorrupt):
                    _ = documents.operation_effort
        conn.rollback()


def test_corrupt_stored_history_document_is_a_storage_failure(plan_api):
    ref = plan_api.ref()
    with plan_api.db() as conn:
        conn.execute("UPDATE ScheduleHistory SET algorithm_json=? WHERE version=3", ("[]",))
    # 工作区算法摘要损坏直接以 500 storage_failure 暴露。
    assert_error(plan_api.get("/" + ref + "/workspace"), "storage_failure", status=500)


def test_selected_plan_context_calendar_days_and_midnight_point_exclusion(plan_api, monkeypatch):
    d0, d1, d2 = date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 2)
    t_start = datetime(2026, 1, 1, 0, 0)
    t_end_mid = datetime(2026, 1, 2, 0, 0)
    t_end_day = datetime(2026, 1, 2, 8, 0)
    t_us = datetime(2026, 1, 1, 23, 59, 59, 999999)

    def days(start, end, end_inclusive=False):
        span = calendar_read_span(LocalWindow(start, end, end_inclusive=end_inclusive))
        assert span.natural_days == span.policy_days - 1
        return span.first_policy_date, span.last_policy_date, span.policy_days

    # 半开范围止于午夜时不含午夜那一天；计划跨度止于午夜的点事件（ScheduleHistory.end_includes_point）时含。
    assert days(t_start, t_end_mid) == (d0, d1, 2)
    assert days(t_start, t_end_mid, end_inclusive=True) == (d0, d2, 3)
    assert days(t_start, t_end_day) == (d0, d2, 3)
    # 只有点事件的计划跨度起止相同，终点那一天也算。
    assert days(t_end_mid, t_end_mid, end_inclusive=True) == (d1, d2, 2)
    assert days(t_end_day, t_end_day, end_inclusive=True) == (d1, d2, 2)
    assert days(t_us, t_end_mid) == (d0, d1, 2)

    calendar_calls = []
    original_calendar = CalendarFacts.calendar

    def tracked_calendar(self, first_iso, last_iso, operators):
        calendar_calls.append((first_iso, last_iso))
        return original_calendar(self, first_iso, last_iso, operators)

    monkeypatch.setattr(CalendarFacts, "calendar", tracked_calendar)
    ref = plan_api.ref()
    limit_start = datetime(2016, 1, 1, 0, 0)

    def read_natural_days(natural_days):
        limit_end = limit_start + timedelta(days=natural_days)
        scope = PlanReadScope(ref, limit_start.isoformat(), limit_end.isoformat())
        with plan_api.db() as conn:
            conn.execute("BEGIN")
            context = PlanReadContext(conn)
            with context.read_scope():
                entry, _ = context.selected(ref)
                point_us = datetime_to_us(limit_start + timedelta(hours=8))
                base_row = dict(context.schedule_rows(entry.version)[0], is_point_event=1, start_us=point_us,
                                end_us=point_us)
                resources = context.resource_identities([base_row])
                selected = calendar_context.SelectedPlanContext(
                    [base_row], scope.window,
                    scope.time_scope({"start": limit_start.isoformat(), "end": limit_end.isoformat()}),
                )
                occupancy = context.version_occupancy(entry.version, [base_row])
                calendar = read_plan_calendar(conn, selected=selected, occupancy=occupancy)
            conn.rollback()
        return plan_capacity_projections(calendar, scope=scope, resources=resources, selected=selected,
                                         occupancy=occupancy)[0]

    # 3660 个可查询自然日（3661 个策略日）照常读日历；再多一天按范围上限降级、不读日历。
    assert read_natural_days(3660)["state"] == "available"
    assert calendar_calls == [("2015-12-31", "2026-01-07")]
    limited = read_natural_days(3661)
    assert limited["state"] != "available"
    assert [item["code"] for item in limited["issues"]] == ["calendar_range_limit"]
    assert calendar_calls == [("2015-12-31", "2026-01-07")]


def _publish_plan_ending_in_midnight_point(plan_api):
    """发布第 4 版：班内一道正时长工序，另一道零工时点事件落在午夜 00:00、独占尾部设备人员，于是完整计划止于这个
    点事件（ScheduleHistory.end_includes_point）。返回计划编号与点事件的任务编号。"""
    with plan_api.db() as conn:
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('TAIL-M','Tail machine')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('TAIL-O','Tail operator')")
        first = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM BatchOperations").fetchone()[0]
        conn.executemany(
            "INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_name,setup_us,unit_us) "
            "VALUES (?,?,'CAT-B',?,'End op',0,0)",
            ((first, "END-1", 10), (first + 1, "END-2", 11)),
        )
        ref = publish_official_plan(conn, 4, [
            {"op_id": first, "machine_id": "PRIVATE-M1", "operator_id": "PRIVATE-O1",
             "start_time": "2026-09-09T08:30:00", "end_time": "2026-09-09T10:30:00"},
            {"op_id": first + 1, "machine_id": "TAIL-M", "operator_id": "TAIL-O",
             "start_time": "2026-09-10T00:00:00", "end_time": "2026-09-10T00:00:00"},
        ])
        point_task = conn.execute("SELECT task_ref FROM Schedule WHERE version=4 AND op_id=?", (first + 1,)).fetchone()[0]
    return ref, point_task


def test_full_plan_ending_in_a_midnight_point_checks_and_counts_that_point(plan_api):
    """完整计划止于午夜点事件时，末端那一刻也在计划跨度内：正式计划页的行约束核对它、占用把它计入所在设备人员的工序
    与任务，末端点所在自然日进入日历视界（内核不以窗口越界拒绝）。"""
    ref, point_task = _publish_plan_ending_in_midnight_point(plan_api)
    workspace = plan_api.read("/" + ref + "/workspace")
    data = workspace["data"]
    assert data["plan_span"] == {"start": "2026-09-09T08:30:00", "end": "2026-09-10T00:00:00", "end_inclusive": True}
    capacity = plan_api.read("/" + ref + "/capacity", snapshot_ref=workspace["meta"]["snapshot_ref"])["data"]
    assert data["projections"]["calendar"]["state"] == capacity["calendar"]["state"] == "available"
    for occupancy in (data["projections"]["occupancy"], capacity["occupancy"]):
        tail = {row["label"]: row for row in occupancy["resources"] if row["label"].startswith("Tail ")}
        assert set(tail) == {"Tail machine", "Tail operator"}
        for row in tail.values():
            assert row["state"] == "available" and row["operation_count"] == 1 and row["task_refs"] == [point_task]
            assert row["arranged_hours"] == row["occupied_hours"] == 0
        # 两道工序都被核对：都没登记授权与工种；只有午夜点事件落在班外（班表 08:30 起）。
        assert {item["code"]: item["operation_count"] for item in occupancy["issues"]} == {
            "assignment_not_authorized": 2, "assignment_outside_calendar": 1, "assignment_work_type_unknown": 2,
        }


def test_workspace_projects_calendar_constraints_occupancy_and_delivery_in_one_kernel_frame(plan_api, monkeypatch):
    """正式计划 /workspace 一次读：日历、行约束、占用与交期在读快照关闭后共用一帧内核调用；时间窗里没有批次时
    交期不置位、直接给出空汇总，帧里只剩另外三位。"""
    from core.infrastructure.kernel_session import KernelSession
    from core.infrastructure.wire_codec import (
        BIT_CALENDAR_DAYS,
        BIT_DELIVERY_VERDICT,
        BIT_PLAN_OCCUPANCY,
        BIT_ROW_CONSTRAINTS,
    )

    with plan_api.db() as conn:
        conn.execute("UPDATE Batches SET due_date='2026-09-20' WHERE batch_id='CAT-B'")
    ref, _ = _publish_plan_ending_in_midnight_point(plan_api)
    masks = []
    original = KernelSession.project

    def project(session, request):
        masks.append(request.output_mask)
        return original(session, request)

    def projected(scope):
        with plan_api.db() as conn:
            conn.execute("BEGIN")
            reader = queries.WorkbenchPlanQueryService(conn)
            with reader.read_snapshot() as context:
                loaded = reader.workspace(context, scope)
            conn.rollback()
        masks.clear()
        with monkeypatch.context() as patch:
            patch.setattr(KernelSession, "project", project)
            return loaded.project()["projections"]

    capacity_bits = BIT_CALENDAR_DAYS | BIT_ROW_CONSTRAINTS | BIT_PLAN_OCCUPANCY
    whole = projected(PlanReadScope(ref))
    assert masks == [capacity_bits | BIT_DELIVERY_VERDICT]
    delivery = whole["delivery_risks"]
    assert [row["completion_state"] for row in delivery["items"]] == ["complete"]
    assert delivery["summary"]["state"] == "complete" and delivery["summary"]["known_on_time_count"] == 1
    assert whole["occupancy"]["state"] == "available"

    empty = projected(PlanReadScope(ref, "2026-09-12T00:00:00", "2026-09-13T00:00:00"))
    assert masks == [capacity_bits]
    assert empty["delivery_risks"]["items"] == [] and empty["delivery_risks"]["summary"]["batch_count"] == 0
    assert empty["delivery_risks"]["summary"]["state"] == "not_applicable"


def test_workspace_window_reads_schedule_rows_only_for_the_window_with_or_without_baseline(plan_api, monkeypatch):
    """工作区时间窗读取：没有对照基准与有可读基准时，排程行都只按窗口读 1 次、不读整版；窗口超限在读基准摘要前就按 413 拒绝；
    公开目录游标翻到尾页，任务续页与无匹配时间窗的空页照常。"""
    from core.models.workbench_command import WorkbenchCommandRejected

    with plan_api.db() as conn:
        add_tasks(conn, 1, start="2026-09-10T08:00:00", end="2026-09-10T09:00:00")
    ref = plan_api.ref(3)
    scope = PlanReadScope(ref, NIGHT_START, NIGHT_END)

    calls = []
    original_rows = SchedulePlanQueryRepository.list_schedule_rows

    def tracked_rows(repo, *, version, window=None, page=None, **kwargs):
        calls.append((version, window is not None, page))
        return original_rows(repo, version=version, window=window, page=page, **kwargs)

    monkeypatch.setattr(SchedulePlanQueryRepository, "list_schedule_rows", tracked_rows)

    # 1. 无基准时：排程行只按窗口读 1 次，不读整版。
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        reader = queries.WorkbenchPlanQueryService(conn)
        with reader.read_snapshot() as context:
            loaded = reader.workspace(context, scope)
        conn.rollback()
        data = loaded.project()
    assert data["projections"]["baseline"]["state"] == "unavailable"
    assert data["projections"]["baseline"]["reason_code"] == "no_adoption_baseline"
    assert calls == [(3, True, None)]

    # 2. 经正常正式发布路径创建带基准的 v4：基准可读时排程行同样只按窗口读 1 次，不整版预读。
    with plan_api.db() as conn:
        v3_rows = [
            {
                "op_id": row["op_id"],
                "machine_id": row["machine_id"],
                "operator_id": row["operator_id"],
                "start_time": row["start_time"],
                "end_time": row["end_time"],
            }
            for row in conn.execute(
                "SELECT op_id, machine_id, operator_id, start_time, end_time FROM Schedule WHERE version=3 ORDER BY id"
            )
        ]
        v4_ref = publish_official_plan(conn, 4, v3_rows)
    v4_scope = PlanReadScope(v4_ref, NIGHT_START, NIGHT_END)
    calls.clear()
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        reader = queries.WorkbenchPlanQueryService(conn)
        with reader.read_snapshot() as context:
            loaded = reader.workspace(context, v4_scope)
        conn.rollback()
        data = loaded.project()
    assert data["projections"]["baseline"]["state"] == "available"
    assert data["projections"]["baseline"]["baseline_plan"]["plan_ref"] == ref
    assert calls == [(4, True, None)]

    # 3. 有可读基准但窗口超限时：基准摘要留在 _bound_window 之后，不跑 read_baseline_summary。
    with monkeypatch.context() as patch:
        patch.setattr(queries, "MAX_WINDOW_OPERATIONS", 0)
        patch.setattr(
            SchedulePlanQueryRepository,
            "read_baseline_summary",
            lambda *a, **kw: pytest.fail("窗口超限拒绝前不应读取基准摘要"),
        )
        with plan_api.db() as conn:
            conn.execute("BEGIN")
            reader = queries.WorkbenchPlanQueryService(conn)
            with reader.read_snapshot() as context:
                with pytest.raises(WorkbenchCommandRejected) as rejected:
                    reader.workspace(context, v4_scope)
            conn.rollback()
    assert rejected.value.code == "query_too_large" and rejected.value.status == 413

    # 4. 公开目录路由实际签发的 next_cursor 翻至尾页，公开任务路由验证真实续页与无匹配时间窗空页。
    first_catalog = plan_api.read(collection="history", size=3)
    assert [row["version"] for row in first_catalog["data"]["plans"]] == [4, 3, 2]
    assert [row["is_current_official"] for row in first_catalog["data"]["plans"]] == [True, False, False]
    assert first_catalog["data"]["page"]["has_more"] is True
    issued_cursor = first_catalog["data"]["page"]["next_cursor"]
    assert issued_cursor is not None
    tail_catalog = plan_api.read(
        collection="history",
        size=3,
        cursor=issued_cursor,
        snapshot_ref=first_catalog["meta"]["snapshot_ref"],
    )
    assert [row["version"] for row in tail_catalog["data"]["plans"]] == [1]
    assert [row["is_current_official"] for row in tail_catalog["data"]["plans"]] == [False]
    assert tail_catalog["data"]["page"]["has_more"] is False
    assert tail_catalog["data"]["page"]["next_cursor"] is None

    full_ws = plan_api.read("/" + v4_ref + "/workspace")
    ws_snap = full_ws["meta"]["snapshot_ref"]
    assert len(full_ws["data"]["tasks"]) == 2
    second_task_page = plan_api.read("/" + v4_ref + "/tasks", snapshot_ref=ws_snap, page=2, size=1)
    assert [row["task_ref"] for row in second_task_page["data"]["tasks"]] == [full_ws["data"]["tasks"][1]["task_ref"]]
    assert second_task_page["data"]["page"]["has_more"] is False

    empty_window = {"range_start": "2026-09-12T00:00:00", "range_end": "2026-09-13T00:00:00"}
    empty_ws = plan_api.read("/" + v4_ref + "/workspace", **empty_window)
    empty_tasks = plan_api.read(
        "/" + v4_ref + "/tasks",
        snapshot_ref=empty_ws["meta"]["snapshot_ref"],
        page=1,
        size=10,
        **empty_window,
    )
    assert empty_tasks["data"]["tasks"] == [] and empty_tasks["data"]["task_count"] == 0
    assert empty_tasks["data"]["page"]["has_more"] is False


def test_narrow_window_workspace_counts_scoped_gantt_nodes_without_returning_the_node_list(plan_api, monkeypatch):
    """R2-MIN-4：50 道工序、仅 1 道落窗时，正式计划窄窗首屏不返节点列表，且跨批关键链并入计数一致。"""
    base = datetime(2026, 9, 14, 8, 0)
    rows_spec = []
    with plan_api.db() as conn:
        conn.execute("INSERT OR IGNORE INTO Parts(part_no, part_name) VALUES ('PART-A', 'Part A')")
        # B-WIN 含 3 道工序：仅第 1 道落在窄窗 [08:00, 08:30)，其余 2 道在窗外；配足交期不触发超期诊断。
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, quantity, due_date) VALUES ('B-WIN', 'PART-A', 1, '2026-09-20')"
        )
        win_ops = [
            conn.execute(
                "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) "
                "VALUES (?, 'B-WIN', ?, '车削', 0, 3600000000)",
                (f"OP-WIN-{seq}", seq),
            ).lastrowid
            for seq in (1, 2, 3)
        ]
        rows_spec.append(
            {
                "op_id": win_ops[0],
                "machine_id": "PRIVATE-M1",
                "operator_id": "PRIVATE-O1",
                "start_time": base.isoformat(),
                "end_time": (base + timedelta(minutes=20)).isoformat(),
            }
        )
        for offset, op_id in enumerate(win_ops[1:], start=1):
            t0 = base + timedelta(minutes=60 + (offset - 1) * 20)
            rows_spec.append(
                {
                    "op_id": op_id,
                    "machine_id": "PRIVATE-M1",
                    "operator_id": "PRIVATE-O1",
                    "start_time": t0.isoformat(),
                    "end_time": (t0 + timedelta(minutes=20)).isoformat(),
                }
            )
        # B-BRIDGE 的首道在 CRIT-M1 上衔接 B-CRIT（属关键链），第二道在 PRIVATE-M1 上早完工（非关键旁观节点）。
        conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('CRIT-M1', 'Critical Machine')")
        conn.execute("INSERT INTO Operators(operator_id, name) VALUES ('CRIT-O1', 'Critical Operator')")
        conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B-BRIDGE', 'PART-A', 1)")
        bridge_crit_op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) "
            "VALUES ('OP-BRIDGE-1', 'B-BRIDGE', 1, '车削', 0, 3600000000)"
        ).lastrowid
        bridge_bystander_op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) "
            "VALUES ('OP-BRIDGE-2', 'B-BRIDGE', 2, '车削', 0, 600000000)"
        ).lastrowid
        rows_spec.append(
            {
                "op_id": bridge_crit_op_id,
                "machine_id": "CRIT-M1",
                "operator_id": "CRIT-O1",
                "start_time": (base + timedelta(minutes=30)).isoformat(),
                "end_time": (base + timedelta(minutes=90)).isoformat(),
            }
        )
        rows_spec.append(
            {
                "op_id": bridge_bystander_op_id,
                "machine_id": "PRIVATE-M1",
                "operator_id": "PRIVATE-O1",
                "start_time": (base + timedelta(minutes=100)).isoformat(),
                "end_time": (base + timedelta(minutes=110)).isoformat(),
            }
        )
        # B-CRIT 在独立资源上连续运行 10 小时（全部在窄窗 [08:00, 08:30) 之外），衔接 OP-BRIDGE-1 构成整份计划唯一关键链。
        conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B-CRIT', 'PART-A', 1)")
        for seq in range(1, 6):
            op_id = conn.execute(
                "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) "
                "VALUES (?, 'B-CRIT', ?, '车削', 0, 7200000000)",
                (f"OP-CRIT-{seq}", seq),
            ).lastrowid
            t0 = base + timedelta(minutes=90, hours=(seq - 1) * 2)
            rows_spec.append(
                {
                    "op_id": op_id,
                    "machine_id": "CRIT-M1",
                    "operator_id": "CRIT-O1",
                    "start_time": t0.isoformat(),
                    "end_time": (t0 + timedelta(hours=2)).isoformat(),
                }
            )
        # 其余 7 个批次共 40 道窗外短工序（10:00..12:00，远早于关键链 19:30 结束），总计 3 + 2 + 5 + 40 = 50 道工序。
        other_idx = 0
        for b_idx in range(1, 8):
            batch_id = f"B-OTHER-{b_idx}"
            conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES (?, 'PART-A', 1)", (batch_id,))
            seq_count = 4 if b_idx == 7 else 6
            for seq in range(1, seq_count + 1):
                op_id = conn.execute(
                    "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) "
                    "VALUES (?, ?, ?, '车削', 0, 720000000)",
                    (f"OP-OTHER-{b_idx}-{seq}", batch_id, seq),
                ).lastrowid
                t0 = base + timedelta(hours=2, minutes=other_idx * 3)
                other_idx += 1
                rows_spec.append(
                    {
                        "op_id": op_id,
                        "machine_id": "PRIVATE-M1",
                        "operator_id": "PRIVATE-O1",
                        "start_time": t0.isoformat(),
                        "end_time": (t0 + timedelta(minutes=3)).isoformat(),
                    }
                )
        assert len(rows_spec) == 50
        v4_ref = publish_official_plan(conn, 4, rows_spec)
        bridge_crit_task_ref = conn.execute(
            "SELECT task_ref FROM Schedule WHERE version=4 AND op_id=?", (bridge_crit_op_id,)
        ).fetchone()[0]
        bridge_bystander_task_ref = conn.execute(
            "SELECT task_ref FROM Schedule WHERE version=4 AND op_id=?", (bridge_bystander_op_id,)
        ).fetchone()[0]

    narrow_query = {
        "range_start": base.isoformat(),
        "range_end": (base + timedelta(minutes=30)).isoformat(),
    }
    from data.repositories.schedule_version_archive_repo import ScheduleVersionArchiveRepository

    graph_row_reads = []
    relations_reads = []
    orig_gantt_rows = SchedulePlanQueryRepository.list_gantt_graph_rows
    orig_relations = ScheduleVersionArchiveRepository.get_version_relations_json

    def tracked_gantt_rows(repo, version, *args, **kwargs):
        graph_row_reads.append(version)
        return orig_gantt_rows(repo, version, *args, **kwargs)

    def tracked_relations(repo, version):
        relations_reads.append(version)
        return orig_relations(repo, version)

    with monkeypatch.context() as guard:
        guard.setattr(SchedulePlanQueryRepository, "list_gantt_graph_rows", tracked_gantt_rows)
        guard.setattr(ScheduleVersionArchiveRepository, "get_version_relations_json", tracked_relations)
        ws_res = plan_api.read("/" + v4_ref + "/workspace", **narrow_query)
        # 窄窗首屏完全不读甘特节点列表与前驱关系表；节点计数直走 ScheduleCriticalChain SQL，响应不含节点列表。
        assert graph_row_reads == []
        assert relations_reads == []
        assert ws_res["data"]["task_count"] == 1
        ws_graph = ws_res["data"]["gantt_graph"]
        assert ws_graph["nodes"] == []
        assert ws_graph["nodes_complete"] is False
        # B-WIN 全批 3 道 + 关键链节点（B-BRIDGE 首道 1 道 + B-CRIT 5 道）= 9 道节点；B-BRIDGE 非关键旁观节点已裁除。
        assert ws_graph["node_count"] == 9

        full_graph_res = plan_api.read(
            "/" + v4_ref + "/gantt-graph",
            snapshot_ref=ws_res["meta"]["snapshot_ref"],
            **narrow_query,
        )
        # 同探针正对照：/gantt-graph 真实命中 V4 的节点列表与前驱关系读取，确保零读断言非空探针假绿。
        assert graph_row_reads == [4]
        assert relations_reads == [4]
    full_graph = full_graph_res["data"]["gantt_graph"]
    assert len(full_graph["nodes"]) == ws_graph["node_count"] == 9
    node_refs = {node["task_ref"] for node in full_graph["nodes"]}
    assert bridge_crit_task_ref in node_refs
    assert bridge_bystander_task_ref not in node_refs
    assert {node["batch_id"] for node in full_graph["nodes"]} == {"B-WIN", "B-BRIDGE", "B-CRIT"}

    # 基准越界页照报总数、返回空页；工作区首读正常签发读票、超字节上限 413 零签发孤儿票。
    with plan_api.db() as conn:
        total, paged, b_map, a_map = SchedulePlanQueryRepository(conn).page_baseline_pairs(
            base_version=3, selected_version=4, window=None, offset=9999, limit=50
        )
    assert total > 0 and paged == [] and b_map == {} and a_map == {}

    from web.routes.workbench import plan_reads as plan_reads_route

    issued_calls = []
    orig_issue = plan_reads_route.issue_read_facts_text

    def spy_issue(*args, **kwargs):
        result = orig_issue(*args, **kwargs)
        issued_calls.append(result["snapshot_ref"])
        return result

    with monkeypatch.context() as mp_issue:
        mp_issue.setattr(plan_reads_route, "issue_read_facts_text", spy_issue)
        ok_ws = plan_api.client.get(f"/api/workbench/v1/plans/{v4_ref}/workspace", query_string=narrow_query)
        assert ok_ws.status_code == 200
        assert len(issued_calls) == 1
        assert ok_ws.get_json()["meta"]["snapshot_ref"] == issued_calls[0]
        issued_calls.clear()
        mp_issue.setattr(plan_reads_route, "MAX_WINDOW_RESPONSE_BYTES", 64)
        over_ws = plan_api.client.get(f"/api/workbench/v1/plans/{v4_ref}/workspace", query_string=narrow_query)
        assert over_ws.status_code == 413
        assert issued_calls == []
