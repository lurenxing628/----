"""报工文件确认在一个命令事务里按行序落库，最后对受影响工序一次性归约执行状态；导出原表重传全部不变时不写报工、
不归约。撤销直接用调用方已知的工序。"""

from io import BytesIO

from openpyxl import load_workbook

from tests.workbench.execution_ledger_support import END, START, all_rows
from tests.workbench.field_workspace_support import BASE, FieldAPI, _ledger_fixture, success  # noqa: F401

LATER = "2026-09-09T11:00:00"
STATE_COLUMNS = (
    "active_report_count", "known_completed_quantity", "unknown_quantity_count", "internal_complete_flag",
    "external_complete_flag", "any_actual_end", "first_actual_start", "max_actual_end",
    "known_effective_hours_text", "unknown_hour_count",
)


def state(conn, operation_ref):
    row = conn.execute(
        "SELECT " + ", ".join(STATE_COLUMNS) + " FROM OperationExecutionStates WHERE operation_ref = ?",
        (operation_ref,),
    ).fetchone()
    return dict(zip(STATE_COLUMNS, row))


def operation_ref(case, task_ref):
    return case.ledger.repo.task_headers([task_ref])[task_ref]["operation_ref"]


def _reductions(statements):
    return [sql for sql in statements if "FROM WorkbenchProductionReports" in sql and "AND voided = 0" in sql]


def _upserts(statements):
    return [sql for sql in statements if "INSERT INTO OperationExecutionStates" in sql]


def _confirm(api, content, reading):
    preview = success(api.upload(content))
    assert preview["data"]["can_confirm"], preview["data"]["rows"]
    api.app.ak_statements.clear()
    confirmed = success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))
    return preview["data"], confirmed, list(api.app.ak_statements)


def _scope_body(reading):
    return {**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]}


def test_report_file_import_writes_rows_in_order_and_reduces_each_operation_state_once(ledger_case):
    case = ledger_case
    second = case.op("OP2", seq=2)
    case.plan(2, [case.op_id, second])
    first_task, second_task = case.task(2, case.op_id), case.task(2, second)
    api = FieldAPI(case)
    reading = api.read()
    template = api.client.post(BASE + "/files/template", json=_scope_body(reading))
    assert template.status_code == 200
    book = load_workbook(BytesIO(template.data))
    sheet = book.worksheets[0]
    # 模板每道未完工的工序一行；第 4 行抄第一道工序的那行，换个单号，同一道工序一次报两条（接着第一条报的时段）。
    assert sheet.max_row == 3
    for column in range(1, sheet.max_column + 1):
        sheet.cell(4, column, sheet.cell(2, column).value)
    sheet.cell(4, 1, "BG-T-" + "f" * 32)
    for row, quantity, start, end, hours in ((2, 1, START, END, 1.5), (3, 3, START, END, 1.5), (4, 2, END, LATER, None)):
        for column, value in ((4, quantity), (5, start), (6, end), (7, hours), (8, "M1"), (9, "O1")):
            sheet.cell(row, column, value)
    numbers = [sheet.cell(row, 1).value for row in (2, 3, 4)]
    content = BytesIO()
    book.save(content)
    book.close()

    preview, confirmed, statements = _confirm(api, content.getvalue(), reading)
    assert preview["summary"]["changed"] == 3
    assert confirmed["result"] == "committed" and confirmed["data"]["summary"]["changed"] == 3
    # 一个写事务里按文件行序落库，最后对两道工序只归约一次。
    begin = statements.index("BEGIN IMMEDIATE")
    writes = [index for index, sql in enumerate(statements) if sql.lstrip().startswith("INSERT INTO WorkbenchProductionReports ")]
    assert len(writes) == 3 and begin < writes[0] and "COMMIT" not in statements[begin:writes[-1]]
    assert len(_reductions(statements)) == 1 and len(_upserts(statements)) == 2
    stored = [row[0] for row in case.conn.execute("SELECT report_no FROM WorkbenchProductionReports ORDER BY rowid")]
    assert stored == numbers
    # 第二条没填有效工时：自制按缺项不完整；外协完整只看起止与数量，这一标志成立。
    assert state(case.conn, operation_ref(case, first_task)) == {
        "active_report_count": 2, "known_completed_quantity": 3, "unknown_quantity_count": 0,
        "internal_complete_flag": 0, "external_complete_flag": 1, "any_actual_end": 1,
        "first_actual_start": START, "max_actual_end": LATER,
        "known_effective_hours_text": "1.5", "unknown_hour_count": 1,
    }
    assert state(case.conn, operation_ref(case, second_task)) == {
        "active_report_count": 1, "known_completed_quantity": 3, "unknown_quantity_count": 0,
        "internal_complete_flag": 1, "external_complete_flag": 1, "any_actual_end": 1,
        "first_actual_start": START, "max_actual_end": END,
        "known_effective_hours_text": "1.5", "unknown_hour_count": 0,
    }

    # 导出原表原样重传：每行都与已存报工相同，确认只留一张可重放的回执，不分配单号、不写报工、不做空归约。
    reading = api.read()
    exported = api.client.post(BASE + "/files/export", json=_scope_body(reading))
    assert exported.status_code == 200
    before = all_rows(case.conn)
    preview, unchanged, statements = _confirm(api, exported.data, reading)
    assert preview["summary"] == {"total": 3, "blank": 0, "rejected": 0, "changed": 0, "unchanged": 3}
    assert unchanged["result"] == "unchanged" and unchanged["data"]["summary"]["unchanged"] == 3
    assert not _reductions(statements) and not _upserts(statements)
    assert not any("UPDATE WorkbenchExecutionLedgerClock" in sql or "INSERT INTO WorkbenchProductionReport" in sql
                   for sql in statements)
    after = all_rows(case.conn)
    assert {table for table in after if after[table] != before[table]} == {"WorkbenchCommandReceipts"}


def test_voiding_the_last_active_report_resets_state_to_unknown_without_reading_back_its_operation(ledger_case):
    case = ledger_case
    task = case.task(1, case.op_id)
    saved = case.command("create", task, case.values(1))["data"]["rows"][0]
    statements = []
    case.conn.set_trace_callback(statements.append)
    try:
        case.command("report_void", saved["report_ref"], {
            "original_revision_ref": saved["revision_ref"], "reason": "重复报工", "declared_operator": "Foreman"})
    finally:
        case.conn.set_trace_callback(None)
    begin = statements.index("BEGIN IMMEDIATE")
    void_write = next(
        index for index, sql in enumerate(statements)
        if sql.lstrip().startswith("INSERT INTO WorkbenchProductionReportVoids ")
    )
    assert begin < void_write
    guard_headers = [
        sql for sql in statements[:void_write]
        if "SELECT operation_ref FROM WorkbenchProductionReports WHERE report_ref=" in sql
    ]
    assert len(guard_headers) == 1
    assert not any("SELECT * FROM WorkbenchProductionReports" in sql for sql in statements)
    mutate_statements = statements[void_write:]
    assert not any("SELECT operation_ref FROM WorkbenchProductionReports" in sql for sql in mutate_statements)
    # 没有有效报工时开工、完工和已知工时都是“未知”，不是 0 小时。
    assert state(case.conn, operation_ref(case, task)) == {
        "active_report_count": 0, "known_completed_quantity": 0, "unknown_quantity_count": 0,
        "internal_complete_flag": 0, "external_complete_flag": 0, "any_actual_end": 0,
        "first_actual_start": None, "max_actual_end": None,
        "known_effective_hours_text": None, "unknown_hour_count": 0,
    }
