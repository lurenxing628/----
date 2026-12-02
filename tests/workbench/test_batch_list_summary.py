"""Batch two-stage SQL pagination keeps whole-scope decisions and bounds operation assembly to the page."""

import re
from datetime import datetime
from io import BytesIO

from openpyxl import load_workbook

from core.models import workbench_batch_query as batch_query
from core.models.workbench_batch_query import batch_scope
from core.models.workbench_execution import ExecutionProjection
from core.services.workbench.batch.facts import read_transaction
from core.services.workbench.batch.projection import BatchOperationInspector, BatchProjection
from core.services.workbench.batch.queries import WorkbenchBatchQueryService
from data.repositories.sqlite_rows import raw_table_select_sql
from tests.workbench.batch_support import BASE, assert_error, batch_database, post, ref_for
from tests.workbench.execution_ledger_support import LedgerCase
from tests.workbench.identity_metadata_support import insert_row

_batch_fixture = batch_database
_STATIC_RESOURCE_TABLES = (
    "Machines",
    "MachineOpTypes",
    "Operators",
    "OperatorMachine",
    "OperatorSkill",
    "OpTypes",
    "Suppliers",
    "WorkbenchSupplierOpTypes",
    "WorkbenchOperatorProfiles",
)


def page_batches(conn):
    for code, quantity, due, ready in (
        ("PAGE-A", 3, None, "yes"),
        ("PAGE-B", 2, "2026-10-15", "yes"),
        ("PAGE-C", 2, "2026-10-16", "no"),
        ("PAGE-D", 7, "2026-10-14", "partial"),
    ):
        insert_row(conn, "Batches", {"batch_id": code, "part_no": "P1", "part_name": "retained name",
            "quantity": quantity, "due_date": due, "priority": "normal", "ready_status": ready})
        if code != "PAGE-A":
            insert_row(conn, "BatchOperations", {"op_code": code + "_01", "batch_id": code, "seq": 1,
                "op_type_id": "OT1", "op_type_name": "turning", "source": "internal", "setup_hours": 0,
                "unit_hours": 0, "machine_id": None if code == "PAGE-C" else "M1",
                "operator_id": None if code == "PAGE-C" else "O1"})
    conn.commit()


def report_progress(conn):
    """PAGE-B 按正式计划报工整批完工（已完成），PAGE-D 报了 7 件里的 3 件（加工中）；PAGE-A、PAGE-C 没有报工（未开工）。"""
    ledger = LedgerCase(conn)
    ops = {code: conn.execute("SELECT id FROM BatchOperations WHERE batch_id=?", (code,)).fetchone()[0]
           for code in ("PAGE-B", "PAGE-D")}
    ledger.plan(8, list(ops.values()))
    ledger.command("create", ledger.task(8, ops["PAGE-B"]), ledger.values(2))
    ledger.command("create", ledger.task(8, ops["PAGE-D"]), ledger.values(3))


def test_summary_keeps_complete_entity_values_and_whole_scope_pagination(batch_client, monkeypatch):
    conn = batch_client.batch_conn
    page_batches(conn)
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    with reader.facts.detached_read_snapshot(bind=lambda _fingerprint: None) as baseline_snap:
        facts = baseline_snap.load()
        projection = BatchProjection(facts)
        full = {row["batch_id"]: projection.entity(row) for row in facts["Batches"] if row["batch_id"].startswith("PAGE-")}

    scope = batch_scope({"query": "PAGE-", "sort": "quantity", "size": 1})
    expanded, serialize = [], ExecutionProjection.to_dict

    def capture(row):
        expanded.append(row.operation_ref)
        return serialize(row)

    monkeypatch.setattr(ExecutionProjection, "to_dict", capture)
    order = ["PAGE-B", "PAGE-C", "PAGE-A", "PAGE-D"]
    for number, code in enumerate(order, 1):
        page_query = dict(scope, page=number)
        data, _ = reader.read_page(page_query)
        assert data["page"]["total"] == 4 and data["page"]["pages"] == 4
        assert data["metrics"] == {"scope": "filtered", "total": 4, "completed": 0}
        assert data["entities"] == [{key: value for key, value in full[code].items() if key != "operations"}]

    assert [row["business_code"] for row in reader.read_page(dict(scope, size=10, focus="gaps"))[0]["entities"]] == ["PAGE-C", "PAGE-A"]
    assert [row["business_code"] for row in reader.read_page(dict(scope, size=10, focus="unready"))[0]["entities"]] == ["PAGE-C", "PAGE-D"]
    # 还没有报工：批次都是未开工。
    assert [row["business_code"] for row in reader.read_page(dict(scope, size=10, status="completed"))[0]["entities"]] == []
    assert [row["business_code"] for row in reader.read_page(dict(scope, size=10, status="pending"))[0]["entities"]] == order
    assert [row["business_code"] for row in reader.read_page(dict(scope, size=10, sort="due_date", direction="desc"))[0]["entities"]] == ["PAGE-A", "PAGE-C", "PAGE-B", "PAGE-D"]
    selection, _ = reader.read_selection(scope)
    assert selection == {"refs": [full[code]["ref"] for code in order], "count": 4}
    assert expanded == []

    with reader.facts.detached_read_snapshot(bind=lambda _fingerprint: None, mode="single_template", target_ref=full["PAGE-B"]["ref"]) as detail_snap:
        actual = reader.detail(detail_snap, full["PAGE-B"]["ref"])
        assert {key: value for key, value in actual.items() if key not in ("materials", "template")} == full["PAGE-B"]
        assert expanded == [full["PAGE-B"]["operations"][0]["ref"]]


