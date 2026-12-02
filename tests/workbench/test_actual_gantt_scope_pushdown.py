"""实际甘特的计划完工日、时间窗与批次条件下推到计划基准读取：计划行就是自己的计划基准，读出的行与计划读取的行同形，
批次编号整串精确匹配；资源筛选只把能命中它的工序送进台账，资源下拉仍列整个窗口的计划与实际资源。"""

import re
from datetime import date, datetime

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.execution.actual_gantt_scope import ActualGanttScope
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.shared.local_datetime import LocalWindow, plan_finish_bounds_us
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.schedule_batch_support import (
    assert_schedule_read_by_version_index,
    capture_statements,
    publish_batch_plan,
)

CASES = [
    (None, None, (), ["B1", "B2", "B4", "B3"]),
    (("2026-09-09", "2026-09-09"), None, (), ["B1"]),
    (("2026-09-10", "2026-09-11"), None, (), ["B2", "B4"]),
    (None, None, ("B4",), ["B4"]),
    (None, None, ("B9",), []),
    (None, None, ("B4", "B3"), ["B4", "B3"]),
    (None, None, ("B3", "B1"), ["B1", "B3"]),
    (("2026-09-10", "2026-09-12"), None, ("B1", "B3"), ["B3"]),
    (("2026-09-09", "2026-09-12"), ("2026-09-10T00:00:00", "2026-09-11T23:00:00"), ("B1", "B3"), ["B3"]),
]


def read_rows(conn, plan_ref, finish_dates, time_range, batch_ids):
    """与实际甘特读取同一条链路：先经 ActualGanttScope 准入（批次排好序、计划读范围定型），再按它读计划基准行。"""
    start, end = time_range or (None, None)
    first, last = finish_dates or (None, None)
    scope = ActualGanttScope(plan_ref, range_start=start, range_end=end, plan_finish_date_from=first,
                             plan_finish_date_to=last, batch_ids=batch_ids)
    # 完工日闭区间在准入时就算好，和实际甘特读取用的是同一份。
    expected = None if finish_dates is None else plan_finish_bounds_us(*map(date.fromisoformat, finish_dates))
    assert scope.finish_bounds_us == expected
    expected_window = None if time_range is None else LocalWindow(
        datetime.fromisoformat(start), datetime.fromisoformat(end), end_inclusive=False)
    assert scope.window == expected_window
    return SchedulePlannedBasisRepository(conn).list_rows(
        2, window=scope.window, finish_bounds_us=scope.finish_bounds_us, batch_ids=scope.batch_ids,
        task_ref=scope.task_ref)


@pytest.mark.parametrize(("finish_dates", "time_range", "batch_ids", "expected"), CASES)
def test_planned_basis_rows_apply_the_admitted_scope_and_keep_exact_batch_ids(
    ledger_case, finish_dates, time_range, batch_ids, expected
):
    plan_ref, ids = publish_batch_plan(ledger_case)
    rows = read_rows(ledger_case.conn, plan_ref, finish_dates, time_range, batch_ids)
    assert [row["schedule_id"] for row in rows] == [ids[batch] for batch in expected]


def test_planned_rows_read_by_planned_basis_match_the_plan_read_rows(ledger_case):
    """计划行就是自己的计划基准：整版按计划基准读出的行与计划读取给下游的行逐列相同、顺序相同。"""
    plan_ref, _ids = publish_batch_plan(ledger_case)
    with WorkbenchPlanQueryService(ledger_case.conn).read_snapshot() as context:
        plan_rows = context.schedule_rows(context.resolve(plan_ref))
    assert read_rows(ledger_case.conn, plan_ref, None, None, ()) == plan_rows


