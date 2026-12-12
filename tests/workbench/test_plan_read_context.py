"""One request captures plan facts once and keeps input bindings strict."""

import json
from collections import Counter
from copy import deepcopy
from datetime import date, datetime, timedelta

import pytest

from core.algorithm_contracts.operation_effort import RUNTIME_REQUIREMENT_BASIS, OperationEffort
from core.models.content import StoredJsonCorrupt
from core.models.workbench_plan_scope import PlanReadScope
from core.services.capacity.plan_calendar_io import CalendarFacts
from core.services.workbench.plan import calendar_context, projection, queries
from core.services.workbench.plan.calendar import project_plan_calendar
from core.services.workbench.plan.read_context import PlanReadContext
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

# 窄窗交付按这一版自己的排程行单表窄列读跨窗整批（不联设备人员、不反查活表批次工序）。
_DELIVERY_ROWS_SQL = (
    "SELECT S.ID, S.TASK_REF, S.BATCH_ID, S.OPERATION_REF, S.START_US, S.END_US, S.BASIS_KIND "
    "FROM SCHEDULE S WHERE S.VERSION = "
)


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
            data, _ = reader.workspace(context, scope)
            assert captures["raw", 3, True] == 1 and captures["raw", 3, False] == 0
            entry, _ = context.selected(ref)
            rows = context.schedule_rows(entry.version)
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
        assert captured_ctx.calendar_days == (
            scope.window.start.date() - timedelta(days=1),
            (scope.window.end - timedelta(microseconds=1)).date(),
            3,
        )
        assert not any("SELECT schema_version FROM pragma_schema_version" in sql for sql in statements)
        assert sum("FROM ScheduleHistory WHERE plan_ref = '" + ref + "'" in sql for sql in statements) == 1
        assert not any("plan_ref" in sql and "FROM ScheduleHistory WHERE version = 3" in sql for sql in statements)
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