def test_gap_focus_and_gap_count_judge_reported_operations_by_one_rule(batch_client):
    """“工序缺项”筛选与批次的待补齐工序数是同一条规则：7 件报完工 3 件、必填项齐全的批次只是加工中，两边都不算缺项；
    再报一条没填有效工时的记录，两边一起把这道工序算作缺项。没有工序的 PAGE-A 只在筛选里算缺项（尚未生成工序）。"""
    conn = batch_client.batch_conn
    page_batches(conn)
    report_progress(conn)
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())

    def observed():
        listed = reader.read_page(batch_scope({"query": "PAGE-", "size": 10}))[0]["entities"]
        focused = reader.read_page(batch_scope({"query": "PAGE-", "size": 10, "focus": "gaps"}))[0]["entities"]
        ref = next(row["ref"] for row in listed if row["business_code"] == "PAGE-D")
        with reader.facts.detached_read_snapshot(bind=lambda _fingerprint: None, mode="single_template", target_ref=ref) as snap:
            detail = reader.detail(snap, ref)
        counts = {row["business_code"]: row["relationships"]["gap_count"] for row in listed}
        return counts, sorted(row["business_code"] for row in focused), detail

    counts, focused, detail = observed()
    assert detail["status"] == "processing" and detail["operations"][0]["execution_state"] == "partial"
    assert detail["relationships"]["gap_count"] == 0 and detail["operations"][0]["issues"] == []
    assert counts == {"PAGE-A": 0, "PAGE-B": 0, "PAGE-C": 1, "PAGE-D": 0}
    assert focused == ["PAGE-A", "PAGE-C"]

    ledger = LedgerCase(conn)
    op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='PAGE-D'").fetchone()[0]
    ledger.command("create", ledger.task(8, op_id), ledger.values(1, effective_processing_hours=None),
                   key="ledger-command-gap-incomplete")
    counts, focused, detail = observed()
    assert [item["code"] for item in detail["operations"][0]["issues"]] == ["report_fields_missing"]
    assert detail["relationships"]["gap_count"] == 1 and counts["PAGE-D"] == 1
    assert focused == ["PAGE-A", "PAGE-C", "PAGE-D"]


def test_batch_status_is_three_ledger_states_in_filters_and_export(batch_client):
    """批次状态只回答执行进度：状态筛选只认未开工、加工中、已完成，已排、已取消按非法筛选拒收；列筛选里的旧值只得空集；
    导出的“状态”列写三态中文。"""
    for status in ("scheduled", "cancelled"):
        response = batch_client.post(BASE + "/query", json={"status": status})
        assert response.status_code == 400 and response.get_json()["error"]["code"] == "invalid_input", status
    for status in ("pending", "processing", "completed"):
        assert batch_client.post(BASE + "/query", json={"status": status}).status_code == 200, status
    stale = batch_client.post(BASE + "/query", json={"column_filters": {"status": ["scheduled"]}})
    assert stale.status_code == 200 and stale.get_json()["data"]["entities"] == []
    scope = batch_scope({"query": "FREE-"})
    scope["snapshot_ref"] = batch_client.post(BASE + "/query", json=scope).get_json()["meta"]["snapshot_ref"]
    preview = batch_client.post(BASE + "/export-preview", json={"scope": scope, "selection": "filtered"}).get_json()
    exported = batch_client.get(BASE + "/export", query_string={"export_ref": preview["data"]["export_ref"]})
    workbook = load_workbook(BytesIO(exported.data), read_only=True, data_only=True)
    try:
        rows = list(workbook["批次信息"].iter_rows(values_only=True))
        assert rows[0][8] == "状态" and [row[8] for row in rows[1:]] == ["未开工"]
    finally:
        workbook.close()


def test_blank_stored_due_date_sorts_as_text_instead_of_failing(batch_client):
    conn = batch_client.batch_conn
    page_batches(conn)
    insert_row(conn, "Batches", {"batch_id": "PAGE-E", "part_no": "P1", "part_name": "retained name",
        "quantity": 1, "due_date": "", "priority": "normal", "ready_status": "yes"})
    conn.commit()
    scope = batch_scope({"query": "PAGE-", "sort": "due_date", "size": 10})
    response = batch_client.post(BASE + "/query", json=scope)
    assert response.status_code == 200, response.get_json()
    assert [row["business_code"] for row in response.get_json()["data"]["entities"]] == ["PAGE-E", "PAGE-D", "PAGE-B", "PAGE-C", "PAGE-A"]


def test_priority_status_and_readiness_sort_and_facets_follow_business_order(batch_client):
    conn = batch_client.batch_conn
    page_batches(conn)
    # 字母序与业务序在这三列上都不同；状态由报工台账得出：PAGE-B 已完成、PAGE-D 加工中、PAGE-A 与 PAGE-C 未开工。
    for code, priority in (("PAGE-B", "urgent"), ("PAGE-C", "critical")):
        conn.execute("UPDATE Batches SET priority=? WHERE batch_id=?", (priority, code))
    conn.commit()
    report_progress(conn)
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    # 列筛选齐套会走候选集的 Python 排序，不带它走 SQL 分页排序：两条路必须排出同一个顺序。
    python_path = {"ready_status": ["yes", "partial", "no"]}
    # 降序时同序号的批次仍按批次号升序（PAGE-A、PAGE-D 都是普通）。
    for field, ascending, descending in (
        ("priority", ["PAGE-C", "PAGE-B", "PAGE-A", "PAGE-D"], ["PAGE-A", "PAGE-D", "PAGE-B", "PAGE-C"]),
        ("status", ["PAGE-A", "PAGE-C", "PAGE-D", "PAGE-B"], ["PAGE-B", "PAGE-D", "PAGE-A", "PAGE-C"]),
    ):
        for filters in ({}, python_path):
            scope = batch_scope({"query": "PAGE-", "sort": field, "size": 10, "column_filters": filters})
            for direction, expected in (("asc", ascending), ("desc", descending)):
                entities = reader.read_page(dict(scope, direction=direction))[0]["entities"]
                assert [row["business_code"] for row in entities] == expected, (field, filters, direction)
    # 阶段一 SQL 的 derived_status 与投影的 batch_progress 同构：按状态筛出的批次正是投影状态相同的批次。
    listed, _ = reader.read_page(batch_scope({"query": "PAGE-", "size": 10}))
    statuses = {row["business_code"]: row["status"] for row in listed["entities"]}
    assert statuses == {"PAGE-A": "pending", "PAGE-B": "completed", "PAGE-C": "pending", "PAGE-D": "processing"}
    assert listed["metrics"]["completed"] == 1
    # 走候选集（列筛选齐套）时整批完工数与 SQL 分页同读 derived_status。
    candidate_path = reader.read_page(batch_scope({"query": "PAGE-", "size": 10, "column_filters": python_path}))[0]
    assert candidate_path["metrics"]["completed"] == 1
    for status in ("pending", "processing", "completed"):
        chosen = reader.read_page(batch_scope({"query": "PAGE-", "size": 10, "status": status}))[0]["entities"]
        assert [row["business_code"] for row in chosen] == sorted(code for code, value in statuses.items() if value == status)
    scope = batch_scope({"query": "PAGE-", "sort": "ready_status", "size": 10})
    assert [row["business_code"] for row in reader.read_page(scope)[0]["entities"]] == ["PAGE-A", "PAGE-B", "PAGE-D", "PAGE-C"]
    for field, values in (("priority", ["critical", "urgent", "normal"]),
                          ("status", ["pending", "processing", "completed"]),
                          ("ready_status", ["yes", "partial", "no"])):
        assert reader.read_facets(batch_scope({"query": "PAGE-"}), field)[0]["values"] == values