@pytest.mark.parametrize("finish_bounds_us", [None, plan_finish_bounds_us(date(2026, 9, 10), date(2026, 9, 11))])
def test_planned_basis_read_goes_through_version_index_and_point_lookups(ledger_case, monkeypatch, finish_bounds_us):
    case = ledger_case
    publish_batch_plan(case)
    repo = SchedulePlannedBasisRepository(case.conn)
    statements = capture_statements(monkeypatch, repo)
    rows = repo.list_rows(2, window=LocalWindow(datetime(2026, 9, 9), datetime(2026, 9, 13), end_inclusive=False),
                          finish_bounds_us=finish_bounds_us, batch_ids=("B2", "B3"), task_ref=None)
    assert [row["batch_id"] for row in rows] == (["B2", "B3"] if finish_bounds_us is None else ["B2"])
    ((sql, params),) = statements
    assert_schedule_read_by_version_index(case.conn, sql, params)
    steps = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
    # 计划行按主键自连到自己，其余行按工序反向点查计划行的部分索引；Schedule 哪一处都不整表扫。
    assert any(re.match(r"SEARCH (TABLE Schedule AS )?p USING INTEGER PRIMARY KEY", step) for step in steps), steps
    assert any("idx_schedule_planned_op_ver (operation_ref=? AND version<?)" in step for step in steps), steps
    assert not any(re.match(r"SCAN (TABLE Schedule|Schedule|s|p)\b", step) for step in steps), steps


def test_batch_ids_containing_nul_are_rejected_at_the_scope_boundary(ledger_case):
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        ActualGanttScope(ledger_case.plan_ref(1), batch_ids=("B1\x00other",))
    assert (rejected.value.code, rejected.value.status, str(rejected.value)) == (
        "invalid_input", 400, "批次范围必须是明确且不重复的批次编号集合。")


def test_view_items_requires_explicit_names_and_filters_cohort(ledger_case):
    from core.services.workbench.execution.actual_gantt_scope import admit_actual_gantt_view, view_items

    m1_ref = ledger_case.ref("machine", "M1")
    o1_ref = ledger_case.ref("operator", "O1")
    task_ref = ledger_case.task(1, ledger_case.op_id)
    data = {
        "items": [
            {
                "task": {
                    "task_ref": task_ref,
                    "batch_id": "B1",
                    "sequence": 1,
                    "process_label": "车削",
                    "piece_id": None,
                    "machine_ref": m1_ref,
                    "operator_ref": o1_ref,
                },
                "execution": {"reports": []},
                "deviation": {"finish_late": True, "unclosed": False},
            }
        ]
    }
    names = {m1_ref: "一号车床", o1_ref: "张师傅"}
    assert len(view_items(data, admit_actual_gantt_view({"local_query": "一号车床", "late_filter": "finishLate"}), names=names)) == 1
    assert view_items(data, admit_actual_gantt_view({"local_query": "二号铣床"}), names=names) == []


def _two_machine_window(case):
    """计划 2：工序 A 排在 M1、报工记 M1；工序 B 排在 M2、报工记 M3（M3 只在 B 的报工里出现过）。"""
    for key in ("M2", "M3"):
        case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (key, key + " lathe"))
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", (key,))
        case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1',?)", (key,))
    second = case.op("OP2", seq=2)
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": second, "machine_id": "M2", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    first_task, second_task = case.task(2, case.op_id), case.task(2, second)
    case.command("create", first_task, case.values(1))
    case.command("create", second_task, case.values(1, actual_machine_ref=case.ref("machine", "M3")))
    return case.plan_ref(2), first_task, second_task