def test_20k_saved_plan_is_selectable_and_one_day_reads_200_tasks_from_one_capture(plan_api, monkeypatch, record_property):
    with plan_api.db() as conn:
        first_extra = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM BatchOperations").fetchone()[0]
        extra_ids = list(range(first_extra, first_extra + 19999))
        conn.executemany(
            "INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_name,setup_hours,unit_hours) "
            "VALUES (?,?,'CAT-B',?,'Extra op',0,0)",
            ((op, "EXTRA-" + str(op), op) for op in extra_ids),
        )
        conn.executemany(
            "INSERT INTO Machines(machine_id,name) VALUES (?,?)",
            [("M" + str(index), "Machine " + str(index)) for index in range(201)],
        )
        conn.executemany(
            "INSERT INTO Operators(operator_id,name) VALUES (?,?)",
            [("O" + str(index), "Operator " + str(index)) for index in range(201)],
        )
        operation_ids = [1] + extra_ids
        start = datetime(2026, 1, 1, 8)
        insert_schedule_rows(
            conn,
            4,
            [
                {
                    "op_id": operation_id,
                    "start_time": (start + timedelta(days=index // 200)).isoformat(),
                    "end_time": (start + timedelta(days=index // 200, hours=1)).isoformat(),
                    "machine_id": "M" + str(index % 201),
                    "operator_id": "O" + str(index % 201),
                }
                for index, operation_id in enumerate(operation_ids)
            ],
        )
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

    plan_api.statements.clear()
    scope = {"range_start": "2026-01-01T00:00:00", "range_end": "2026-01-02T00:00:00"}
    result = plan_api.read("/" + ref + "/workspace", **scope)
    data = result["data"]
    assert data["task_count"] == len(data["tasks"]) == 200 and data["tasks_complete"]
    delivery, = data["projections"]["delivery_risks"]["items"]
    assert delivery["operation_count"] == delivery["scheduled_operation_count"] == 20000
    statements = [" ".join(sql.split()).upper() for sql in plan_api.statements]
    captures = [sql for sql in statements if "FROM SCHEDULE S" in sql and "S.MACHINE_LABEL" in sql]
    assert len(captures) == 1
    assert "LEFT JOIN MACHINES" not in captures[0] and "LEFT JOIN OPERATORS" not in captures[0]
    assert "S.IS_POINT_EVENT = 0 AND S.START_US <" in captures[0]
    narrow_delivery = [sql for sql in statements if sql.startswith(_DELIVERY_ROWS_SQL) and "MACHINES" not in sql]
    assert len(narrow_delivery) == 1
    # 窄窗交付只按命中批次成批点查这一版的批次头与待料工序，不整版读出再筛。
    archive_reads = [sql for sql in statements
                     if "FROM SCHEDULEVERSIONBATCHES WHERE" in sql or "FROM SCHEDULEDEFERREDOPERATIONS WHERE" in sql]
    heads_read, deferred_read = archive_reads
    assert heads_read.endswith("FROM SCHEDULEVERSIONBATCHES WHERE VERSION = 4 AND BATCH_ID IN "
                               "(SELECT VALUE FROM JSON_EACH('[\"CAT-B\"]')) ORDER BY BATCH_ID")
    assert "FROM SCHEDULEDEFERREDOPERATIONS WHERE VERSION = 4 AND BATCH_REF IN (SELECT VALUE FROM JSON_EACH(" in deferred_read
    assert not any("BATCHOPERATIONS" in sql or "FROM BATCHES" in sql for sql in statements)
    assert not any(sql.startswith("SELECT MACHINE_ID,NAME FROM MACHINES WHERE MACHINE_ID IN (") for sql in statements)
    assert not any(sql.startswith("SELECT OPERATOR_ID,NAME FROM OPERATORS WHERE OPERATOR_ID IN (") for sql in statements)
    record_property("complete_source_rows", 20000)
    record_property("visible_task_count", data["task_count"])
    record_property("source_capture_queries", len(captures))


def test_plan_endpoints_project_only_requested_slices_and_share_snapshot_state(plan_api, monkeypatch, tmp_path):
    with plan_api.db() as conn:
        first_extra = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM BatchOperations").fetchone()[0]
        extra_ids = list(range(first_extra, first_extra + 5000))
        conn.executemany(
            "INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_name,setup_hours,unit_hours) "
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
            "build_plan_baseline_page",
            "project_plan_calendar",
            "project_plan_occupancy",
            "admit_plan_delivery",
            "plan_gantt_graph",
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
        for attr in ("project_plan_calendar", "project_plan_occupancy", "admit_plan_delivery", "plan_gantt_graph"):
            patch.setattr(queries, attr, lambda *a, **kw: pytest.fail(f"baseline_comparison called {attr}"))
        baseline = follow_up_fixture(plan_api, "5001-task baseline", whole, "baseline", page=1, size=5000)
    assert baseline["payload"]["meta"]["snapshot_ref"] == token
    assert projected_counts == []
    assert storage_calls == []

    storage_calls.clear()
    with monkeypatch.context() as patch:
        for attr in ("build_plan_baseline_page", "project_plan_calendar", "project_plan_occupancy", "admit_plan_delivery"):
            patch.setattr(queries, attr, lambda *a, **kw: pytest.fail(f"gantt_graph called {attr}"))
        graph = follow_up_fixture(plan_api, "5001-task gantt graph", whole, "gantt_graph")
    assert graph["payload"]["meta"]["snapshot_ref"] == token
    assert projected_counts == []
    assert storage_calls == []

    storage_calls.clear()
    with monkeypatch.context() as patch:
        for attr in ("build_plan_baseline_page", "admit_plan_delivery", "plan_gantt_graph"):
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
        for attr in ("build_plan_baseline_page", "project_plan_calendar", "project_plan_occupancy", "plan_gantt_graph"):
            patch.setattr(queries, attr, lambda *a, **kw: pytest.fail(f"export_workspace called {attr}"))
        export_res = plan_api.get("/" + ref + "/export", snapshot_ref=token, format="csv")
    assert export_res.status_code == 200
    assert export_res.headers["X-Workbench-Snapshot-Ref"] == token
    assert export_res.headers["X-Workbench-Row-Count"] == "5001"
    assert projected_counts == [5001]
    assert storage_calls == [(4, None)]

    # 按时间窗导出只做 1 次窗口宽表联查，交付风险按这一版排程行单表窄列统计跨窗整批完工（零二次宽联查）。
    window_scope = {"range_start": "2026-09-09T08:00:00", "range_end": "2026-09-09T09:00:00"}
    window_ws = plan_api.read("/" + ref + "/workspace", **window_scope)
    window_token = window_ws["meta"]["snapshot_ref"]
    storage_calls.clear()
    plan_api.statements.clear()
    window_export = plan_api.get("/" + ref + "/export", snapshot_ref=window_token, format="csv", **window_scope)
    assert window_export.status_code == 200
    assert window_export.headers["X-Workbench-Row-Count"] == "60"
    assert storage_calls == [(4, None)]
    export_sql = [" ".join(sql.split()).upper() for sql in plan_api.statements]
    wide_reads = [sql for sql in export_sql if "FROM SCHEDULE S" in sql and "S.MACHINE_LABEL" in sql]
    narrow_delivery = [sql for sql in export_sql if sql.startswith(_DELIVERY_ROWS_SQL) and "MACHINES" not in sql]
    assert len(wide_reads) == 1
    assert "LEFT JOIN MACHINES" not in wide_reads[0] and "LEFT JOIN OPERATORS" not in wide_reads[0]
    assert len(narrow_delivery) == 1
    # 交付只读这一版自己的排程行、版本批头与待料工序，不反查活表批次与批次工序。
    assert not any("BATCHOPERATIONS" in sql or "FROM BATCHES" in sql for sql in export_sql)
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        reader = queries.WorkbenchPlanQueryService(conn)
        with reader.read_snapshot() as context:
            exported_ws, _ = reader.export_workspace(context, PlanReadScope(ref, **window_scope))
        conn.rollback()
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
    statements = []
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        conn.set_trace_callback(statements.append)
        try:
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
        finally:
            conn.set_trace_callback(None)
        conn.rollback()
    # 同一作用域每份文档只单列查一次并解码一次；没读的物料策略既不查库也不解码。
    assert decoded[algorithm_text] == 1
    assert decoded[policy_text] == 0
    assert sum("SELECT algorithm_json FROM ScheduleHistory WHERE version =" in s for s in statements) == 1
    assert sum("SELECT operation_effort_json FROM ScheduleHistory WHERE version =" in s for s in statements) == 1
    assert not any("material_policy_json" in s for s in statements)


@pytest.mark.parametrize("variant", ["saved", "duplicate_operation", "unknown_role"])
def test_history_operation_effort_is_admitted_once_into_entries_by_operation_ref(plan_api, variant):
    ref = plan_api.ref()
    with plan_api.db() as conn:
        op_id, operation_ref = conn.execute("SELECT op_id, operation_ref FROM Schedule WHERE version=3").fetchone()
        item = dict(
            OperationEffort(op_id=op_id, batch_id="CAT-B", piece_id=None, source="internal", target_quantity=2,
                            remaining_quantity=2, setup_standard_hours=0.5, processing_standard_hours=3,
                            required_standard_hours=3.5).to_dict(),
            operation_ref=operation_ref,
        )
        items = {"saved": [item], "duplicate_operation": [item, item],
                 "unknown_role": [dict(item, requirement_role="guessed")]}[variant]
        conn.execute(
            "UPDATE ScheduleHistory SET operation_effort_json=? WHERE version=3",
            (canonical_json({"effort_basis": RUNTIME_REQUIREMENT_BASIS, "items": items}),),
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


@pytest.mark.parametrize(
    "column, stored, path",
    [
        ("algorithm_json", "[]", "/workspace"),
        ("gantt_graph_json", "{", "/workspace"),
    ],
)
def test_corrupt_stored_history_document_is_a_storage_failure(plan_api, column, stored, path):
    ref = plan_api.ref()
    with plan_api.db() as conn:
        conn.execute("UPDATE ScheduleHistory SET " + column + "=? WHERE version=3", (stored,))
    # 工作区读取算法摘要与该版冻结分段（gantt_graph_json），任一损坏直接以 500 storage_failure 暴露。
    assert_error(plan_api.get("/" + ref + path), "storage_failure", status=500)


def test_selected_plan_context_calendar_days_and_midnight_point_exclusion(plan_api, monkeypatch):
    d0, d1, d2 = date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 2)
    t_start = datetime(2026, 1, 1, 0, 0)
    t_end_mid = datetime(2026, 1, 2, 0, 0)
    t_end_day = datetime(2026, 1, 2, 8, 0)
    t_us = datetime(2026, 1, 1, 23, 59, 59, 999999)

    def days(start, end, end_inclusive=False):
        return calendar_context.SelectedPlanContext([], LocalWindow(start, end, end_inclusive=end_inclusive), {}).calendar_days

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
    limit_end = limit_start + timedelta(days=3659)
    scope = PlanReadScope(ref, limit_start.isoformat(), limit_end.isoformat())
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        context = PlanReadContext(conn)
        with context.read_scope():
            entry, _ = context.selected(ref)
            point_us = datetime_to_us(limit_start + timedelta(hours=8))
            base_row = dict(context.schedule_rows(entry.version)[0], is_point_event=1, start_us=point_us, end_us=point_us)
            resources = context.resource_identities([base_row])
            selected = calendar_context.SelectedPlanContext(
                [base_row], scope.window, scope.time_scope({"start": limit_start.isoformat(), "end": limit_end.isoformat()}),
            )
            dto, _ = project_plan_calendar(conn, scope=scope, resources=resources, selected=selected,
                                           occupancy=context.version_occupancy(entry.version, [base_row]),
                                           include_windows=False)
        conn.rollback()
    assert dto["state"] == "available"
    assert calendar_calls == [("2015-12-31", "2026-01-06")]


def test_workspace_window_preloads_full_plan_only_when_baseline_is_readable(plan_api, monkeypatch):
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

    # 1. 无基准时：只做 1 次窗口宽 SQL，不做整版宽 SQL。
    with plan_api.db() as conn:
        conn.execute("BEGIN")
        reader = queries.WorkbenchPlanQueryService(conn)
        with reader.read_snapshot() as context:
            data, _ = reader.workspace(context, scope)
        conn.rollback()
    assert data["projections"]["baseline"]["state"] == "unavailable"
    assert data["projections"]["baseline"]["reason_code"] == "no_adoption_baseline"
    assert calls == [(3, True, None)]

    # 2. 经正常正式发布路径创建带基准的 v4：不再整版预热，只做 1 次窄窗口宽 SQL，基准摘要与交付各自走窄 SQL。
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
            data, _ = reader.workspace(context, v4_scope)
        conn.rollback()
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
    plan_api.statements.clear()
    tail_catalog = plan_api.read(
        collection="history",
        size=3,
        cursor=issued_cursor,
        snapshot_ref=first_catalog["meta"]["snapshot_ref"],
    )
    tail_history_sql = [s.upper() for s in plan_api.statements if "FROM SCHEDULEHISTORY" in s.upper()]
    assert len(tail_history_sql) == 1 and "SELECT VERSION, PLAN_REF FROM SCHEDULEHISTORY WHERE VERSION <" in tail_history_sql[0]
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


def test_narrow_window_workspace_counts_scoped_gantt_nodes_without_decoding_graph_json(plan_api, monkeypatch):
    """R2-MIN-4：50 道工序、仅 1 道落窗时，正式计划窄窗首屏不执行 SELECT gantt_graph_json，且跨批关键链并入计数一致。"""
    base = datetime(2026, 9, 14, 8, 0)
    rows_spec = []
    with plan_api.db() as conn:
        conn.execute("INSERT OR IGNORE INTO Parts(part_no, part_name) VALUES ('PART-A', 'Part A')")
        # B-WIN 含 3 道工序：仅第 1 道落在窄窗 [08:00, 08:30)，其余 2 道在窗外。
        conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B-WIN', 'PART-A', 1)")
        win_ops = [
            conn.execute(
                "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_hours, unit_hours) "
                "VALUES (?, 'B-WIN', ?, '车削', 0, 1)",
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
        # B-CRIT 在独立资源上连续运行 10 小时（全部在窄窗 [08:00, 08:30) 之外），构成整份计划唯一关键链。
        conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('CRIT-M1', 'Critical Machine')")
        conn.execute("INSERT INTO Operators(operator_id, name) VALUES ('CRIT-O1', 'Critical Operator')")
        conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B-CRIT', 'PART-A', 1)")
        for seq in range(1, 6):
            op_id = conn.execute(
                "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_hours, unit_hours) "
                "VALUES (?, 'B-CRIT', ?, '车削', 0, 2)",
                (f"OP-CRIT-{seq}", seq),
            ).lastrowid
            t0 = base + timedelta(minutes=30, hours=(seq - 1) * 2)
            rows_spec.append(
                {
                    "op_id": op_id,
                    "machine_id": "CRIT-M1",
                    "operator_id": "CRIT-O1",
                    "start_time": t0.isoformat(),
                    "end_time": (t0 + timedelta(hours=2)).isoformat(),
                }
            )
        # 其余 7 个批次共 42 道窗外短工序（10:00..12:06，远早于关键链 18:30 结束），总计 3 + 5 + 42 = 50 道工序。
        other_idx = 0
        for b_idx in range(1, 8):
            batch_id = f"B-OTHER-{b_idx}"
            conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES (?, 'PART-A', 1)", (batch_id,))
            for seq in range(1, 7):
                op_id = conn.execute(
                    "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_hours, unit_hours) "
                    "VALUES (?, ?, ?, '车削', 0, 0.2)",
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

    narrow_query = {
        "range_start": base.isoformat(),
        "range_end": (base + timedelta(minutes=30)).isoformat(),
    }
    plan_api.statements.clear()
    graph_reads = []
    read_document = SchedulePlanQueryRepository.get_history_document_column

    def tracked_document(repo, version, column):
        if column == "gantt_graph_json":
            graph_reads.append(version)
        return read_document(repo, version, column)

    with monkeypatch.context() as guard:
        guard.setattr(SchedulePlanQueryRepository, "get_history_document_column", tracked_document)
        ws_res = plan_api.read("/" + v4_ref + "/workspace", **narrow_query)
    # 同一读快照内窄窗首屏每个涉及版本（当前版 4 与对照基线版 3）至多只读 1 次 gantt_graph_json 供冻结段命中复用，
    # 且响应摘要不返节点列表。
    assert sorted(graph_reads) == [3, 4]
    assert ws_res["data"]["task_count"] == 1
    ws_graph = ws_res["data"]["gantt_graph"]
    assert ws_graph["nodes"] == []
    assert ws_graph["nodes_complete"] is False
    # B-WIN 全批 3 道 + 跨批关键链 B-CRIT 全批 5 道 = 8 道节点。
    assert ws_graph["node_count"] == 8

    full_graph_res = plan_api.read(
        "/" + v4_ref + "/gantt-graph",
        snapshot_ref=ws_res["meta"]["snapshot_ref"],
        **narrow_query,
    )
    full_graph = full_graph_res["data"]["gantt_graph"]
    assert len(full_graph["nodes"]) == ws_graph["node_count"] == 8
    assert {node["batch_id"] for node in full_graph["nodes"]} == {"B-WIN", "B-CRIT"}

    # R5-OD-9a + R5-OD-9b + R5-MIN-4 ④：cached_gantt_graph 死分支已移除；
    # 基准越界页零排序直返 400；工作区首读超字节上限 413 零签发孤儿票。
    assert "cached_gantt_graph" not in PlanReadContext.__dict__

    baseline_sql = []
    with plan_api.db() as conn:
        repo = SchedulePlanQueryRepository(conn)
        conn.set_trace_callback(baseline_sql.append)
        try:
            total, paged, b_map, a_map = repo.page_baseline_pairs(
                base_version=3, selected_version=4, window=None, offset=9999, limit=50
            )
        finally:
            conn.set_trace_callback(None)
    assert total > 0 and paged == [] and b_map == {} and a_map == {}
    assert len(baseline_sql) == 1
    assert "ORDER BY" not in baseline_sql[0] and "OVER()" not in baseline_sql[0]

    import inspect

    from core.services.workbench.facts.gantt_graph import project_scoped_gantt_graph
    from web.public_token_registry import _EXTENSION_KEY
    from web.routes.workbench import plan_reads as plan_reads_route

    assert tuple(inspect.signature(project_scoped_gantt_graph).parameters) == ("full_graph", "scoped_batch_ids")

    read_tokens = plan_api.client.application.extensions[_EXTENSION_KEY]["workbench-read-v1"]["tokens"]
    before_tokens = set(read_tokens)
    with monkeypatch.context() as mp_cap:
        mp_cap.setattr(plan_reads_route, "MAX_WINDOW_RESPONSE_BYTES", 64)
        over_ws = plan_api.client.get(f"/api/workbench/v1/plans/{v4_ref}/workspace", query_string=narrow_query)
    assert over_ws.status_code == 413
    assert set(read_tokens) == before_tokens
