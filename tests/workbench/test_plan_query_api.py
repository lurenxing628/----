"""Read-chain contracts with real persisted identities and a new DB connection per request."""

from contextlib import nullcontext
from datetime import datetime

from core.services.workbench.plan import occupancy
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.plan_read_support import (  # noqa: F401
    NIGHT_END,
    NIGHT_START,
    assert_error,
    make_api,
    plan_read_api,
)
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_decision_support import add_pair, operation_ref

DAY = "2026-09-09"


def test_workspace_real_night_interval_and_real_full_projections(plan_api):
    ref = plan_api.ref()
    result = plan_api.read("/" + ref + "/workspace")
    data = result["data"]
    assert data["plan_span"] == data["task_span"] == {"start": NIGHT_START, "end": NIGHT_END}
    assert data["time_scope"]["range_start"] == NIGHT_START and data["time_scope"]["range_end"] == NIGHT_END
    assert data["task_count"] == len(data["tasks"]) == 1 and data["tasks_complete"] is True
    assert data["tasks"][0]["start"] == NIGHT_START and data["tasks"][0]["end"] == NIGHT_END
    assert data["projections"]["baseline"]["state"] == "unavailable"
    assert data["projections"]["baseline"]["reason_code"] == "no_adoption_baseline"
    assert data["projections"]["calendar"]["state"] == "available"
    assert data["projections"]["occupancy"]["state"] == "available"
    for resource in data["projections"]["occupancy"]["resources"]:
        assert resource["available_hours"] == 0 and resource["utilization"] is None
        assert resource["issues"] == [{"code": "zero_available_capacity", "message": "此时段没有可排时间，无法计算占用比例。"}]
    assert data["projections"]["delivery_risks"]["state"] == "unavailable"
    assert set(data["projections"]) == {"baseline", "calendar", "occupancy", "delivery_risks", "process_order"}
    assert data["projections"]["process_order"]["state"] == "available"
    assert data["gantt_graph"]["state"] == "available" and data["gantt_graph"]["node_count"] == 1
    detail = plan_api.read("/" + ref, snapshot_ref=result["meta"]["snapshot_ref"])
    assert detail["data"] == data and detail["meta"]["snapshot_ref"] == result["meta"]["snapshot_ref"]


def test_occupancy_leads_with_the_calendar_limit_it_could_not_read_under(plan_api, monkeypatch):
    """班表因设备人员与日期组合超限读不出时，负荷占用先说明这条具体原因，不只剩各安排的“算不出产能”。"""
    from core.services.workbench.plan import calendar

    monkeypatch.setattr(calendar, "MAX_POLICY_CELLS", 0)
    ref = plan_api.ref()
    workspace = plan_api.read("/" + ref + "/workspace")
    projections = workspace["data"]["projections"]
    assert [item["code"] for item in projections["calendar"]["issues"]] == ["calendar_cell_limit"]
    occupancy_codes = [item["code"] for item in projections["occupancy"]["issues"]]
    assert projections["occupancy"]["state"] == "unavailable"
    assert occupancy_codes == ["calendar_cell_limit", "assignment_calendar_unavailable"]
    capacity = plan_api.read("/" + ref + "/capacity", snapshot_ref=workspace["meta"]["snapshot_ref"])["data"]
    assert [item["code"] for item in capacity["occupancy"]["issues"]] == occupancy_codes