def test_resource_filter_loads_only_operations_that_can_match_it(ledger_case, monkeypatch):
    from core.services.workbench.execution import actual_gantt
    from tests.workbench.point_downstream_support import ACTUAL, app_for, read_body

    case = ledger_case
    plan_ref, first_task, second_task = _two_machine_window(case)
    loaded, original = [], actual_gantt.ExecutionLedgerService.load

    def load(ledger, ledger_scope, operation_refs, **kwargs):
        loaded.append(len(operation_refs))
        return original(ledger, ledger_scope, operation_refs, **kwargs)

    monkeypatch.setattr(actual_gantt.ExecutionLedgerService, "load", load)
    resource_reads, original_resources = [], actual_gantt.ExecutionLedgerService.resources

    def resources(ledger, ledger_scope, refs):
        resource_reads.append(sorted(refs))
        return original_resources(ledger, ledger_scope, refs)

    monkeypatch.setattr(actual_gantt.ExecutionLedgerService, "resources", resources)
    monkeypatch.setattr(actual_gantt, "MAX_WINDOW_REPORTS", 1)
    client = app_for(case).test_client()
    # 两台设备各 1 条报工：不筛资源时整窗 2 条超过上限 1；筛一台设备只装能命中它的工序，另一台的报工不占额度。
    whole = client.post(ACTUAL, json={"plan_ref": plan_ref})
    assert whole.status_code == 413 and whole.get_json()["error"]["code"] == "query_too_large"
    window_machines = {case.ref("machine", key) for key in ("M1", "M3")}
    for key, expected in (("M1", first_task), ("M2", second_task), ("M3", second_task)):
        loaded.clear()
        resource_reads.clear()
        data = read_body(client, ACTUAL, plan_ref=plan_ref, resource_type="machine",
                         resource_ref=case.ref("machine", key))["data"]
        assert [item["task"]["task_ref"] for item in data["items"]] == [expected], key
        assert data["report_count"] == 1 and loaded == [1], key
        # 资源只按整个窗口报工里的实际资源查一次，不先按候选工序白查一遍。
        assert len(resource_reads) == 1 and window_machines <= set(resource_reads[0]), key


def test_resource_filter_keeps_every_window_resource_in_the_directory(ledger_case):
    from tests.workbench.point_downstream_support import ACTUAL, app_for, read_body

    case = ledger_case
    plan_ref, first_task, _ = _two_machine_window(case)
    client = app_for(case).test_client()
    whole = read_body(client, ACTUAL, plan_ref=plan_ref)["data"]["resources"]
    machines = {case.ref("machine", key) for key in ("M1", "M2", "M3")}
    assert machines <= {row["ref"] for row in whole}
    # 筛 M1 时台账只装工序 A；M3 只记在工序 B 的报工里，资源下拉照样列出它，目录与不筛时一致。
    filtered = read_body(client, ACTUAL, plan_ref=plan_ref, resource_type="machine",
                         resource_ref=case.ref("machine", "M1"))["data"]
    assert [item["task"]["task_ref"] for item in filtered["items"]] == [first_task]
    assert filtered["resources"] == whole


def test_task_ref_scope_opens_target_task_under_whole_plan_report_limit_and_narrows_graph(ledger_case, monkeypatch):
    from core.services.workbench.execution import actual_gantt
    from tests.workbench.point_downstream_support import ACTUAL, app_for, read_body

    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','M2 lathe')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Worker 2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    b2_op = case.op("OP-B2", batch="B2")
    # B2 占 08:00-14:00（关键链），B1 占 08:00-09:00（非关键链），各自 1 条有效报工。
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
        {"op_id": b2_op, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T14:00:00"},
    ], record_source=True)
    case.conn.commit()
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    plan_ref = case.plan_ref(2)
    b1_task, b2_task = case.task(2, case.op_id), case.task(2, b2_op)
    case.command("create", b1_task, case.values(1))
    case.command("create", b2_task, case.values(1, actual_machine_ref=case.ref("machine", "M2"),
                                                actual_operator_ref=case.ref("operator", "O2")))

    # 验证 SQL 层面按 s.task_ref 点查，不扫全表。
    repo = SchedulePlannedBasisRepository(case.conn)
    statements = capture_statements(monkeypatch, repo)
    direct = repo.list_rows(2, window=None, finish_bounds_us=None, batch_ids=(), task_ref=b2_task)
    assert [row["task_ref"] for row in direct] == [b2_task]
    ((sql, params),) = statements
    steps = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
    assert not any(re.match(r"SCAN (TABLE Schedule|Schedule|s|p)\b", step) for step in steps), steps

    loaded, original_window = [], actual_gantt.ExecutionLedgerService.workspace_window

    def track_window(ledger, ledger_scope, comparison_plan_ref, operation_refs, **kwargs):
        loaded.append(len(operation_refs))
        return original_window(ledger, ledger_scope, comparison_plan_ref, operation_refs, **kwargs)

    monkeypatch.setattr(actual_gantt.ExecutionLedgerService, "workspace_window", track_window)
    monkeypatch.setattr(actual_gantt, "MAX_WINDOW_REPORTS", 1)
    client = app_for(case).test_client()

    # 整版 2 条报工超上限 1，直接打开整版返回 413。
    whole = client.post(ACTUAL, json={"plan_ref": plan_ref})
    assert whole.status_code == 413 and whole.get_json()["error"]["code"] == "query_too_large"

    # 按 task_ref 精确下推只装这一道工序，在整版报工超限下照常 200 打开并收窄工序图批次。
    loaded.clear()
    single = read_body(client, ACTUAL, plan_ref=plan_ref, task_ref=b2_task)["data"]
    assert loaded == [1]
    assert single["scope"]["task_ref"] == b2_task
    assert [item["task"]["task_ref"] for item in single["items"]] == [b2_task]
    assert single["report_count"] == 1
    assert {node["batch_id"] for node in single["gantt_graph"]["nodes"]} == {"B2"}

    # 不存在该任务的合法 task_ref：不装任何工序，工序图同样收窄，不带出非关键链批次 B1。
    loaded.clear()
    missing = read_body(client, ACTUAL, plan_ref=plan_ref, task_ref="0" * 48)["data"]
    assert loaded == [0]
    assert missing["scope"]["task_ref"] == "0" * 48
    assert missing["items"] == [] and missing["report_count"] == 0
    assert "B1" not in {node["batch_id"] for node in missing["gantt_graph"]["nodes"]}

    # 非法 task_ref 在边界被拒绝。
    rejected = client.post(ACTUAL, json={"plan_ref": plan_ref, "task_ref": "not-a-ref"})
    assert rejected.status_code == 404 and rejected.get_json()["error"]["code"] == "entity_not_found"