def test_filtered_selection_facets_and_export_use_two_stage_summaries(batch_client, monkeypatch):
    page_batches(batch_client.batch_conn)

    def no_details(_row):
        raise AssertionError("A batch list, selection, facet or basic export must not expand operation DTOs.")

    summarized_batches = []
    original_op_summary = BatchProjection.operation_summary

    def track_op_summary(self, batch, row):
        summarized_batches.append(batch["batch_id"])
        return original_op_summary(self, batch, row)

    monkeypatch.setattr(ExecutionProjection, "to_dict", no_details)
    monkeypatch.setattr(BatchProjection, "operation_summary", track_op_summary)
    scope = batch_scope({"query": "PAGE-", "size": 1, "column_filters": {"quantity": [2]}})
    response = batch_client.post(BASE + "/query", json=scope)
    assert response.status_code == 200, response.get_json()
    # Two-stage SQL pagination only assembles the 1 batch on page 1 ("PAGE-B"), skipping unshown "PAGE-C".
    assert summarized_batches == ["PAGE-B"]
    listed = response.get_json()
    assert listed["data"]["page"]["total"] == 2
    assert listed["data"]["entities"][0]["business_code"] == "PAGE-B"
    assert "operations" not in listed["data"]["entities"][0]
    scope["snapshot_ref"] = listed["meta"]["snapshot_ref"]
    summarized_batches.clear()
    selected = batch_client.post(BASE + "/selection", json=scope).get_json()
    assert selected["data"]["count"] == 2
    facet = batch_client.post(BASE + "/facets", json={"scope": scope, "field": "quantity"}).get_json()
    assert facet["data"]["values"] == [2, 3, 7]
    preview = batch_client.post(BASE + "/export-preview", json={"scope": scope, "selection": "filtered"}).get_json()
    assert preview["data"]["count"] == 2
    # Stage-1 selection/facets/export-preview never invoke stage-2 BatchProjection.operation_summary.
    assert summarized_batches == []

    def no_gap_check(_self, _facts, _batch_part_nos):
        raise AssertionError("批次清单只写批次头与三态进度，导出不判工序缺项。")

    with monkeypatch.context() as export_only:
        export_only.setattr(BatchOperationInspector, "__init__", no_gap_check)
        exported = batch_client.get(BASE + "/export", query_string={"export_ref": preview["data"]["export_ref"]})
    assert exported.status_code == 200 and exported.headers["X-Workbench-Row-Count"] == "2"
    assert summarized_batches == []
    workbook = load_workbook(BytesIO(exported.data), read_only=True, data_only=True)
    try:
        rows = list(workbook["批次信息"].iter_rows(values_only=True))
        assert [row[0] for row in rows[1:]] == ["PAGE-B", "PAGE-C"]
        assert [row[2] for row in rows[1:]] == [2, 2]
    finally:
        workbook.close()


def test_export_rows_are_the_list_summary_header_and_progress(batch_client):
    """批次清单的每一行就是列表摘要里导出要写的那几项：批次号、图号、六项字段、三态进度与有效齐套。导出的三态由工序台账
    读模型按批次归约，摘要由逐道工序的台账投影归约，已完成、加工中、未开工（含没有工序的空批）与部分齐套的批次逐项一致。"""
    conn = batch_client.batch_conn
    page_batches(conn)
    report_progress(conn)
    # PAGE-D 库里记的是部分齐套；挂上需求、核对与到料后，有效齐套由物料齐套两张表（BatchMaterials 内联复核列 + BatchMaterialArrivals）算出，导出与摘要同读这两张表。
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.execute("INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status, "
                 "reviewed_batch_quantity, quantity_review_required) VALUES (8802, 'PAGE-D', 'MAT1', 7, 3, 'no', 7, 0)")
    conn.execute("INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, quantity) VALUES (8802, '2020-01-01', 4)")
    conn.commit()
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    refs = reader.read_selection(batch_scope({"query": "PAGE-"}))[0]["refs"]
    export_sql = []
    conn.set_trace_callback(export_sql.append)
    try:
        with reader.facts.detached_read_snapshot(bind=lambda _fingerprint: None, mode="batch_export", target_refs=tuple(refs)) as snap:
            assert "Parts" not in snap.load()
            exported = reader.export_entities(snap, refs)
    finally:
        conn.set_trace_callback(None)
    assert _table_reads(export_sql, "Parts") == []
    with reader.facts.detached_read_snapshot(bind=lambda _fingerprint: None, mode="batch_closure", target_refs=tuple(refs)) as snap:
        projection = BatchProjection(snap.load())
        summaries = [projection.summary(snap.batch(ref)) for ref in refs]
    assert [row["status"] for row in exported] == ["pending", "completed", "pending", "processing"]
    assert exported[3]["display_ready_status"] == "yes"
    assert exported == [{"business_code": row["business_code"], "relationships": {"part_no": row["relationships"]["part_no"]},
                         "fields": row["fields"], "status": row["status"], "display_ready_status": row["display_ready_status"]}
                        for row in summaries]


def _table_reads(statements, table):
    """读 ``table`` 的语句：带引号或不带引号的整词表名都算。"""
    pattern = re.compile(r'(?<![A-Za-z0-9_"])"?' + table + r'"?(?![A-Za-z0-9_"])')
    return [sql for sql in statements if pattern.search(sql)]


def _row_reads(statements, table):
    """按行读 ``table`` 原表的语句（``raw_table_select_sql``）；聚合与连接里顺带用到这张表的不算。"""
    return [sql for sql in statements if sql.startswith(raw_table_select_sql(table) + " ")]