def test_seed_over_report_limit_explains_unread_segments_in_capacity_and_baseline(candidate_case, monkeypatch):
    """真实采纳与报工链上现场报工超过读取上限时，日历负荷与原安排对照都明确返回 execution_report_limit 说明原因。"""
    case = candidate_case
    add_pair(case, "M2", "O2")
    case.operation("B1", seq=2, unit_hours=1.0, machine_id="M1", operator_id="O1")
    case.batch("B2", quantity=2, due_date="2026-09-20")
    case.operation("B2", seq=1, unit_hours=1.0, machine_id="M2", operator_id="O2")
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_refs = compute(case, case.settings("B1", start_date=DAY))
    v1 = _adopt(adopter, v1_refs[0], "seed-limit-adopt-v1")
    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")
    for quantity, start, end, hours, machine, operator in (
        (1, "08", "09", 1.0, m1, o1),
        (2, "09", "11", 2.0, m2, o2),
    ):
        outcome = case.command(
            "create",
            case.task(v1["version"], case.op_id),
            case.values(
                quantity,
                actual_start=DAY + "T" + start + ":00:00",
                actual_end=DAY + "T" + end + ":00:00",
                effective_processing_hours=hours,
                actual_machine_ref=machine,
                actual_operator_ref=operator,
            ),
        )
        assert outcome["result"] == "committed", outcome
    for index, batches in ((2, ("B1",)), (3, ("B1", "B2"))):
        accepted = case.accept(
            key=f"seed-limit-run-v{index}",
            settings=case.settings(*batches, start_date=DAY, completed_policy="preserve_actuals"),
        )
        run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
        assert run is not None and run["state"] == "complete", run
        latest = _adopt(adopter, run["candidates"][0]["candidate_ref"], f"seed-limit-adopt-v{index}")
    case.conn.commit()

    api = make_api(case.path)
    path = "/" + latest["plan_ref"]
    seed_op_ref = operation_ref(case, case.op_id)
    ok_ws = api.read(path + "/workspace")
    ok_baseline = api.read(path + "/baseline", snapshot_ref=ok_ws["meta"]["snapshot_ref"])["data"]
    ok_pair = next(item for item in ok_baseline["items"] if item["operation_ref"] == seed_op_ref)
    assert len(ok_pair["before"]["occupied_segments"]) == 2

    monkeypatch.setattr(occupancy, "MAX_WINDOW_REPORTS", 1)
    from web.read_cache import get_read_cache

    get_read_cache(api.app).clear()
    limited_ws = api.read(path + "/workspace")
    limited_token = limited_ws["meta"]["snapshot_ref"]
    capacity = api.read(path + "/capacity", snapshot_ref=limited_token)["data"]
    assert [item["code"] for item in capacity["calendar"]["issues"]] == ["execution_report_limit"]
    assert capacity["occupancy"]["state"] == "unavailable" and capacity["occupancy"]["resources"] == []
    assert [item["code"] for item in capacity["occupancy"]["issues"]] == ["execution_report_limit"]
    baseline = api.read(path + "/baseline", snapshot_ref=limited_token)["data"]
    # 原安排对照改为各自读取两版冻结的 gantt_graph 实占段，不依赖实时报工台账上限。
    limited_pair = next(item for item in baseline["items"] if item["operation_ref"] == seed_op_ref)
    assert len(limited_pair["before"]["occupied_segments"]) == 2


def test_workspace_snapshot_binds_plan_range_and_related_resource_facts(plan_api):
    ref = plan_api.ref()
    first = plan_api.read("/" + ref + "/workspace")
    token = first["meta"]["snapshot_ref"]
    assert plan_api.read("/" + ref + "/workspace", snapshot_ref=token)["meta"]["as_of"] == first["meta"]["as_of"]
    assert_error(plan_api.get("/" + plan_api.ref(version=2) + "/workspace", snapshot_ref=token), "snapshot_stale")
    assert_error(plan_api.get("/" + ref + "/workspace", snapshot_ref=token,
                             range_start=NIGHT_START, range_end=NIGHT_END), "snapshot_stale")
    with plan_api.db() as conn:
        conn.execute("UPDATE Machines SET remark='New maintenance fact' WHERE machine_id='PRIVATE-M1'")
    assert_error(plan_api.get("/" + ref + "/workspace", snapshot_ref=token), "snapshot_stale")


def _adopt(adopter, candidate_ref, key):
    preview = adopter.preview(candidate_ref)
    assert preview["validation"]["can_adopt"] is True, preview
    return adopter.adopt(candidate_ref, preview["write_context"]["write_token"], key, INTENT)["data"]["official_plan"]