def test_resource_filtered_csv_export_skips_whole_window_actual_resource_scan(ledger_case, monkeypatch):
    import csv
    import io

    from core.services.workbench.execution import actual_gantt
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
    from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
    from tests.workbench.point_downstream_support import ACTUAL, app_for, read_body
    from web.routes.workbench import actual_gantt as actual_gantt_route

    case = ledger_case
    plan_ref, first_task, second_task = _two_machine_window(case)
    client = app_for(case).test_client()
    for machine_key, expected_task, expected_planned, expected_actual in (
        ("M1", first_task, "Lathe", "Lathe"),
        ("M3", second_task, "M2 lathe", "M3 lathe"),
    ):
        machine_ref = case.ref("machine", machine_key)
        workspace = read_body(client, ACTUAL, plan_ref=plan_ref, resource_type="machine", resource_ref=machine_ref)
        assert [item["task"]["task_ref"] for item in workspace["data"]["items"]] == [expected_task]
        snapshot_ref = workspace["meta"]["snapshot_ref"]
        orig_active_map = WorkbenchIdentityRepository.active_map
        identity_kinds = []

        def tracked_active_map(repo, kind, keys):
            identity_kinds.append(kind)
            return orig_active_map(repo, kind, keys)

        with monkeypatch.context() as patch:
            patch.setattr(
                WorkbenchExecutionRepository,
                "actual_resource_refs",
                lambda *_: pytest.fail("CSV export must not scan whole-window actual_resource_refs"),
            )
            patch.setattr(WorkbenchIdentityRepository, "active_map", tracked_active_map)
            patch.setattr(actual_gantt, "_span", lambda *_: pytest.fail("CSV export must not compute axis_span"))
            patch.setattr(actual_gantt, "project_plan", lambda *_: pytest.fail("CSV export must not build full plan DTO"))
            patch.setattr(actual_gantt_route, "bind_axis_time", lambda *_: pytest.fail("CSV export must not call bind_axis_time"))
            patch.setattr(
                actual_gantt_route,
                "bind_item_deviations",
                lambda *_: pytest.fail("Unfiltered CSV export must not compute deviations"),
            )
            exported = client.post(
                ACTUAL + "/export",
                json={
                    "plan_ref": plan_ref,
                    "resource_type": "machine",
                    "resource_ref": machine_ref,
                    "snapshot_ref": snapshot_ref,
                    "format": "csv",
                },
            )
        assert exported.status_code == 200, exported.get_data(as_text=True)
        assert "batch" not in identity_kinds
        rows = list(csv.DictReader(io.StringIO(exported.data.decode("utf-8-sig"))))
        assert len(rows) == 1
        assert expected_planned in rows[0]["计划设备"]
        assert expected_actual in rows[0]["实际设备"]
        # 资源条件写成页面资源下拉里的那一项：M3 只因报工记在它名下才进范围，名字取自本次资源目录。
        assert rows[0]["查询范围"] == "对照计划：" + plan_ref + "；资源：设备 · " + expected_actual