def test_gap_focus_page_reuses_the_gap_check_inspection_tables(batch_client, monkeypatch):
    """“工序缺项”筛选的分页：判定缺项时同一读事务里已读出候选工序、它们的外协上下文与静态资源目录，分页闭包直接切出
    当页批次的行，工序不再按行读第二遍，每张静态表和外协上下文都只读一次；已建好的检查器与已判工序的记录问题直接交给
    当页投影复用，不再建第二遍检查器或重算同一道工序。"""
    from core.services.workbench.batch.queries import _evaluate_candidates
    from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts

    conn = batch_client.batch_conn
    page_batches(conn)
    # PAGE-C、PAGE-D 各加一道外协工序并显式写入冻结外协上下文；分页只取 PAGE-C，缺项判定读的上下文比这一页多。
    tpl_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key='21' AND active=1").fetchone()[0]
    for code in ("PAGE-C", "PAGE-D"):
        insert_row(conn, "BatchOperations", {"op_code": code + "_02", "batch_id": code, "seq": 2, "op_type_id": "OT1",
            "op_type_name": "turning", "source": "external", "setup_hours": 0, "unit_hours": 0, "supplier_id": "S1", "ext_days": 1})
        op_id = conn.execute("SELECT id FROM BatchOperations WHERE op_code=?", (code + "_02",)).fetchone()[0]
        conn.execute(
            "INSERT INTO BatchExternalContexts(operation_id,part_no,sequence,template_operation_id,template_status,"
            "template_operation_ref,origin,captured_at) VALUES (?,'P1',2,21,'active',?,'template_copy','2026-10-01 00:00:00')",
            (op_id, tpl_ref),
        )
    conn.commit()
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    statements, inspector_inits, inspected_ops, verdict_calls = [], 0, [], []
    orig_init = BatchOperationInspector.__init__
    orig_record_issues = BatchOperationInspector.operation_record_issues
    orig_verdict = ExternalContextVerdicts.verdict

    def count_init(self, facts, batch_part_nos):
        nonlocal inspector_inits
        inspector_inits += 1
        orig_init(self, facts, batch_part_nos)

    def track_record_issues(self, batch, row):
        inspected_ops.append(row["id"])
        return orig_record_issues(self, batch, row)

    def track_verdict(self, op_id, *, part_no, sequence):
        verdict_calls.append(op_id)
        return orig_verdict(self, op_id, part_no=part_no, sequence=sequence)

    monkeypatch.setattr(BatchOperationInspector, "__init__", count_init)
    monkeypatch.setattr(BatchOperationInspector, "operation_record_issues", track_record_issues)
    monkeypatch.setattr(ExternalContextVerdicts, "verdict", track_verdict)
    conn.set_trace_callback(statements.append)
    try:
        focused, _ = reader.read_page(batch_scope({"query": "PAGE-", "sort": "quantity", "size": 1, "focus": "gaps"}))
    finally:
        conn.set_trace_callback(None)
    assert [row["business_code"] for row in focused["entities"]] == ["PAGE-C"]
    assert inspector_inits == 1
    assert len(inspected_ops) == len(set(inspected_ops))
    # 非合并外协工序只在 operation_record_issues 里核对一次 verdict，不再经 supplier_verdict 二次调用。
    assert len(verdict_calls) == len(set(verdict_calls))
    with read_transaction(conn):
        slim = _evaluate_candidates(
            reader.facts,
            batch_scope({"query": "PAGE-", "focus": "gaps", "ready_status": "no"}),
            material_day=reader.facts.material_day,
            need_readiness=True,
            need_derived=True,
            ordered=False,
            retain_stage2=False,
        )
    assert slim.readiness is None and slim.availability is None and slim.gaps is None
    assert [row["batch_id"] for row in slim.rows] == ["PAGE-C"]
    for table in _STATIC_RESOURCE_TABLES + ("BatchExternalContexts",):
        assert len(_table_reads(statements, table)) == 1, (table, _table_reads(statements, table))
    assert _row_reads(statements, "BatchOperations") == []
    listed = {row["business_code"]: row for row in reader.read_page(batch_scope({"query": "PAGE-", "size": 10}))[0]["entities"]}
    assert focused["entities"] == [listed["PAGE-C"]]

    repo = reader.facts.repo
    with read_transaction(conn):
        candidates = repo.query_candidates_stage1(batch_scope({"query": "PAGE-"}))
        inspected = repo.gap_check_tables([row["batch_id"] for row in candidates if row["op_cnt"] > 0])
        reused = repo.closure_batch_tables([listed["PAGE-C"]["ref"]], inspected=inspected)
        fresh = repo.closure_batch_tables([listed["PAGE-C"]["ref"]])
    assert len(inspected["BatchExternalContexts"]) == 2 and len(fresh["BatchExternalContexts"]) == 1
    assert len(inspected["BatchOperations"]) > len(fresh["BatchOperations"]) == 2
    assert reused == fresh


def test_readiness_page_slices_the_material_tables_its_readiness_check_read(batch_client, monkeypatch):
    """按有效齐套筛选或排序的分页：判有效齐套时同一读事务里已读出候选批次的物料齐套两张表（BatchMaterials 内联复核列 + BatchMaterialArrivals）
    并算出逐批齐套结论，分页闭包直接复用，两张表只按行读一次，MaterialReadiness 也只建一次。"""
    from core.services.material.stage_availability import MaterialReadiness

    conn = batch_client.batch_conn
    page_batches(conn)
    # PAGE-C 需求 2 件没到料，仍不齐套；PAGE-D 库里记的是部分齐套，到料后有效齐套为齐套。判齐套读两批的需求，分页只取 PAGE-C。
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    for req_id, code, required, available, arrived in ((8803, "PAGE-C", 2, 0, None), (8804, "PAGE-D", 7, 3, 4)):
        conn.execute("INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status, "
                     "reviewed_batch_quantity, quantity_review_required) VALUES (?, ?, 'MAT1', ?, ?, 'no', ?, 0)",
                     (req_id, code, required, available, required))
        if arrived is not None:
            conn.execute("INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, quantity) VALUES (?, '2020-01-01', ?)",
                         (req_id, arrived))
    conn.commit()
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    statements, readiness_builds = [], 0
    orig_from_tables = MaterialReadiness.from_tables

    def count_from_tables(tables):
        nonlocal readiness_builds
        readiness_builds += 1
        return orig_from_tables(tables)

    monkeypatch.setattr(MaterialReadiness, "from_tables", count_from_tables)
    conn.set_trace_callback(statements.append)
    try:
        focused, _ = reader.read_page(batch_scope({"query": "PAGE-", "focus": "unready", "size": 10}))
    finally:
        conn.set_trace_callback(None)
    assert [row["business_code"] for row in focused["entities"]] == ["PAGE-C"]
    assert readiness_builds == 1
    for table in ("BatchMaterials", "BatchMaterialArrivals"):
        assert len(_row_reads(statements, table)) == 1, (table, _row_reads(statements, table))
    listed = {row["business_code"]: row for row in reader.read_page(batch_scope({"query": "PAGE-", "size": 10}))[0]["entities"]}
    assert focused["entities"] == [listed["PAGE-C"]]

    repo = reader.facts.repo
    with read_transaction(conn):
        candidates = repo.query_candidates_stage1(batch_scope({"query": "PAGE-"}))
        readiness = repo.material_readiness_tables([row["batch_id"] for row in candidates if row["has_materials"]])
        reused = repo.closure_batch_tables([listed["PAGE-C"]["ref"]], readiness=readiness)
        fresh = repo.closure_batch_tables([listed["PAGE-C"]["ref"]])
    assert len(readiness["BatchMaterials"]) == 2 and len(fresh["BatchMaterials"]) == 1
    assert reused == fresh


