"""报工文件确认在一个命令事务里按行序落库，最后对受影响工序一并归约执行状态，归约语句不随工序数增长；导出原表重传
全部不变时不写报工。撤销最后一条有效报工后执行状态回到未知。"""

import uuid
from io import BytesIO

from openpyxl import load_workbook

from tests.workbench.execution_ledger_support import END, START, all_rows
from tests.workbench.field_workspace_support import (  # noqa: F401
    BASE,
    FieldAPI,
    _ledger_fixture,
    success,
    traced_statements,
)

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


def _confirm(api, content, statements):
    """预检后确认；``statements`` 清空后只留确认请求发出的 SQL，一并返回其副本。"""
    preview = success(api.upload(content))
    assert preview["data"]["can_confirm"], preview["data"]["rows"]
    statements.clear()
    confirmed = success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))
    return preview["data"], confirmed, list(statements)


def _scope_body(reading):
    return {**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]}


def _filled_template(api, operations):
    """当前正式计划的报工模板每道未完工工序一行：前一半工序先报 1 件，再抄一行换个单号、接着第一条的时段报 2 件且不填
    工时；其余工序报 3 件。返回文件内容与各行单号。"""
    template = api.client.post(BASE + "/files/template", json=_scope_body(api.read()))
    assert template.status_code == 200
    book = load_workbook(BytesIO(template.data))
    sheet = book.worksheets[0]
    assert sheet.max_row == operations + 1
    repeated = operations // 2
    for offset in range(repeated):
        row = operations + 2 + offset
        for column in range(1, sheet.max_column + 1):
            sheet.cell(row, column, sheet.cell(2 + offset, column).value)
        sheet.cell(row, 1, "BG-T-" + uuid.uuid4().hex)
    fills = [(1 if offset < repeated else 3, START, END, 1.5) for offset in range(operations)]
    fills += [(2, END, LATER, None)] * repeated
    for row, (quantity, start, end, hours) in enumerate(fills, start=2):
        for column, value in ((4, quantity), (5, start), (6, end), (7, hours), (8, "M1"), (9, "O1")):
            sheet.cell(row, column, value)
    numbers = [sheet.cell(row, 1).value for row in range(2, sheet.max_row + 1)]
    content = BytesIO()
    book.save(content)
    book.close()
    return content.getvalue(), numbers


def test_report_file_import_writes_rows_in_order_and_reduces_each_operation_state_once(ledger_case):
    case = ledger_case
    second = case.op("OP2", seq=2)
    case.plan(2, [case.op_id, second])
    first_task, second_task = case.task(2, case.op_id), case.task(2, second)
    api = FieldAPI(case)
    statements = traced_statements(api)
    # 两道工序，第一道一次报两条：共 3 行。
    content, numbers = _filled_template(api, 2)

    preview, confirmed, confirm_sql = _confirm(api, content, statements)
    assert preview["summary"]["changed"] == 3
    assert confirmed["result"] == "committed" and confirmed["data"]["summary"]["changed"] == 3
    # 一个写事务里按文件行序落库，最后对受影响工序一并归约，每道工序写一条状态。
    begin = confirm_sql.index("BEGIN IMMEDIATE")
    writes = [index for index, sql in enumerate(confirm_sql) if sql.lstrip().startswith("INSERT INTO WorkbenchProductionReports ")]
    assert len(writes) == 3 and begin < writes[0] and "COMMIT" not in confirm_sql[begin:writes[-1]]
    reductions = _reductions(confirm_sql)
    assert reductions and len(_upserts(confirm_sql)) == 2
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

    # 导出原表原样重传：每行都与已存报工相同，确认只留一张可重放的回执，不分配单号、不写报工。
    exported = api.client.post(BASE + "/files/export", json=_scope_body(api.read()))
    assert exported.status_code == 200
    before = all_rows(case.conn)
    preview, unchanged, _ = _confirm(api, exported.data, statements)
    assert preview["summary"] == {"total": 3, "blank": 0, "rejected": 0, "changed": 0, "unchanged": 3}
    assert unchanged["result"] == "unchanged" and unchanged["data"]["summary"]["unchanged"] == 3
    after = all_rows(case.conn)
    assert {table for table in after if after[table] != before[table]} == {"WorkbenchCommandReceipts"}

    # 工序与文件行数都翻三倍（6 道工序 9 行）：归约语句条数不变，仍是每道工序写一条状态。
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    case.plan(3, [case.op(f"B2-OP{seq}", seq=seq, batch="B2") for seq in range(1, 7)])
    content, _ = _filled_template(api, 6)
    _, confirmed, confirm_sql = _confirm(api, content, statements)
    assert confirmed["result"] == "committed" and confirmed["data"]["summary"]["changed"] == 9
    assert len(_reductions(confirm_sql)) == len(reductions) and len(_upserts(confirm_sql)) == 6


def test_voiding_the_last_active_report_resets_state_to_unknown(ledger_case):
    case = ledger_case
    task = case.task(1, case.op_id)
    saved = case.command("create", task, case.values(1))["data"]["rows"][0]
    case.command("report_void", saved["report_ref"], {
        "original_revision_ref": saved["revision_ref"], "reason": "重复报工", "declared_operator": "Foreman"})
    # 没有有效报工时开工、完工和已知工时都是“未知”，不是 0 小时。
    assert state(case.conn, operation_ref(case, task)) == {
        "active_report_count": 0, "known_completed_quantity": 0, "unknown_quantity_count": 0,
        "internal_complete_flag": 0, "external_complete_flag": 0, "any_actual_end": 0,
        "first_actual_start": None, "max_actual_end": None,
        "known_effective_hours_text": None, "unknown_hour_count": 0,
    }