def test_actual_gantt_csv_aborts_immediately_when_byte_limit_exceeded():
    """MAJOR 2：逐行编码并在累计字节超限时当场短路抛 413 query_too_large，不先分配整份 CSV 再事后检查。"""
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.execution.actual_gantt_export import actual_gantt_csv
    from core.services.workbench.execution.actual_gantt_scope import admit_actual_gantt_view

    task = {
        "plan_ref": "a" * 48,
        "task_ref": "b" * 48,
        "operation_ref": "c" * 48,
        "batch_id": "B1",
        "sequence": 1,
        "process_label": "Turning",
        "start": "2026-09-09T08:00:00",
        "end": "2026-09-09T10:00:00",
        "machine_ref": None,
        "operator_ref": None,
        "piece_id": None,
        "quantity": 1,
        "batch_quantity": 1,
        "quantity_basis": "run_admission",
        "quantity_reason": None,
    }
    execution = {
        "target_quantity": 1,
        "execution_state": "unreported",
        "completion_basis": None,
        "known_completed_quantity": 0,
        "unknown_record_count": 0,
        "confirmed_finish": None,
        "data_quality": "complete",
        "remaining_quantity": 1,
        "data_gaps": [],
        "reports": [],
    }
    data = {
        "scope": ActualGanttScope("a" * 48).scope(),
        "resources": [],
        "items": [{"task": task, "execution": execution} for _ in range(5)],
    }
    snapshot = {"as_of": "2026-09-09T08:00:00", "snapshot_ref": "snap-1"}
    empty_view = admit_actual_gantt_view({})
    full_bytes, count, ops = actual_gantt_csv(data, snapshot, empty_view)
    assert count == 5 and ops == 5

    # 上限恰好容下表头 + 前 1 行，写到第 2 行时当场抛 413，不会把整份 5 行全编码完。
    one_row_bytes, _, _ = actual_gantt_csv({**data, "items": data["items"][:1]}, snapshot, empty_view)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        actual_gantt_csv(data, snapshot, empty_view, byte_limit=len(one_row_bytes))
    assert (rejected.value.code, rejected.value.status) == ("query_too_large", 413)
    assert len(full_bytes) > len(one_row_bytes)