def test_cross_batch_material_stage_is_diagnosed_without_leaking_id_or_foreign_ref(batch_client):
    """BatchMaterialStages 指向外批工序时，详情 200 可读、不暴露内部工序 ID 或外批 ref，给出明确归属异常诊断，
    列表摘要与详情保持同一两表有效齐套且均暴露 material_stage_invalid；未触碰下拉改到料量不误清绑定，重选本批工序或开工前用料后清除诊断。"""
    conn = batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    for bid in ("STAGE-OWNER", "STAGE-FOREIGN"):
        insert_row(conn, "Batches", {"batch_id": bid, "part_no": "P1", "part_name": "part",
                                     "quantity": 5, "due_date": "2026-10-18", "priority": "normal", "ready_status": "yes"})
        insert_row(conn, "BatchOperations", {"op_code": bid + "_01", "batch_id": bid, "seq": 1,
                                             "op_type_id": "OT1", "op_type_name": "turning", "source": "internal",
                                             "setup_hours": 0, "unit_hours": 1, "machine_id": "M1", "operator_id": "O1"})
    foreign_op_id = conn.execute("SELECT id FROM BatchOperations WHERE op_code='STAGE-FOREIGN_01'").fetchone()[0]
    conn.execute(
        "INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status) "
        "VALUES (99201, 'STAGE-OWNER', 'MAT1', 5, 5, 'yes')"
    )
    conn.execute("INSERT INTO BatchMaterialStages(requirement_id, operation_id) VALUES (99201, ?)", (foreign_op_id,))
    conn.commit()

    owner_ref = ref_for(batch_client, "batch", "STAGE-OWNER")
    resp = batch_client.get(BASE + "/" + owner_ref)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    det = resp.get_json()["data"]
    assert det["display_ready_status"] == "yes"
    assert any(item["code"] == "material_stage_invalid" for item in det["issues"])
    assert det["materials"]["display_status"] == "yes"
    query_resp = batch_client.post(BASE + "/query", json={"ready_status": "yes"})
    assert query_resp.status_code == 200, query_resp.get_data(as_text=True)
    owner_summary = next(
        row for row in query_resp.get_json()["data"]["entities"] if row["business_code"] == "STAGE-OWNER"
    )
    assert owner_summary["display_ready_status"] == det["display_ready_status"] == "yes"
    assert any(item["code"] == "material_stage_invalid" for item in owner_summary["issues"])
    [req] = det["materials"]["requirements"]
    assert req["operation_ref"] is None
    assert req["stage_operation_label"] == "使用工序归属异常"
    assert f"#{foreign_op_id}" not in str(req)
    assert req["issues"] == [{
        "code": "material_stage_invalid",
        "message": "使用工序不属于当前批次，请重新选择本批工序或改为开工前用料。",
    }]

    # 省略 operation_ref 仅改到料量时，沿用原绑定不误清
    keep_resp = post(
        batch_client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [{
                "row_key": req["row_key"],
                "material_ref": req["material_ref"],
                "required_quantity": 5,
                "available_quantity": 4,
                "arrivals": [],
            }],
        },
        key="cross-stage-keep-01",
        ref=owner_ref,
    )
    assert keep_resp.status_code == 200 and keep_resp.get_json()["result"] == "committed"
    assert conn.execute(
        "SELECT operation_id FROM BatchMaterialStages WHERE requirement_id=99201"
    ).fetchone()[0] == foreign_op_id

    # 显式改为开工前用料（operation_ref=None）后修复诊断并恢复齐套
    fix_resp = post(
        batch_client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [{
                "row_key": req["row_key"],
                "material_ref": req["material_ref"],
                "required_quantity": 5,
                "available_quantity": 5,
                "operation_ref": None,
                "arrivals": [],
            }],
        },
        key="cross-stage-fix-02",
        ref=owner_ref,
    )
    assert fix_resp.status_code == 200 and fix_resp.get_json()["result"] == "committed"
    fixed = batch_client.get(BASE + "/" + owner_ref).get_json()["data"]
    assert fixed["display_ready_status"] == "yes"
    assert not any(item["code"] == "material_stage_invalid" for item in fixed["issues"])
    assert fixed["materials"]["requirements"][0]["stage_operation_label"] is None
    assert fixed["materials"]["requirements"][0]["issues"] == []


def test_export_download_reads_only_the_tables_its_rows_write(batch_client):
    """批次清单下载只读导出各行要写的事实：批次身份、批次头、工序台账读模型按批次归约的三态、物料齐套两张表（BatchMaterials 内联复核列 + BatchMaterialArrivals）；
    不读零件（Parts），不按行读工序，不读正式计划与排程任务、逐条报工，也不读静态资源目录、外协上下文与回厂登记、数量拆分、使用工序绑定、
    物料主档，不数正式计划引用。指纹只由来源修订与物料日决定，读得少也和预检签票同一口径，票照常能下。"""
    conn = batch_client.batch_conn
    page_batches(conn)
    report_progress(conn)
    insert_row(conn, "BatchOperations", {"op_code": "PAGE-D_02", "batch_id": "PAGE-D", "seq": 2, "op_type_id": "OT1",
        "op_type_name": "turning", "source": "external", "setup_hours": 0, "unit_hours": 0, "supplier_id": "S1", "ext_days": 1})
    conn.commit()
    scope = batch_scope({"query": "PAGE-"})
    scope["snapshot_ref"] = batch_client.post(BASE + "/query", json=scope).get_json()["meta"]["snapshot_ref"]
    preview = batch_client.post(BASE + "/export-preview", json={"scope": scope, "selection": "filtered"}).get_json()
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        exported = batch_client.get(BASE + "/export", query_string={"export_ref": preview["data"]["export_ref"]})
    finally:
        conn.set_trace_callback(None)
    assert exported.status_code == 200 and exported.headers["X-Workbench-Row-Count"] == "4"
    omitted = _STATIC_RESOURCE_TABLES + ("Parts", "BatchExternalContexts", "WorkbenchOutsourcingReceipts",
                                        "BatchQuantitySplits", "BatchMaterialStages", "Materials", "Schedule",
                                        "ScheduleHistory", "WorkbenchProductionReports")
    assert {table: _table_reads(statements, table) for table in omitted} == {table: [] for table in omitted}
    assert not [sql for sql in statements if "reference_count" in sql]
    assert _row_reads(statements, "BatchOperations") == []
    assert len(_table_reads(statements, "OperationExecutionStates")) == 1
    workbook = load_workbook(BytesIO(exported.data), read_only=True, data_only=True)
    try:
        rows = list(workbook["批次信息"].iter_rows(values_only=True))
        assert [(row[0], row[8]) for row in rows[1:]] == [
            ("PAGE-A", "未开工"), ("PAGE-B", "已完成"), ("PAGE-C", "未开工"), ("PAGE-D", "加工中")]
    finally:
        workbook.close()