def test_task_pages_share_the_first_screens_whole_range_execution_seed_read(candidate_case, monkeypatch):
    """续页与首屏按整个范围读一次、准入一次执行种子分段：同一快照下同一任务的实占段与首屏一致；整个范围的报工
    超出读取上限时首屏回退为空实占段，单看某一页的报工虽没超，续页也一同回退。"""
    case = candidate_case
    add_pair(case, "M2", "O2")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.operation("B1", seq=2, unit_hours=1.0, machine_id="M1", operator_id="O1")
    case.batch("B2", quantity=2, due_date="2026-09-20")
    op_b2_1 = case.operation("B2", seq=1, unit_hours=0.5, machine_id="M2", operator_id="O1")
    case.operation("B2", seq=2, unit_hours=1.0, machine_id="M2", operator_id="O2")
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_refs = compute(case, case.settings("B1", "B2", start_date=DAY))
    v1 = _adopt(adopter, v1_refs[0], "seed-pages-adopt-v1")
    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")
    # B1.op1 两段完工（两条报工），B2.op1 一段完工（一条报工）：整个范围三条报工。
    for op_id, quantity, start, end, machine, operator in ((case.op_id, 1, "08", "09", m1, o1),
                                                           (case.op_id, 2, "09", "10", m2, o2),
                                                           (op_b2_1, 2, "08", "09", m2, o1)):
        outcome = case.command("create", case.task(v1["version"], op_id), case.values(
            quantity, actual_start=DAY + "T" + start + ":00:00", actual_end=DAY + "T" + end + ":00:00",
            effective_processing_hours=1.0, actual_machine_ref=machine, actual_operator_ref=operator))
        assert outcome["result"] == "committed", outcome
    accepted = case.accept(key="seed-pages-run-0002",
                           settings=case.settings("B1", "B2", start_date=DAY, completed_policy="preserve_actuals"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    v2 = _adopt(adopter, run["candidates"][0]["candidate_ref"], "seed-pages-adopt-v2")
    case.conn.commit()
    api = make_api(case.path)
    path = "/" + v2["plan_ref"]

    def first_screen_and_pages():
        first = api.read(path + "/workspace")
        token, count = first["meta"]["snapshot_ref"], first["data"]["task_count"]
        assert first["data"]["tasks_complete"] is True and count == len(first["data"]["tasks"]) == 4
        pages = [api.read(path + "/tasks", snapshot_ref=token, page=page, size=1)["data"]["tasks"]
                 for page in range(1, count + 1)]
        # 每页只有一道工序：同一快照下续页逐道接上的任务与首屏完全一致，实占段也一样。
        assert [task for tasks in pages for task in tasks] == first["data"]["tasks"]
        return first["data"]

    complete = first_screen_and_pages()
    segments = {task["operation_ref"]: len(task["occupied_segments"]) for task in complete["tasks"]
                if task["occupied_segments"]}
    assert segments == {operation_ref(case, case.op_id): 2, operation_ref(case, op_b2_1): 1}

    monkeypatch.setattr(occupancy, "MAX_WINDOW_REPORTS", 2)
    from web.read_cache import get_read_cache

    get_read_cache(api.app).clear()
    limited = first_screen_and_pages()
    occupancy_issues = [item["code"] for item in limited["projections"]["occupancy"]["issues"]]
    assert limited["projections"]["occupancy"]["state"] == "unavailable" and occupancy_issues == ["execution_report_limit"]
    assert limited["tasks"] == [dict(task, occupied_segments=[]) for task in complete["tasks"]]


def test_occupancy_resource_task_refs_order_by_earliest_clipped_fragment_on_that_resource(candidate_case):
    """跨设备多段实占种子 A 在 M1 08:00、M2 14:00，任务 B 在 M2 10:00 时，M2 的 task_refs[0] 必为 B 而非整道更早开工的 A。"""
    case = candidate_case
    add_pair(case, "M2", "O2")
    case.operation("B1", seq=2, unit_hours=1.0, machine_id="M1", operator_id="O1")
    case.batch("B2", quantity=2, due_date="2026-09-20")
    op_b2_1 = case.operation("B2", seq=1, unit_hours=0.5, machine_id="M2", operator_id="O2")
    op_b2_2 = case.operation("B2", seq=2, unit_hours=0.5, machine_id="M2", operator_id="O2")
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_refs = compute(case, case.settings("B1", "B2", start_date=DAY))
    v1 = _adopt(adopter, v1_refs[0], "occ-order-adopt-v1")
    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")
    # A (B1.op1): M1 08:00-14:00、M2 14:00-15:00（连续跨设备实占）；B (B2.op1): M2 10:00-11:00；B2.op2 在 M2 11:00 续排。
    for op_id, quantity, start, end, machine, operator in (
        (case.op_id, 1, "08", "14", m1, o1),
        (case.op_id, 2, "14", "15", m2, o2),
        (op_b2_1, 2, "10", "11", m2, o2),
    ):
        outcome = case.command(
            "create",
            case.task(v1["version"], op_id),
            case.values(
                quantity,
                actual_start=DAY + "T" + start + ":00:00",
                actual_end=DAY + "T" + end + ":00:00",
                effective_processing_hours=1.0,
                actual_machine_ref=machine,
                actual_operator_ref=operator,
            ),
        )
        assert outcome["result"] == "committed", outcome
    accepted = case.accept(
        key="occ-order-run-v2",
        settings=case.settings("B1", "B2", start_date=DAY, completed_policy="preserve_actuals"),
    )
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run is not None and run["state"] == "complete", run
    v2 = _adopt(adopter, run["candidates"][0]["candidate_ref"], "occ-order-adopt-v2")
    case.conn.commit()

    api = make_api(case.path)
    path = "/" + v2["plan_ref"]
    ws = api.read(path + "/workspace")
    capacity = api.read(path + "/capacity", snapshot_ref=ws["meta"]["snapshot_ref"])["data"]
    task_a = case.task(v2["version"], case.op_id)
    task_b = case.task(v2["version"], op_b2_1)
    task_b2 = case.task(v2["version"], op_b2_2)
    for occ in (ws["data"]["projections"]["occupancy"], capacity["occupancy"]):
        by_resource = {(row["kind"], row["resource_ref"]): row for row in occ["resources"]}
        assert by_resource["machine", m1]["task_refs"][0] == task_a
        assert by_resource["machine", m2]["task_refs"] == [task_b, task_b2, task_a]
        assert by_resource["operator", o2]["task_refs"] == [task_b, task_b2, task_a]


def test_tasks_page_uses_narrow_window_scan_and_limits_wide_join_to_current_page(plan_api):
    """独立续页请求先扫描 6 列窄表定总数、跨度、游标锚点与执行种子，仅对合法当页执行 (start_us, id) 索引起跳 LIMIT 联查（0 OFFSET、0 临时排序）；页码越界 0 次宽表联查。"""
    from tests.workbench.plan_read_support import add_tasks

    with plan_api.db() as conn:
        add_tasks(conn, 2, start="2026-09-10T08:00:00", end="2026-09-10T09:00:00")
    ref = plan_api.ref()
    ws = plan_api.read("/" + ref + "/workspace")
    token = ws["meta"]["snapshot_ref"]
    assert ws["data"]["task_count"] == 3

    # 第 2、3 道工序拥有完全相同的 start_us，验证同微秒起点下 (start_us, id) 游标分页不重不漏。
    for page_no in (2, 3):
        plan_api.statements.clear()
        page_res = plan_api.read("/" + ref + "/tasks", snapshot_ref=token, page=page_no, size=1)
        assert page_res["data"]["task_count"] == 3
        assert len(page_res["data"]["tasks"]) == 1
        assert page_res["data"]["tasks"] == [ws["data"]["tasks"][page_no - 1]]
        sql_page = [" ".join(sql.split()).upper() for sql in plan_api.statements]
        narrow_scans = [
            sql for sql in sql_page
            if "SELECT S.ID, S.OPERATION_REF, S.SOURCE, S.BASIS_KIND, S.START_US, S.END_US FROM SCHEDULE S" in sql
            and "LEFT JOIN" not in sql
        ]
        wide_joins = [sql for sql in sql_page if "FROM SCHEDULE S" in sql and "LEFT JOIN MACHINES" in sql]
        assert len(narrow_scans) == 1
        assert len(wide_joins) == 1
        assert "(S.START_US, S.ID) >= (" in wide_joins[0]
        assert "LIMIT 1" in wide_joins[0] and "OFFSET" not in wide_joins[0]

    with plan_api.db() as conn:
        plan_rows = [
            row[3]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT s.id FROM Schedule s "
                "LEFT JOIN Machines m ON m.machine_id = s.machine_id "
                "LEFT JOIN Operators op ON op.operator_id = s.operator_id "
                "WHERE s.version = ? AND (s.start_us, s.id) >= (?, ?) "
                "ORDER BY s.start_us ASC, s.id ASC LIMIT ?",
                (3, 0, 1, 1),
            )
        ]
    assert any("idx_schedule_version_page (version=? AND start_us>?)" in row for row in plan_rows), plan_rows
    assert not any("TEMP B-TREE" in row.upper() for row in plan_rows), plan_rows

    plan_api.statements.clear()
    assert_error(plan_api.get("/" + ref + "/tasks", snapshot_ref=token, page=99, size=1), "invalid_input", status=400)
    sql_oob = [" ".join(sql.split()).upper() for sql in plan_api.statements]
    assert not any("FROM SCHEDULE S" in sql and "LEFT JOIN MACHINES" in sql for sql in sql_oob)


def test_plan_export_expands_multi_segment_execution_seeds_and_rejects_unreadable_seeds(candidate_case, monkeypatch):
    """MAJOR 6: 正式计划范围导出（CSV/XLSX）将跨设备多段执行种子按实占段逐段展开并输出真实资源与起止，
    响应头行数等于实际导出行数；当种子报工超上限时明确拒绝（plan_unavailable），不静默回退单资源包络。"""
    import csv
    from io import BytesIO, StringIO

    from openpyxl import load_workbook

    case = candidate_case
    add_pair(case, "M2", "O2")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.operation("B1", seq=2, unit_hours=1.0, machine_id="M1", operator_id="O1")
    case.conn.commit()
    adopter = service(case.conn)
    _, v1_refs = compute(case, case.settings("B1", start_date=DAY))
    v1 = _adopt(adopter, v1_refs[0], "seed-export-adopt-v1")
    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")
    for quantity, start, end, machine, operator in (
        (1, "08", "09", m1, o1),
        (2, "09", "10", m2, o2),
    ):
        outcome = case.command(
            "create",
            case.task(v1["version"], case.op_id),
            case.values(
                quantity,
                actual_start=DAY + "T" + start + ":00:00",
                actual_end=DAY + "T" + end + ":00:00",
                effective_processing_hours=1.0,
                actual_machine_ref=machine,
                actual_operator_ref=operator,
            ),
        )
        assert outcome["result"] == "committed", outcome
    accepted = case.accept(
        key="seed-export-run-v2",
        settings=case.settings("B1", start_date=DAY, completed_policy="preserve_actuals"),
    )
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run is not None and run["state"] == "complete", run
    v2 = _adopt(adopter, run["candidates"][0]["candidate_ref"], "seed-export-adopt-v2")
    case.conn.commit()

    api = make_api(case.path)
    path = "/" + v2["plan_ref"]
    ws = api.read(path + "/workspace")
    token = ws["meta"]["snapshot_ref"]
    seed_task_ref = case.task(v2["version"], case.op_id)
    assert ws["data"]["task_count"] == 2  # 2 道工序，其中 B1.op1 有 2 段跨设备实占 -> 导出应为 3 行

    csv_resp = api.get(path + "/export", format="csv", snapshot_ref=token)
    assert csv_resp.status_code == 200, csv_resp.get_data(as_text=True)
    assert csv_resp.headers["X-Workbench-Row-Count"] == "3"
    csv_rows = list(csv.DictReader(StringIO(csv_resp.data.decode("utf-8-sig"))))
    assert len(csv_rows) == 3
    # 正式计划导出 31 列，计划类型列写中文“正式计划”；时刻写空格分隔（读取时间、安排起止同一写法）。
    assert all(len(row) == 31 and row["计划类型"] == "'正式计划" for row in csv_rows)
    assert {row["读取时间"] for row in csv_rows} == {"'" + ws["meta"]["as_of"].replace("T", " ")}
    seed_csv = [row for row in csv_rows if row["任务编号"] == "'" + seed_task_ref]
    res_labels = {item["ref"]: item["label"] for item in ws["data"]["resources"]}
    assert [
        (row["设备编号"], row["设备名称"], row["人员编号"], row["人员名称"], row["外协商编号"], row["安排开始"], row["安排结束"])
        for row in seed_csv
    ] == [
        ("'M1", "'" + res_labels[m1], "'O1", "'" + res_labels[o1], "'\\N", "'" + DAY + " 08:00:00", "'" + DAY + " 09:00:00"),
        ("'M2", "'" + res_labels[m2], "'O2", "'" + res_labels[o2], "'\\N", "'" + DAY + " 09:00:00", "'" + DAY + " 10:00:00"),
    ]
    # 工序号是整数：CSV 不加撇（每段都写本道工序的号）；来源版本、任务编号仍是文字，照旧加一撇。
    sequence = {task["task_ref"]: task["sequence"] for task in ws["data"]["tasks"]}
    assert sorted(sequence.values()) == [1, 2]
    assert sorted((row["任务编号"], row["工序号"], row["来源版本"]) for row in csv_rows) == sorted(
        ("'" + ref, str(sequence[ref]), "'" + str(v2["version"])) for ref in (seed_task_ref, *sequence)
    )

    xlsx_resp = api.get(path + "/export", format="xlsx", snapshot_ref=token)
    assert xlsx_resp.status_code == 200
    assert xlsx_resp.headers["X-Workbench-Row-Count"] == "3"
    wb = load_workbook(BytesIO(xlsx_resp.data), read_only=True)
    try:
        cells_xlsx = [tuple(row) for row in wb["计划任务"].iter_rows()]
    finally:
        wb.close()
    rows_xlsx = [tuple(cell.value for cell in row) for row in cells_xlsx]
    headers = rows_xlsx[0]
    idx = {name: i for i, name in enumerate(headers)}
    seed_xlsx = [r for r in rows_xlsx[1:] if r[idx["任务编号"]] == seed_task_ref]
    assert len(rows_xlsx) - 1 == 3
    assert [
        (r[idx["设备编号"]], r[idx["设备名称"]], r[idx["人员编号"]], r[idx["人员名称"]], r[idx["外协商编号"]], r[idx["安排开始"]], r[idx["安排结束"]])
        for r in seed_xlsx
    ] == [
        ("M1", res_labels[m1], "O1", res_labels[o1], "\\N", DAY + " 08:00:00", DAY + " 09:00:00"),
        ("M2", res_labels[m2], "O2", res_labels[o2], "\\N", DAY + " 09:00:00", DAY + " 10:00:00"),
    ]
    # 工序号是整数格；来源版本、任务编号仍是文本格。
    assert sorted(
        (row[idx["任务编号"]].value, row[idx["工序号"]].data_type, row[idx["工序号"]].value,
         row[idx["来源版本"]].data_type, row[idx["来源版本"]].value, row[idx["任务编号"]].data_type)
        for row in cells_xlsx[1:]
    ) == sorted((ref, "n", sequence[ref], "s", str(v2["version"]), "s") for ref in (seed_task_ref, *sequence))

    # 种子报工超出上限时明确拒绝残缺导出（plan_unavailable），不静默回退表头单资源。
    monkeypatch.setattr(occupancy, "MAX_WINDOW_REPORTS", 1)
    rejected = api.get(path + "/export", format="csv", snapshot_ref=token)
    assert_error(rejected, "plan_unavailable", status=409)