def test_actual_gantt_first_read_413_issues_no_orphan_read_token_and_export_prechecks_view(ledger_case, monkeypatch):
    """R6-MIN-1d + R6-MIN-7：实际甘特首读超响应字节上限返回 413 时零新增读票；
    导出在核票（过期票优先返 409）后、读取工作区明细 SQL 前完成视图语法准入（非法 late_filter 零工作区明细 SQL 返 400）。"""
    import csv
    import io

    from core.services.workbench.execution.actual_gantt import ActualGanttService
    from tests.workbench.point_downstream_support import ACTUAL, app_for
    from web.public_token_registry import _EXTENSION_KEY
    from web.routes.workbench import actual_gantt as actual_gantt_route
    from web.runtime_host import install_wall_clock

    case = ledger_case
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    plan_ref = case.plan_ref(1)
    fixed_clock = lambda: datetime(2026, 9, 10, 12, 0, 0)
    # 1) R6-MIN-1d：先测正常首读报文精确字节长度，再在新应用实例上以 (exact - 1) 复测 413 零签发孤儿读票，以 exact 复测 200 签发 1 张票。
    probe_app = app_for(case)
    install_wall_clock(probe_app, fixed_clock)
    probe_ok = probe_app.test_client().post(ACTUAL, json={"plan_ref": plan_ref})
    assert probe_ok.status_code == 200
    exact_len = len(probe_ok.data)

    app = app_for(case)
    install_wall_clock(app, fixed_clock)
    client = app.test_client()

    with monkeypatch.context() as mp_over:
        mp_over.setattr(actual_gantt_route, "MAX_ACTUAL_RESPONSE_BYTES", exact_len - 1)
        over_resp = client.post(ACTUAL, json={"plan_ref": plan_ref})
    assert over_resp.status_code == 413
    assert over_resp.get_json()["error"]["code"] == "query_too_large"
    assert (
        app.extensions.get(_EXTENSION_KEY, {}).get("workbench-read-v1", {}).get("tokens", {})
        == {}
    )

    with monkeypatch.context() as mp_exact:
        mp_exact.setattr(actual_gantt_route, "MAX_ACTUAL_RESPONSE_BYTES", exact_len)
        ok_resp = client.post(ACTUAL, json={"plan_ref": plan_ref})
    assert ok_resp.status_code == 200
    assert len(app.extensions[_EXTENSION_KEY]["workbench-read-v1"]["tokens"]) == 1
    snapshot_ref = ok_resp.get_json()["meta"]["snapshot_ref"]

    # 2) R6-MIN-7：持有效票 + 非法 late_filter / local_query 时零工作区明细 SQL 直返 400
    with monkeypatch.context() as mp_view:
        mp_view.setattr(
            ActualGanttService,
            "workspace",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("非法视图语法不应进入 reader.workspace 明细查询")),
        )
        bad_late = client.post(
            ACTUAL + "/export",
            json={"plan_ref": plan_ref, "snapshot_ref": snapshot_ref, "format": "csv", "late_filter": "bogus"},
        )
        bad_query = client.post(
            ACTUAL + "/export",
            json={"plan_ref": plan_ref, "snapshot_ref": snapshot_ref, "format": "csv", "local_query": "x" * 201},
        )
    assert bad_late.status_code == 400 and bad_late.get_json()["error"]["code"] == "invalid_input"
    assert bad_query.status_code == 400 and bad_query.get_json()["error"]["code"] == "invalid_input"

    # 3) 持过期/伪造票 + 非法 late_filter：仍优先返回 409 snapshot_stale
    stale_and_bad = client.post(
        ACTUAL + "/export",
        json={"plan_ref": plan_ref, "snapshot_ref": "forged-token", "format": "csv", "late_filter": "bogus"},
    )
    assert stale_and_bad.status_code == 409 and stale_and_bad.get_json()["error"]["code"] == "snapshot_stale"

    # 4) 合法格式但不在当前范围的 selected_task_ref 在读取后返回 400；正常带视图导出把查询范围、本地筛选写成页面上的中文
    out_of_scope_selected = client.post(
        ACTUAL + "/export",
        json={"plan_ref": plan_ref, "snapshot_ref": snapshot_ref, "format": "csv", "selected_task_ref": "f" * 48},
    )
    assert out_of_scope_selected.status_code == 400
    assert out_of_scope_selected.get_json()["error"]["message"] == "所选工序不在当前范围，请刷新后重选。"

    ok_export = client.post(
        ACTUAL + "/export",
        json={"plan_ref": plan_ref, "snapshot_ref": snapshot_ref, "format": "csv", "local_query": "B1", "late_filter": "all"},
    )
    assert ok_export.status_code == 200
    csv_rows = list(csv.DictReader(io.StringIO(ok_export.data.decode("utf-8-sig"))))
    assert len(csv_rows) == 1
    # 搜索词按原文写（匹配不分大小写，原文 B1 照样写 B1）；没选的范围条件不写。
    assert csv_rows[0]["本地筛选"] == "本地搜索：B1；超期：全部工序；仅选中：否"
    assert csv_rows[0]["查询范围"] == "对照计划：" + plan_ref