def test_export_ticket_binds_the_fingerprint_its_download_checks(batch_client, monkeypatch):
    """导出预检签票与下载验票是同一份批次事实指纹：当前筛选与选中两种范围签的票都能原样下载；签票后批次资料有变化，
    两张票都按导出范围有变化拒绝。当前筛选可以一批都没有（只下载表头）；超过一次导出的上限就在预检当场拒绝，不签票。"""
    from web.routes.workbench import batch_files

    conn = batch_client.batch_conn
    page_batches(conn)

    def listed_scope(**values):
        scope = batch_scope(values)
        scope["snapshot_ref"] = batch_client.post(BASE + "/query", json=scope).get_json()["meta"]["snapshot_ref"]
        return scope

    scope = listed_scope(query="PAGE-")
    refs = batch_client.post(BASE + "/selection", json=scope).get_json()["data"]["refs"]
    tickets = {}
    for selection, extra in (("filtered", {}), ("selected", {"refs": refs[:2]})):
        preview = batch_client.post(BASE + "/export-preview", json={"scope": scope, "selection": selection, **extra})
        assert preview.status_code == 200, preview.get_json()
        tickets[selection] = preview.get_json()["data"]
        download = batch_client.get(BASE + "/export", query_string={"export_ref": tickets[selection]["export_ref"]})
        assert download.status_code == 200 and download.headers["X-Workbench-Row-Count"] == str(tickets[selection]["count"])
    assert tickets["filtered"]["count"] == 4 and tickets["selected"]["count"] == 2

    empty = batch_client.post(BASE + "/export-preview", json={"scope": listed_scope(query="NO-SUCH-BATCH"), "selection": "filtered"})
    assert empty.status_code == 200 and empty.get_json()["data"]["count"] == 0
    blank = batch_client.get(BASE + "/export", query_string={"export_ref": empty.get_json()["data"]["export_ref"]})
    assert blank.status_code == 200 and blank.headers["X-Workbench-Row-Count"] == "0"

    def no_ticket(*_args, **_kwargs):
        raise AssertionError("超过导出上限的范围不签票。")

    with monkeypatch.context() as limited:
        limited.setattr(batch_files, "MAX_ROWS", 3)
        limited.setattr(batch_files, "save_preview", no_ticket)
        rejected = assert_error(batch_client.post(BASE + "/export-preview", json={"scope": scope, "selection": "filtered"}),
                                "invalid_input", 422)
    assert rejected["error"]["message"].startswith("当前筛选有 4 批，一次最多导出 3 批")

    conn.execute("UPDATE Batches SET remark='changed after preview' WHERE batch_id='PAGE-A'")
    conn.commit()
    for ticket in tickets.values():
        assert_error(batch_client.get(BASE + "/export", query_string={"export_ref": ticket["export_ref"]}), "snapshot_stale", 409)


def test_sql_pushdown_preserves_float_unicode_decimal_readiness_and_json_each_scale(batch_client, monkeypatch):
    # 批次数量由 Batches 的 CHECK 定为正整数：5.0 按 INTEGER 亲和存成 5，0 与负数写不进库。
    conn = batch_client.batch_conn
    insert_row(conn, "Parts", {"part_no": "P-UNICODE", "part_name": "Straße Welle"})
    insert_row(conn, "Parts", {"part_no": "P-UNUSED", "part_name": "unused catalog part"})
    for code, part_no, qty, priority in (
        ("PUSH-ONE", "P1", 1, "normal"),
        ("PUSH-FLOAT5", "P-UNICODE", 5.0, "urgent"),
    ):
        insert_row(
            conn,
            "Batches",
            {
                "batch_id": code,
                "part_no": part_no,
                "part_name": "part",
                "quantity": qty,
                "due_date": "2026-10-20",
                "priority": priority,
                "ready_status": "yes",
            },
        )
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.execute(
        "INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status, "
        "reviewed_batch_quantity, quantity_review_required) VALUES (8801, 'PUSH-ONE', 'MAT1', 0.3, 0.1, 'no', 1, 0)"
    )
    conn.execute(
        "INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, quantity) "
        "VALUES (8801, '2020-01-01', 0.2)"
    )
    conn.commit()

    # 1) quantity=[1] and quantity=[5.0] push down exact integers; 0.1 + 0.2 Decimal arrival covers 0.3 -> ready_status='yes'.
    one_resp = batch_client.post(
        BASE + "/query",
        json={"query": "PUSH-", "ready_status": "yes", "column_filters": {"quantity": [1]}},
    )
    assert one_resp.status_code == 200
    assert [row["business_code"] for row in one_resp.get_json()["data"]["entities"]] == ["PUSH-ONE"]

    float_resp = batch_client.post(BASE + "/query", json={"column_filters": {"quantity": [5.0]}})
    assert float_resp.status_code == 200
    float_codes = {row["business_code"] for row in float_resp.get_json()["data"]["entities"]}
    assert {"FREE-001", "PUSH-FLOAT5"} <= float_codes

    # 2) aps_casefold matches Python .casefold() ('ß' <-> 'SS') and stage-2 loads only page Parts.
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    unicode_query = batch_scope({"query": "STRASSE"})
    captured_parts = []
    orig_closure = reader.facts.repo.closure_batch_tables

    def spy_closure(target_refs, **kwargs):
        res = orig_closure(target_refs, **kwargs)
        captured_parts.extend(row["part_no"] for row in res["Parts"])
        return res

    monkeypatch.setattr(reader.facts.repo, "closure_batch_tables", spy_closure)
    matched, _ = reader.read_page(unicode_query)
    assert [row["business_code"] for row in matched["entities"]] == ["PUSH-FLOAT5"]
    assert captured_parts == ["P-UNICODE"]
    choices = batch_client.get(BASE + "/choices").get_json()["data"]
    assert {"P1", "P-UNICODE", "P-UNUSED"} <= {row["business_code"] for row in choices["parts"]}

    # 3) >1000 items in column_filters / batch_ids bind via json_each(?) without hitting SQLite's 999 parameter limit.
    large_codes = [f"ABSENT-{idx:04d}" for idx in range(1250)] + ["PUSH-ONE", "PUSH-FLOAT5"]
    large_resp = batch_client.post(
        BASE + "/query",
        json={
            "batch_ids": large_codes,
            "column_filters": {"business_code": large_codes, "priority": ["normal", "urgent"]},
        },
    )
    assert large_resp.status_code == 200, large_resp.get_json()
    assert [row["business_code"] for row in large_resp.get_json()["data"]["entities"]] == ["PUSH-FLOAT5", "PUSH-ONE"]
    # One locator past the bound is refused with the bound in the message, not truncated.
    monkeypatch.setattr(batch_query, "MAX_WINDOW_BATCHES", len(large_codes) - 1)
    refused = batch_client.post(BASE + "/query", json={"batch_ids": large_codes})
    assert refused.status_code == 400 and refused.get_json()["error"]["code"] == "invalid_input"
    assert refused.get_json()["error"]["message"] == "一次最多选 1251 个批次，请缩小范围后重试。"


def test_read_page_and_detached_snapshot_project_execution_outside_sqlite_transaction(batch_client, monkeypatch):
    from core.services.workbench.batch import execution as execution_mod
    from core.services.workbench.batch import facts as facts_mod

    conn = batch_client.batch_conn
    page_batches(conn)
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    observed = []
    original_project = execution_mod.project_execution_snapshot

    def verify_outside_tx(raw):
        assert conn.in_transaction is False
        observed.append(len(raw["facts"]["operations"]))
        return original_project(raw)

    monkeypatch.setattr(execution_mod, "project_execution_snapshot", verify_outside_tx)
    monkeypatch.setattr(facts_mod, "project_execution_snapshot", verify_outside_tx)

    plain_page, _ = reader.read_page(batch_scope({"query": "PAGE-", "size": 2}))
    assert [row["business_code"] for row in plain_page["entities"]] == ["PAGE-A", "PAGE-B"]
    unready_page, _ = reader.read_page(batch_scope({"query": "PAGE-", "focus": "unready", "size": 2}))
    assert [row["business_code"] for row in unready_page["entities"]] == ["PAGE-C", "PAGE-D"]
    target_ref = plain_page["entities"][1]["ref"]
    with reader.facts.detached_read_snapshot(bind=lambda _fingerprint: None, mode="single_template", target_ref=target_ref) as snap:
        assert conn.in_transaction is False
        det = reader.detail(snap, target_ref)
        assert det["business_code"] == "PAGE-B"
    assert observed == [1, 2, 1]


def test_readiness_preflight_stage1_queries_and_merged_group_lookup_skip_redundant_work(batch_client, monkeypatch):
    """R5-MIN-1 & R5-OD-3a/3b/3c/3d：齐套导出超限预检与全选/分面不跑物料 ORDER BY rowid、不展开缺项列表、非状态口径不扫工序台账；首页按批次号读仅跑 1 次工序聚合；合并外协工序按整组周期判模板完整。"""
    from core.services.material.stage_availability import MaterialReadiness
    from web.routes.workbench import batch_files

    conn = batch_client.batch_conn
    page_batches(conn)
    report_progress(conn)
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    for req_id, code in ((8901, "PAGE-A"), (8902, "PAGE-B"), (8903, "PAGE-D")):
        conn.execute(
            "INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status, "
            "reviewed_batch_quantity, quantity_review_required) VALUES (?, ?, 'MAT1', 2, 1, 'no', 2, 0)",
            (req_id, code),
        )
        conn.execute(
            "INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, quantity) VALUES (?, '2020-01-01', 1)",
            (req_id,),
        )
    conn.commit()
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())

    # 1) R5-OD-3a：按批次号读首页时，工序台账聚合只跑 1 次（stats），取 page_refs 直接查 candidate_batches。
    page_sql = []
    conn.set_trace_callback(page_sql.append)
    try:
        listed, _ = reader.read_page(batch_scope({"query": "PAGE-", "sort": "business_code", "size": 2}))
    finally:
        conn.set_trace_callback(None)
    assert listed["metrics"] == {"scope": "filtered", "total": 4, "completed": 1}
    assert [row["business_code"] for row in listed["entities"]] == ["PAGE-A", "PAGE-B"]
    assert len(_table_reads(page_sql, "OperationExecutionStates")) == 1, page_sql

    # 2) R5-MIN-1 & R5-OD-3b/3c：齐套筛选导出预检（超限 422）、全选与非状态分面零 ORDER BY rowid、零 readiness_state、零工序台账聚合。
    ready_scope = batch_scope({"query": "PAGE-", "ready_status": "yes"})
    ready_scope["snapshot_ref"] = batch_client.post(BASE + "/query", json=ready_scope).get_json()["meta"]["snapshot_ref"]
    traced_sql = []
    with monkeypatch.context() as guarded:
        guarded.setattr(batch_files, "MAX_ROWS", 2)
        guarded.setattr(
            MaterialReadiness,
            "readiness_state",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("retain_stage2=False 不应调用 readiness_state 拼缺项列表")),
        )
        conn.set_trace_callback(traced_sql.append)
        try:
            rejected = assert_error(
                batch_client.post(BASE + "/export-preview", json={"scope": ready_scope, "selection": "filtered"}),
                "invalid_input",
                422,
            )
            sel, _ = reader.read_selection(batch_scope({"query": "PAGE-", "ready_status": "yes", "sort": "business_code"}))
            facets, _ = reader.read_facets(batch_scope({"query": "PAGE-", "ready_status": "yes"}), "part_no")
        finally:
            conn.set_trace_callback(None)
    assert "一次最多导出 2 批" in rejected["error"]["message"]
    assert sel["count"] == 3 and facets["values"] == ["P1"]
    assert _table_reads(traced_sql, "OperationExecutionStates") == []
    assert _table_reads(traced_sql, "BatchOperations") == []
    for table in ("BatchMaterials", "BatchMaterialArrivals"):
        mat_reads = _row_reads(traced_sql, table)
        assert mat_reads and all("ORDER BY" not in sql.upper() for sql in mat_reads), (table, mat_reads)
    for mat_sql in _row_reads(traced_sql, "BatchMaterials")[:1] + _row_reads(traced_sql, "BatchMaterialArrivals")[:1]:
        plan_rows = conn.execute("EXPLAIN QUERY PLAN " + mat_sql).fetchall()
        assert not any("TEMP B-TREE" in str(tuple(row)).upper() for row in plan_rows), plan_rows

    # 3) R5-OD-3d：合并外协工序（逐序周期为空）在模板完整度检查中按所在外协组的整组周期判完整。
    insert_row(conn, "Parts", {"part_no": "P-MERGED", "part_name": "merged part",
                               "route_confirmed_at": "2026-10-01 00:00:00",
                               "source_confirmed_at": "2026-10-01 00:00:00",
                               "hours_confirmed_at": "2026-10-01 00:00:00"})
    conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('OT-EXT-M', '外协热处理', 'external')")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('S1', 'OT-EXT-M')")
    insert_row(conn, "ExternalGroups", {"group_id": "EG-M1", "part_no": "P-MERGED", "start_seq": 1, "end_seq": 2,
                                        "merge_mode": "merged", "total_days": 5, "supplier_id": "S1"})
    for seq in (1, 2):
        insert_row(conn, "PartOperations", {"part_no": "P-MERGED", "seq": seq, "op_type_id": "OT-EXT-M",
                                            "op_type_name": "外协热处理", "source": "external", "supplier_id": "S1",
                                            "ext_days": None, "ext_group_id": "EG-M1", "status": "active",
                                            "source_confirmed_at": "2026-10-01 00:00:00",
                                            "hours_confirmed_at": "2026-10-01 00:00:00"})
    insert_row(conn, "Batches", {"batch_id": "MERGED-B1", "part_no": "P-MERGED", "part_name": "merged part",
                                 "quantity": 4, "due_date": "2026-10-20", "priority": "normal", "ready_status": "yes"})
    conn.commit()
    merged_ref = ref_for(batch_client, "batch", "MERGED-B1")
    with reader.facts.detached_read_snapshot(bind=lambda _fp: None, mode="single_template", target_ref=merged_ref) as snap:
        det = reader.detail(snap, merged_ref)
    assert det["template"]["complete"] is True


def test_gap_check_scopes_static_tables_without_order_by_and_export_skips_material_order_by(batch_client, monkeypatch):
    """R6-OD-5..7 + R7-OD-1 + R7-OD-4：gap_check_tables 只按候选实际引用的资源/工种无序读取静态表；
    export_entities 走轻量 batch_status（零 readiness_diagnostics）；按齐套排序分页仅对当页切片批次构造 readiness_diagnostics。"""
    from core.services.material.stage_availability import MaterialReadiness

    conn = batch_client.batch_conn
    insert_row(
        conn,
        "Batches",
        {
            "batch_id": "NARROW-GAP-1",
            "part_no": "P1",
            "part_name": "narrow",
            "quantity": 3,
            "due_date": "2026-10-25",
            "priority": "normal",
            "ready_status": "no",
        },
    )
    insert_row(
        conn,
        "BatchOperations",
        {
            "op_code": "NARROW-GAP-1_01",
            "batch_id": "NARROW-GAP-1",
            "seq": 1,
            "op_type_id": "OT1",
            "op_type_name": "turning",
            "source": "internal",
            "setup_hours": 0,
            "unit_hours": 0,
            "machine_id": None,
            "operator_id": None,
        },
    )
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.execute(
        "INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status, "
        "reviewed_batch_quantity, quantity_review_required) VALUES (9901, 'NARROW-GAP-1', 'MAT1', 3, 1, 'no', 3, 0)"
    )
    conn.execute(
        "INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, quantity) VALUES (9901, '2026-10-10', 2)"
    )
    conn.commit()

    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    repo = reader.facts.repo
    gap_sql = []
    with read_transaction(conn):
        conn.set_trace_callback(gap_sql.append)
        try:
            tables = repo.gap_check_tables(["NARROW-GAP-1"])
        finally:
            conn.set_trace_callback(None)
    assert len(tables["OpTypes"]) == 1
    op_type_reads = _row_reads(gap_sql, "OpTypes")
    assert len(op_type_reads) == 1 and "ORDER BY" not in op_type_reads[0].upper()
    for unreferenced in (
        "Machines",
        "MachineOpTypes",
        "Operators",
        "OperatorSkills",
        "Suppliers",
        "WorkbenchSupplierOpTypes",
        "PartOperationExternalOptions",
    ):
        assert _table_reads(gap_sql, unreferenced) == [], (unreferenced, _table_reads(gap_sql, unreferenced))

    narrow_ref = ref_for(batch_client, "batch", "NARROW-GAP-1")
    with read_transaction(conn):
        assert [r["entity_key"] for r in repo._fetch_entity_refs_by_refs([narrow_ref], kind="batch")] == ["NARROW-GAP-1"]
        assert repo._fetch_entity_refs_by_refs([narrow_ref], kind="part") == []

    export_sql = []
    conn.set_trace_callback(export_sql.append)
    try:
        with monkeypatch.context() as mp_exp:
            mp_exp.setattr(
                MaterialReadiness,
                "readiness_diagnostics",
                lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("批次导出不应构造 readiness_diagnostics")),
            )
            with reader.facts.detached_read_snapshot(
                bind=lambda _fp: None, mode="batch_export", target_refs=(narrow_ref,)
            ) as snap:
                exported = reader.export_entities(snap, [narrow_ref])
    finally:
        conn.set_trace_callback(None)
    assert exported[0]["display_ready_status"] == "yes"
    for mat_table in ("BatchMaterials", "BatchMaterialArrivals"):
        reads = _row_reads(export_sql, mat_table)
        assert len(reads) == 1 and "ORDER BY" not in reads[0].upper(), (mat_table, reads)

    for idx in range(25):
        bid = f"RDY-SLICE-{idx:02d}"
        insert_row(
            conn,
            "Batches",
            {
                "batch_id": bid,
                "part_no": "P1",
                "part_name": "slice",
                "quantity": 2,
                "due_date": "2026-10-25",
                "priority": "normal",
                "ready_status": "no",
            },
        )
        conn.execute(
            "INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status, "
            "reviewed_batch_quantity, quantity_review_required) VALUES (?, ?, 'MAT1', 2, ?, 'no', 2, 0)",
            (9950 + idx, bid, idx % 3),
        )
    conn.commit()
    diag_batches = []
    orig_diag = MaterialReadiness.readiness_diagnostics
    with monkeypatch.context() as mp_page:
        mp_page.setattr(
            MaterialReadiness,
            "readiness_diagnostics",
            lambda self, batch, day: (diag_batches.append(batch["batch_id"]), orig_diag(self, batch, day))[1],
        )
        sliced_page, _ = reader.read_page(
            batch_scope({"query": "RDY-SLICE-", "sort": "ready_status", "page": 2, "size": 5})
        )
    assert len(sliced_page["entities"]) == 5 and sliced_page["page"]["total"] == 25
    assert diag_batches == [row["business_code"] for row in sliced_page["entities"]]

