"""The upload route alone admits format and mode; file rollback and duplicate-click replay use the committed receipt."""

import pytest

from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.process.file_codec import encode_process_file
from core.services.workbench.process.file_route import ProcessRouteFileOperations
from data.repositories.workbench_command_repo import WorkbenchCommandRepository
from data.repositories.workbench_process_hours_repo import WorkbenchProcessHoursRepository
from tests.workbench.process_file_api_support import (
    file_api_fixture,
    node_contract,
    not_saved_failure,
)
from tests.workbench.process_stage_api_support import BASE, PART, rejected, success

_fixture = file_api_fixture


@pytest.mark.parametrize("kind", ["route", "hours"])
def test_upload_rejects_unknown_format_without_writes(file_api, kind):
    before = file_api.snapshot()
    body = rejected(file_api.upload(kind, encode_process_file(kind, [], "csv").content, fmt="txt"), "invalid_input", 422)
    assert [field["path"] for field in body["error"]["fields"]] == ["format"]
    assert file_api.snapshot() == before


@pytest.mark.parametrize("kind", ["route", "hours"])
def test_upload_rejects_non_upsert_mode_without_writes(file_api, kind):
    before = file_api.snapshot()
    body = rejected(file_api.upload(kind, encode_process_file(kind, [], "csv").content, mode="replace"), "invalid_input", 400)
    assert body["error"]["fields"] == []
    assert file_api.snapshot() == before


_BLANK_CODE = "图号不能留空。请补填后重新导入。"


@pytest.mark.parametrize("kind,content,errors", [
    ("hours", "business_code,sequence,unit_hours\r\n,10,1\r\nPROC-001,abc,1\r\n",
     [("business_code", _BLANK_CODE), ("sequence", "工序必须填写正整数，不接受小数、科学记数法或单位。")]),
    ("route", "business_code,label\r\n   ,名称\r\n\\N,名称\r\n",
     [("business_code", _BLANK_CODE), ("business_code", _BLANK_CODE)]),
])
def test_preview_reports_a_bad_key_cell_once(file_api, kind, content, errors):
    rows = success(file_api.upload(kind, content.encode("utf-8-sig")))["data"]["rows"]
    # 图号、工序号只由解码层报一次；领域层只读已准入的关键值，不再另报一条。
    assert [row["errors"] for row in rows] == [
        [{"row": number, "field": field, "code": "invalid_input", "message": message}]
        for number, (field, message) in enumerate(errors, start=2)]


@pytest.mark.parametrize("kind", ["route", "hours"])
@pytest.mark.parametrize("fmt,status", [("txt", 422), ("XLSX", 422), ("csv", 200), ("xlsx", 200)])
def test_template_admits_format_at_route(file_api, kind, fmt, status):
    response = file_api.client.get(BASE + "/process-files/" + kind + "/template", query_string={"format": fmt})
    if status == 200:
        assert response.status_code == 200 and response.headers["Content-Disposition"].startswith("attachment")
        assert response.headers["Content-Disposition"].endswith("." + fmt)
    else:
        body = rejected(response, "invalid_input", status)
        assert [field["path"] for field in body["error"]["fields"]] == ["format"]


@pytest.mark.parametrize("kind,failure", [("route", "second-row"), ("hours", "receipt")])
def test_row_or_receipt_failure_rolls_back_whole_file(file_api, monkeypatch, kind, failure):
    body = file_api.file_intent(kind)
    if failure == "receipt":
        owner, name = WorkbenchCommandRepository, "insert"
    else:
        owner, name = ProcessRouteFileOperations, "_apply_row"
    original = getattr(owner, name)
    calls = []

    def fail_after(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(True)
        if len(calls) == (1 if failure == "receipt" else 2):
            raise OSError("injected file failure after mutation")
        return result

    before = file_api.snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, fail_after)
        not_saved_failure(file_api.file_post(kind, "confirm", body))
    assert len(calls) == (1 if failure == "receipt" else 2)
    assert file_api.snapshot() == before
    with file_api.database() as conn:
        assert WorkbenchCommandService(conn).repo.get(body["request_key"]) is None
    result = success(file_api.file_post(kind, "confirm", body))
    node_contract(result, kind, body=body)


@pytest.mark.parametrize("kind", ["route"])
def test_duplicate_confirm_replays_actual_committed_receipt(file_api, kind):
    body = file_api.file_intent(kind)
    first = success(file_api.file_post(kind, "confirm", body))
    assert first["result"] == "committed" and first["replayed"] is False
    before = file_api.snapshot()
    receipt = success(file_api.file_post(kind, "confirm", body))
    node_contract(receipt, kind, body=body)
    assert receipt == {**first, "replayed": True}
    assert file_api.snapshot() == before
    created = next(row for row in file_api.rows("Parts") if row["part_no"] == "FILE-NEW")
    identity = next(row for row in file_api.rows("WorkbenchEntityRefs")
                    if row["kind"] == "part" and row["entity_key"] == "FILE-NEW" and row["active"])
    assert created["route_raw"] == "10车削" and created["route_parsed"] == "yes"
    assert identity["revision"] == 1


def test_hours_batch_uses_prepared_rows_and_rolls_back_a_failed_second_write(file_api, monkeypatch):
    import sqlite3

    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository
    from tests.workbench.process_stage_api_support import PART

    body = file_api.file_intent("hours")
    before, calls, writes = file_api.snapshot(), [], []
    read_closure = WorkbenchProcessQueryRepository.part_closure
    update = WorkbenchProcessHoursRepository.update_operation_hours

    def observed(self, codes):
        calls.append(list(codes))
        return read_closure(self, codes)

    def fail_second_write(self, op_id, values):
        # The second row's write reaches SQLite, then storage fails: the first row's write is already applied.
        update(self, op_id, values)
        writes.append(op_id)
        if len(writes) == 2:
            raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchProcessQueryRepository, "part_closure", observed)
        patch.setattr(WorkbenchProcessHoursRepository, "update_operation_hours", fail_second_write)
        not_saved_failure(file_api.file_post("hours", "confirm", body))
    # The confirmation reads the closure of the file's one part once, not the whole catalog per row; the failed
    # batch leaves neither row written.
    assert calls == [[PART]] and len(writes) == 2
    assert file_api.snapshot() == before
    calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchProcessQueryRepository, "part_closure", observed)
        receipt = success(file_api.file_post("hours", "confirm", body))
    assert calls == [[PART]]
    assert receipt["data"]["summary"]["update"] == 2
    node_contract(receipt, "hours", body=body)


def test_route_file_writes_changed_part_fields_together(file_api, monkeypatch):
    from data.repositories.part_repo import PartRepository
    from tests.workbench.process_stage_api_support import PART

    preview = file_api.preview_rows("route", [{"business_code": PART, "label": "new name", "remark": "new remark",
                                               "route_raw": "10车削20热处理30终检"}])
    assert preview["data"]["can_confirm"]
    writes = []
    update = PartRepository.update

    def observed(repo, code, fields):
        writes.append((code, fields))
        return update(repo, code, fields)

    monkeypatch.setattr(PartRepository, "update", observed)
    result = success(file_api.file_post("route", "confirm", file_api.file_body(preview)))
    assert result["result"] == "committed" and len(writes) == 1
    assert writes[0][0] == PART and writes[0][1] == {
        "part_name": "new name", "remark": "new remark", "route_raw": "10车削20热处理30终检", "route_parsed": "yes"}


@pytest.mark.parametrize("kind,row_count", [("route", 1), ("hours", 3)])
def test_process_export_outlives_original_read_token(file_api, monkeypatch, kind, row_count):
    from core.services.workbench.process.file_codec import decode_process_file
    from tests.workbench.process_stage_api_support import BASE, PART
    from web import public_token_registry

    clock = [1000.0]
    monkeypatch.setattr(public_token_registry.time, "time", lambda: clock[0])
    body, listed = file_api.export_body(scope={"query": PART}, selection="filtered")
    clock[0] = 1800.0
    preview = success(file_api.file_post(kind, "export-preview", body))
    export_ref = preview["data"]["export_ref"]
    assert preview["data"]["row_count"] == row_count

    clock[0] = 1901.0
    rejected(file_api.client.get(BASE + "/entities/part", query_string={
        "query": PART, "size": 2, "snapshot_ref": body["snapshot_ref"]}), "snapshot_stale")
    download = file_api.download(kind, export_ref)
    assert download.status_code == 200, download.get_json()
    assert download.headers["X-Workbench-Snapshot-Ref"] == body["snapshot_ref"]
    assert download.headers["X-Workbench-As-Of"] == listed["meta"]["as_of"]
    rows, _ = decode_process_file(kind, download.data, "csv")
    assert len(rows) == row_count and all(row["values"]["business_code"] == PART for row in rows)

    clock[0] = 2701.0
    rejected(file_api.download(kind, export_ref), "snapshot_stale")


@pytest.mark.parametrize("rename", [
    "UPDATE Machines SET name='改名车床' WHERE machine_id='PROC-M'",
    "UPDATE Operators SET name='改名人员' WHERE operator_id='PROC-O'",
])
def test_machine_or_operator_rename_keeps_process_list_and_export_current(file_api, rename):
    # 工艺不读设备和人员：它们改名推进全域身份表的修订，但工艺列表续读、导出预检与下载都不过期。
    file_api.execute("INSERT INTO Machines(machine_id,name) VALUES ('PROC-M','车床')")
    file_api.execute("INSERT INTO Operators(operator_id,name) VALUES ('PROC-O','张三')")
    body, _ = file_api.export_body(selection="all", size=2)
    preview = success(file_api.file_post("route", "export-preview", body))
    file_api.execute(rename)
    page = file_api.client.get(BASE + "/entities/part", query_string={"page": 2, "size": 2, "snapshot_ref": body["snapshot_ref"]})
    assert page.status_code == 200, page.get_json()
    assert success(file_api.file_post("route", "export-preview", body))["data"]["row_count"] == preview["data"]["row_count"]
    download = file_api.download("route", preview["data"]["export_ref"])
    assert download.status_code == 200, download.get_json()


@pytest.mark.parametrize("kind,row_count", [("route", 1), ("hours", 3)])
def test_detail_export_reuses_target_snapshot_across_unrelated_template_changes(file_api, kind, row_count):
    from core.services.workbench.process.file_codec import decode_process_file
    from tests.workbench.process_stage_api_support import PART

    target = file_api.ref()
    body, detail = file_api.export_body(target=target, selection="explicit", refs=[target])
    file_api.execute("UPDATE Parts SET remark='其他零件已更新' WHERE part_no='PROC-003'")
    preview = success(file_api.file_post(kind, "export-preview", body))
    assert preview["data"]["row_count"] == row_count
    file_api.execute("UPDATE PartOperations SET unit_hours=9 WHERE part_no='PROC-004'")
    download = file_api.download(kind, preview["data"]["export_ref"])
    assert download.status_code == 200, download.get_json()
    assert download.headers["X-Workbench-Snapshot-Ref"] == detail["meta"]["snapshot_ref"]
    rows, _ = decode_process_file(kind, download.data, "csv")
    assert len(rows) == row_count and all(row["values"]["business_code"] == PART for row in rows)


def test_explicit_list_export_downloads_preflighted_refs_and_rechecks_the_snapshot(file_api, monkeypatch):
    from core.services.workbench.process import scope as process_scope
    from core.services.workbench.process.file_codec import decode_process_file
    from tests.workbench.process_stage_api_support import PART
    from web.routes.workbench import process_file_exports

    body, _ = file_api.export_body(selection="explicit", refs=[file_api.ref()])
    preview = success(file_api.file_post("route", "export-preview", body))
    with monkeypatch.context() as patch:
        for owner, name in ((process_file_exports, "_export_selection"), (process_scope, "check_part_ref")):
            patch.setattr(owner, name, lambda *args: pytest.fail("下载不该再准入预检已存的范围"))
        download = file_api.download("route", preview["data"]["export_ref"])
    assert download.status_code == 200, download.get_json()
    rows, _ = decode_process_file("route", download.data, "csv")
    assert [row["values"]["business_code"] for row in rows] == [PART]
    preview = success(file_api.file_post("route", "export-preview", body))
    file_api.execute("UPDATE Parts SET remark='导出预检后已改' WHERE part_no=?", (PART,))
    rejected(file_api.download("route", preview["data"]["export_ref"]), "snapshot_stale")


def test_detail_export_rejects_nontext_target_before_capture(file_api):
    target = file_api.ref()
    body, _ = file_api.export_body(target=target, selection="explicit", refs=[target])
    body["target_ref"] = {"ref": target}
    rejected(file_api.file_post("route", "export-preview", body), "invalid_input", 400)
    bad_refs_body, _ = file_api.export_body(selection="explicit", refs=["not-a-part-ref"])
    bad_refs = rejected(file_api.file_post("route", "export-preview", bad_refs_body), "invalid_input", 422)
    assert bad_refs["error"]["message"] == "请选择有效的零件记录，选择列表不能为空或重复。"
    bad_target = rejected(file_api.upload("route", b"bad,header\r\n1,2\r\n", target="not-a-part-ref"), "entity_not_found", 404)
    assert bad_target["error"]["message"] == "零件记录不存在，请返回列表重新选择。"


def test_route_file_create_reuses_workflow_identities_and_outer_command_transaction(file_api, monkeypatch):
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.process.queries import WorkbenchProcessQueryService

    preview = file_api.preview_rows(
        "route",
        [
            {"business_code": "FILE-NEW-ROUTE", "label": "带路线新件", "route_raw": "10车削", "remark": ""},
            {"business_code": "FILE-NEW-EMPTY", "label": "无路线新件", "route_raw": "", "remark": ""},
        ],
    )
    assert preview["data"]["can_confirm"]
    statements = []
    original_execute = WorkbenchCommandService.execute

    def trace_execute(self, **kwargs):
        self.conn.set_trace_callback(statements.append)
        try:
            return original_execute(self, **kwargs)
        finally:
            self.conn.set_trace_callback(None)

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchCommandService, "execute", trace_execute)
        receipt = success(file_api.file_post("route", "confirm", file_api.file_body(preview)))

    assert any(sql == "BEGIN IMMEDIATE" for sql in statements)
    assert any(sql == "COMMIT" for sql in statements)
    assert not any("SAVEPOINT" in sql for sql in statements)
    assert not any("FROM WorkbenchEntityRefs WHERE kind = 'part' AND entity_key =" in sql for sql in statements)

    route_ref = file_api.ref(code="FILE-NEW-ROUTE")
    empty_ref = file_api.ref(code="FILE-NEW-EMPTY")
    rows_by_code = {row["business_code"]: row for row in receipt["data"]["rows"]}
    assert rows_by_code["FILE-NEW-ROUTE"]["entity_ref"] == route_ref
    assert rows_by_code["FILE-NEW-EMPTY"]["entity_ref"] == empty_ref
    assert receipt["data"]["affected_refs"] == sorted([route_ref, empty_ref])

    route_detail = file_api.detail("FILE-NEW-ROUTE")["data"]["workflow"]
    empty_detail = file_api.detail("FILE-NEW-EMPTY")["data"]["workflow"]
    assert route_detail["route"]["state"] == "confirmed"
    assert empty_detail["route"]["state"] == "missing"

    with file_api.database() as conn:
        reader = WorkbenchProcessQueryService(conn)
        assert not conn.in_transaction
        with reader.read_snapshot():
            assert conn.in_transaction
        assert not conn.in_transaction

        nested_sql = []
        with TransactionManager(conn).transaction(begin_immediate=True):
            assert conn.in_transaction
            conn.set_trace_callback(nested_sql.append)
            try:
                with reader.read_snapshot():
                    assert conn.in_transaction
            finally:
                conn.set_trace_callback(None)
            assert conn.in_transaction
        assert not conn.in_transaction
        assert not any("SAVEPOINT" in sql for sql in nested_sql)


@pytest.mark.parametrize("kind,row_count", [("route", 1), ("hours", 3)])
@pytest.mark.parametrize("selection", ["explicit", "filtered"])
def test_list_export_of_selected_parts_reads_only_their_closure(file_api, monkeypatch, kind, row_count, selection):
    from core.services.workbench.process.file_codec import decode_process_file
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository
    from tests.workbench.process_stage_api_support import PART

    options = {"refs": [file_api.ref()]} if selection == "explicit" else {"scope": {"query": PART}}
    with monkeypatch.context() as patch:
        for name in ("parts", "operations", "groups"):
            patch.setattr(WorkbenchProcessQueryRepository, name,
                          lambda *args: pytest.fail("勾选或筛选导出只读命中零件的闭包，不读整张模板表"))
        _, preview, download = file_api.export(kind, selection=selection, **options)
    assert preview["data"]["row_count"] == row_count and preview["data"]["part_count"] == 1
    rows, _ = decode_process_file(kind, download.data, "csv")
    assert len(rows) == row_count and all(row["values"]["business_code"] == PART for row in rows)


def test_route_file_preview_joins_the_dictionaries_without_judging_workflows(file_api, monkeypatch):
    from core.services.workbench.process import template_facts
    from tests.workbench.process_stage_api_support import PART

    rows = [{"business_code": PART, "label": "轴套", "route_raw": "10车削20热处理30终检"}]
    with monkeypatch.context() as patch:
        patch.setattr(template_facts, "TemplateSourceFacts", lambda *args: pytest.fail("路线文件预检只关联工种和供应商，不判归属规则"))
        preview = file_api.preview_rows("route", rows)
    [row] = preview["data"]["rows"]
    assert row["result"] == "update" and row["route_summary"]["can_confirm_route"], row
    assert [item["change"] for item in row["route_summary"]["differences"]] == ["retained", "retained", "changed"]


_SHOWN_OPERATION = ("source_suggestion", "supplier_label", "external_days", "basis")


def test_route_file_and_form_previews_report_a_retained_operation_missing_its_cycle_alike(file_api):
    # 保留下来的外协工序没填周期：表单预检与文件预检的诊断都报这条缺项，文件预检不能只显示“检查通过”。
    file_api.execute("INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) VALUES ('GAP-01','缺周期件','10车削20热处理','yes')")
    file_api.execute("""INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,
        setup_hours,unit_hours,status) VALUES ('GAP-01',10,'PROC-IN','车削','internal',NULL,NULL,0,1,'active'),
        ('GAP-01',20,'PROC-EX','热处理','external','PROC-S',NULL,0,0,'active')""")
    route = "10车削20热处理30检验"
    form = success(file_api.post("route-preview", {"mode": "text", "route_raw": route}, "GAP-01"))["data"]
    [row] = file_api.preview_rows("route", [{"business_code": "GAP-01", "route_raw": route}])["data"]["rows"]
    summary = row["route_summary"]
    missing = {"code": "value_missing", "severity": "warning", "sequence": 20, "message": "外协周期未填写。"}
    assert summary["can_confirm_route"] and missing in summary["diagnostics"]
    assert summary["diagnostics"] == form["diagnostics"]
    retained = next(op for op in form["operations"] if op["sequence"] == 20)
    assert retained["issues"] == [{"code": "value_missing", "message": "外协周期未填写。"}]


def test_route_previews_show_every_operation_of_a_repeated_sequence(file_api):
    # 工序号重复的路线不能确认；预检把同号的每道工序都列出来，冲突双方都看得到，原模板工序数不重复计数。
    route = "10: 抛光\n20: 车削\n20: 检验"
    form = success(file_api.post("route-preview", {"mode": "text", "route_raw": route}))["data"]
    [row] = file_api.preview_rows("route", [{"business_code": PART, "route_raw": route}])["data"]["rows"]
    summary = row["route_summary"]
    assert row["result"] == "rejected" and not form["can_confirm_route"] and not summary["can_confirm_route"]
    assert summary["counts"]["operations"] == 3
    assert [(item["sequence"], item["change"], item["before"], item["after"]) for item in summary["differences"]] == [
        (10, "changed", "车削", "抛光"), (20, "changed", "热处理", "车削"), (20, "changed", "热处理", "检验"),
        (30, "removed", "检验", None)]
    shown = [{key: op[key] for key in _SHOWN_OPERATION} for op in form["operations"]]
    assert [item["operation"] for item in summary["differences"]] == shown + [None]
    assert form["baseline"]["operation_count"] == 3
    assert form["changes"] == {"added": [], "removed": [30], "retained": [], "same_sequence_changed": [10, 20, 20]}


_UNREGISTERED = "这个工种还没登记，工艺路线可以先确认；归属要先建档，暂时不能据此排产。"


@pytest.mark.parametrize("name,before,after,issues", [
    ("未登记工种", None, None, [("unknown_op_type", _UNREGISTERED)]),
    ("未登记工种", None, "INSERT INTO OpTypes(op_type_id,name,category) VALUES ('NEW-OP','未登记工种','internal')",
     [("op_type_unbound", "这道工序还没选定工种；同名工种已经登记，请在归属步骤选定，暂时不能据此排产。")]),
    ("喷涂", "INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PAINT','喷涂','external')", None,
     [("supplier_missing", "这道工序的供应商未填写。"), ("value_missing", "外协周期未填写。")]),
], ids=["unregistered", "registered_later", "outsourced_without_supplier"])
def test_route_previews_report_a_retained_operation_missing_its_binding_alike(file_api, name, before, after, issues):
    # 先保存只有 10 一道工序的路线，再追加 20 车削：保留下来的 10 沿用原工序的绑定，它缺的工种或供应商要照样报出来，
    # 表单预检与文件预检的诊断一致，不能只显示“检查通过”。
    if before is not None:
        file_api.execute(before)
    file_api.confirm("route_confirm", {"route": {"mode": "text", "route_raw": "10: " + name}, "discard_group_refs": []},
                     "PROC-002")
    if after is not None:
        file_api.execute(after)
    route = "10: " + name + "\n20: 车削"
    form = success(file_api.post("route-preview", {"mode": "text", "route_raw": route}, "PROC-002"))["data"]
    [row] = file_api.preview_rows("route", [{"business_code": "PROC-002", "route_raw": route}])["data"]["rows"]
    summary = row["route_summary"]
    expected = [{"code": code, "message": message} for code, message in issues]
    retained = next(op for op in form["operations"] if op["sequence"] == 10)
    assert form["changes"]["retained"] == [10] and form["changes"]["added"] == [20]
    assert retained["issues"] == expected
    assert form["diagnostics"] == [{**issue, "severity": "warning", "sequence": 10} for issue in expected]
    assert summary["can_confirm_route"] and summary["diagnostics"] == form["diagnostics"]
    assert summary["counts"] == form["counts"] == {"operations": 2, "recognized": 2 - (retained["op_type_ref"] is None),
                                                   "unknown": int(retained["op_type_ref"] is None)}


def test_hours_file_import_batches_part_changes_and_resets_confirmation_once_per_part(file_api, monkeypatch):
    """OD8：工时导入按零件批量复用已算变更（区分本行工序工时与外协组周期），同一零件只清一次确认章。"""
    from core.services.process import template_hours as template_hours_mod

    file_api.prepare()
    reset_calls = []
    orig_reset = template_hours_mod.reset_part_confirmations_from

    def tracked_reset(conn, part_no, stage):
        reset_calls.append((part_no, stage))
        return orig_reset(conn, part_no, stage)

    preview = file_api.preview_rows(
        "hours",
        [
            {"business_code": PART, "sequence": 10, "setup_hours": 0.75, "unit_hours": 1.25},
            {"business_code": PART, "sequence": 20, "group_total_days": 8.5},
            {"business_code": PART, "sequence": 30, "setup_hours": 0.25, "unit_hours": 0.75},
        ],
    )
    assert preview["data"]["can_confirm"], preview
    with monkeypatch.context() as patch:
        patch.setattr(template_hours_mod, "reset_part_confirmations_from", tracked_reset)
        receipt = success(file_api.file_post("hours", "confirm", file_api.file_body(preview)))
    assert receipt["result"] == "committed"
    assert reset_calls == [(PART, "hours")]
    assert [row["result"] for row in receipt["data"]["rows"]] == ["committed", "committed", "committed"]
    with file_api.database() as conn:
        saved = {
            row[0]: (row[1], row[2], row[3])
            for row in conn.execute(
                "SELECT seq, setup_hours, unit_hours, ext_days FROM PartOperations WHERE part_no=? ORDER BY seq",
                (PART,),
            ).fetchall()
        }
        group_days = conn.execute("SELECT total_days FROM ExternalGroups WHERE group_id='PROC-G'").fetchone()[0]
    assert saved == {10: (0.75, 1.25, None), 20: (0.0, 0.0, 3.25), 30: (0.25, 0.75, None)}
    assert group_days == 8.5


def test_route_file_parses_and_confirms_existing_unparsed_part_with_identical_route_raw(file_api):
    """MIN9：新建零件保存路线文本后 route_parsed='no'；随后文件导入相同 route_raw 时须照常解析并确认路线，而非误判 unchanged。"""
    file_api.execute(
        "INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) "
        "VALUES ('UNPARSED-01','未解析件','10车削20热处理','no')"
    )
    preview = file_api.preview_rows(
        "route",
        [{"business_code": "UNPARSED-01", "label": "未解析件", "route_raw": "10车削20热处理"}],
    )
    assert preview["data"]["can_confirm"], preview
    [row] = preview["data"]["rows"]
    assert row["result"] == "update"
    assert row["requires_confirmation"] is True
    assert row["route_summary"] is not None and row["route_summary"]["can_confirm_route"] is True
    assert [(d["sequence"], d["change"], d["after"]) for d in row["route_summary"]["differences"]] == [
        (10, "added", "车削"),
        (20, "added", "热处理"),
    ]

    receipt = success(file_api.file_post("route", "confirm", file_api.file_body(preview)))
    assert receipt["result"] == "committed"
    assert receipt["data"]["rows"][0]["result"] == "committed"

    detail = file_api.detail("UNPARSED-01")["data"]
    assert detail["workflow"]["route"]["state"] == "confirmed"
    assert [(op["sequence"], op["label"]) for op in detail["operations"]] == [(10, "车削"), (20, "热处理")]
    part_row = next(r for r in file_api.rows("Parts") if r["part_no"] == "UNPARSED-01")
    assert part_row["route_parsed"] == "yes" and part_row["route_confirmed_at"] is not None


def test_hours_file_unchanged_zero_hour_row_does_not_require_zero_confirmation(file_api):
    """R5-MIN18：工时文件里本来就是零工时且本轮未改动（changes 为空）的工序，不再误报 zero_confirmation_required。"""
    file_api.prepare()
    file_api.execute("UPDATE PartOperations SET setup_hours=0, unit_hours=0 WHERE part_no=? AND seq=10", (PART,))
    preview = file_api.preview_rows(
        "hours",
        [
            {"business_code": PART, "sequence": 10, "setup_hours": 0, "unit_hours": 0},
            {"business_code": PART, "sequence": 30, "setup_hours": 0.25, "unit_hours": 0.75},
        ],
    )
    data = preview["data"]
    assert data["can_confirm"] is True, data
    assert data["zero_review_required"] is False, data
    by_seq = {row["sequence"]: row for row in data["rows"]}
    assert by_seq[10]["result"] == "unchanged" and by_seq[10]["requires_confirmation"] is False
    assert by_seq[30]["result"] == "update" and by_seq[30]["requires_confirmation"] is False

    receipt = success(file_api.file_post("hours", "confirm", file_api.file_body(preview)))
    assert receipt["result"] == "committed"
    with file_api.database() as conn:
        saved = conn.execute(
            "SELECT setup_hours, unit_hours FROM PartOperations WHERE part_no=? AND seq=30", (PART,)
        ).fetchone()
    assert tuple(saved) == (0.25, 0.75)


def test_sequence_domain_is_unified_across_form_route_route_file_and_hours_files(file_api):
    """工序号在表单路线（text/rows）、路线文件（新建/存量）与工时文件（CSV/XLSX）统一收口至 1..JS_SAFE_INT_MAX。"""
    from core.shared.strict_parse import JS_SAFE_INT_MAX

    max_seq = JS_SAFE_INT_MAX
    beyond = JS_SAFE_INT_MAX + 1

    # 1. 表单路线 text 与 rows 在 JS_SAFE_INT_MAX 均通过，超出则统一报范围错（不再提示改用文字预检）。
    form_text_ok = success(file_api.post("route-preview", {"mode": "text", "route_raw": f"{max_seq}车削"}))["data"]
    assert form_text_ok["can_confirm_route"] is True
    assert [op["sequence"] for op in form_text_ok["operations"]] == [max_seq]

    form_rows_ok = success(
        file_api.post("route-preview", {"mode": "rows", "rows": [{"seq": max_seq, "op_type_name": "车削"}]})
    )["data"]
    assert form_rows_ok["can_confirm_route"] is True
    assert [op["sequence"] for op in form_rows_ok["operations"]] == [max_seq]

    form_text_bad = success(file_api.post("route-preview", {"mode": "text", "route_raw": f"{beyond}车削"}))["data"]
    assert form_text_bad["can_confirm_route"] is False
    assert form_text_bad["diagnostics"][0]["code"] == "invalid_sequence"

    form_rows_beyond = success(
        file_api.post("route-preview", {"mode": "rows", "rows": [{"seq": beyond, "op_type_name": "车削"}]})
    )["data"]
    assert form_rows_beyond["can_confirm_route"] is False
    assert [item["code"] for item in form_rows_beyond["diagnostics"]] == [
        item["code"] for item in form_text_bad["diagnostics"]
    ]
    assert form_rows_beyond["diagnostics"][0]["code"] == "invalid_sequence"

    form_rows_bad = rejected(
        file_api.post("route-preview", {"mode": "rows", "rows": [{"seq": str(beyond), "op_type_name": "车削"}]}),
        "invalid_input",
        422,
    )
    assert "文字预检" not in form_rows_bad["error"]["message"]

    # 2. 路线文件新建与存量零件均走统一路线准入：JS_SAFE_INT_MAX 可确认落库，超范围工序号或超 256 KiB 路线均在行级拒收。
    bad_route_rows = file_api.preview_rows(
        "route",
        [
            {"business_code": PART, "route_raw": f"{beyond}车削"},
            {"business_code": "SEQ-NEW-BAD", "label": "超界新件", "route_raw": f"{beyond}车削"},
            {"business_code": "SEQ-NEW-HUGE", "label": "超长新件", "route_raw": "10:" + "车" * 90000},
        ],
    )["data"]
    assert bad_route_rows["can_confirm"] is False
    assert [r["result"] for r in bad_route_rows["rows"]] == ["rejected", "rejected", "rejected"]
    assert bad_route_rows["rows"][2]["errors"][0]["field"] == "route_raw"

    ok_route_preview = file_api.preview_rows(
        "route",
        [{"business_code": "SEQ-MAX-PART", "label": "极值件", "route_raw": f"{max_seq}车削"}],
    )
    assert ok_route_preview["data"]["can_confirm"] is True
    assert success(file_api.file_post("route", "confirm", file_api.file_body(ok_route_preview)))["result"] == "committed"
    file_api.confirm(
        "source_confirm",
        {"operations": file_api.source("SEQ-MAX-PART")["operations"], "discard_group_refs": []},
        "SEQ-MAX-PART",
    )

    # 3. 工时文件 CSV 与 XLSX 均统一准入 JS_SAFE_INT_MAX、拒收 JS_SAFE_INT_MAX + 1。
    from io import BytesIO

    import openpyxl

    for fmt in ("csv", "xlsx"):
        ok_bytes = encode_process_file(
            "hours", [{"business_code": "SEQ-MAX-PART", "sequence": max_seq, "unit_hours": 1.5}], fmt
        ).content
        ok_hours = success(file_api.upload("hours", ok_bytes, fmt=fmt))["data"]
        assert ok_hours["can_confirm"] is True and ok_hours["rows"][0]["sequence"] == max_seq

        if fmt == "csv":
            bad_bytes = f"business_code,sequence,unit_hours\r\nSEQ-MAX-PART,{beyond},1.5\r\n".encode("utf-8-sig")
        else:
            wb = openpyxl.Workbook()
            ws = wb.worksheets[0]
            ws.append(["business_code", "sequence", "unit_hours"])
            ws.append(["SEQ-MAX-PART", str(beyond), 1.5])
            buf = BytesIO()
            wb.save(buf)
            bad_bytes = buf.getvalue()
        bad_hours = success(file_api.upload("hours", bad_bytes, fmt=fmt))["data"]
        assert bad_hours["can_confirm"] is False
        assert bad_hours["rows"][0]["errors"] == [
            {"row": 2, "field": "sequence", "code": "invalid_input", "message": f"工序必须在 1 到 {max_seq} 之间。"}
        ]


def test_process_route_csv_roundtrips_valid_long_route_above_128kib_and_preserves_type_contract(file_api):
    """R1-MIN-6 & R2-MIN-1：16 MiB CSV 单格上限、近 256 KiB（1,750 道工序、261,392 UTF-8 字节）合法路线导出与原件回导零 route_too_large；表单非字符串路线保 ValidationError(field='route_raw')。"""
    import csv

    from core.errors import ValidationError
    from core.models.process_route_text import MAX_ROUTE_TEXT_BYTES, export_route_text, serialize_route_rows
    from core.models.workbench_process_actions import normalize_process_part_create
    from core.models.workbench_table_descriptor import DEFAULT_IMPORT_BYTE_LIMIT
    from core.services.workbench.process.file_codec import decode_process_file

    assert csv.field_size_limit() >= DEFAULT_IMPORT_BYTE_LIMIT == 16 * 1024 * 1024

    with pytest.raises(ValidationError) as type_exc:
        normalize_process_part_create({"business_code": "P-TYPE", "label": "名称", "route_raw": 123, "remark": None})
    assert type_exc.value.field == "route_raw"

    long_route = "\n".join(f"{seq}: 车削-" + "A" * 80 for seq in range(1, 1801))
    assert len(long_route) > 131_072
    assert len(long_route.encode("utf-8")) <= MAX_ROUTE_TEXT_BYTES

    seed_csv = encode_process_file(
        "route",
        [{"business_code": "LONG-CSV-01", "label": "长路线件", "route_raw": long_route, "remark": ""}],
        "csv",
    ).content
    preview = success(file_api.upload("route", seed_csv, fmt="csv"))
    assert preview["data"]["can_confirm"] is True
    assert success(file_api.file_post("route", "confirm", file_api.file_body(preview)))["result"] == "committed"

    part_ref = file_api.ref(code="LONG-CSV-01")
    _, export_prev, download = file_api.export("route", selection="explicit", refs=[part_ref])
    assert export_prev["data"]["row_count"] == 1
    decoded, _ = decode_process_file("route", download.data, "csv")
    assert len(decoded) == 1 and len(decoded[0]["values"]["route_raw"]) > 131_072

    roundtrip = success(file_api.upload("route", download.data, fmt="csv"))["data"]
    assert roundtrip["can_confirm"] is True
    assert [row["result"] for row in roundtrip["rows"]] == ["unchanged"]

    # R2-MIN-1：1,750 道工序、261,392 UTF-8 字节路线（可读格式 266,640 字节 > 256 KiB）HTTP 预检确认 -> 导出 -> 原导出 CSV 回导全绿。
    near_cap_ops = [(seq, "车削-" + "A" * 137) for seq in range(1, 1751)]
    with file_api.database() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO OpTypes(op_type_id, name, category) VALUES (?, ?, 'internal')",
            [(f"OT-CAP-{seq}", name) for seq, name in near_cap_ops],
        )
        conn.commit()
    near_cap_route = "\n".join(f"{seq}:{name}" for seq, name in near_cap_ops)
    assert len(near_cap_route.encode("utf-8")) == 261_392
    assert len(serialize_route_rows(near_cap_ops).encode("utf-8")) == 266_640 > MAX_ROUTE_TEXT_BYTES

    near_cap_csv = encode_process_file(
        "route",
        [{"business_code": "NEAR-256K-01", "label": "近上限路线件", "route_raw": near_cap_route, "remark": ""}],
        "csv",
    ).content
    near_preview = success(file_api.upload("route", near_cap_csv, fmt="csv"))
    assert near_preview["data"]["can_confirm"] is True
    assert success(file_api.file_post("route", "confirm", file_api.file_body(near_preview)))["result"] == "committed"

    near_ref = file_api.ref(code="NEAR-256K-01")
    _, near_export_prev, near_download = file_api.export("route", selection="explicit", refs=[near_ref])
    assert near_export_prev["data"]["row_count"] == 1
    near_decoded, _ = decode_process_file("route", near_download.data, "csv")
    assert len(near_decoded) == 1
    assert len(near_decoded[0]["values"]["route_raw"].encode("utf-8")) == 261_392 <= MAX_ROUTE_TEXT_BYTES

    near_roundtrip = success(file_api.upload("route", near_download.data, fmt="csv"))["data"]
    assert near_roundtrip["can_confirm"] is True
    assert near_roundtrip["rows"][0]["errors"] == []
    assert [row["result"] for row in near_roundtrip["rows"]] == ["unchanged"]

    # 极端紧凑旧格式（无冒号分号时加 ASCII 分隔也超 256 KiB）回退沿用已准入的 route_raw。
    ultra_compact_ops = [{"seq": seq, "op_type_name": "车" * 48} for seq in range(1, 1775)]
    ultra_raw = "".join(f"{row['seq']}{row['op_type_name']}" for row in ultra_compact_ops)
    assert len(ultra_raw.encode("utf-8")) <= MAX_ROUTE_TEXT_BYTES
    assert (
        export_route_text(ultra_compact_ops, {"route_parsed": "yes", "route_raw": ultra_raw})
        == ultra_raw
    )


def test_process_references_by_ids_uses_active_entity_unique_index_after_analyze(file_api, monkeypatch):
    """R2-MIN-3 & R2-OD-11/13：ANALYZE 后 references_by_ids 走 idx_workbench_refs_active_key 唯一索引点查；无 CR 工作表零临时流复制；单零件工时拒绝异图号。"""
    import openpyxl

    from core.services.workbench.facts import process_file_xml
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

    with file_api.database() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO OpTypes(op_type_id, name, category) VALUES (?, ?, 'internal')",
            [(f"OT-IDX-{idx:03d}", f"索引工种-{idx:03d}") for idx in range(100)],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO Suppliers(supplier_id, name, default_days, status) VALUES (?, ?, 2.0, 'active')",
            [(f"SUP-IDX-{idx:03d}", f"索引供应商-{idx:03d}") for idx in range(100)],
        )
        conn.execute("ANALYZE")
        conn.commit()

        repo = WorkbenchProcessQueryRepository(conn)
        traced_sql = []
        conn.set_trace_callback(traced_sql.append)
        try:
            references, identities = repo.references_by_ids(
                {"OT-IDX-001", "OT-IDX-050"},
                {"SUP-IDX-002", "SUP-IDX-099"},
            )
        finally:
            conn.set_trace_callback(None)
        assert {row["op_type_id"] for row in references["OpTypes"]} == {"OT-IDX-001", "OT-IDX-050"}
        assert {row["supplier_id"] for row in references["Suppliers"]} == {"SUP-IDX-002", "SUP-IDX-099"}
        assert {(row["kind"], row["entity_key"], row["active"]) for row in identities} == {
            ("op_type", "OT-IDX-001", 1),
            ("op_type", "OT-IDX-050", 1),
            ("supplier", "SUP-IDX-002", 1),
            ("supplier", "SUP-IDX-099", 1),
        }

        identity_sql = next(sql for sql in traced_sql if "WITH requested" in sql)
        plan_steps = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + identity_sql)]
        assert any(
            "USING INDEX idx_workbench_refs_active_key (kind=? AND entity_key=?)" in step
            and "SEARCH" in step
            for step in plan_steps
        ), plan_steps
        assert not any("SCAN" in step and "WorkbenchEntityRefs" in step for step in plan_steps), plan_steps
        assert not any("idx_workbench_refs_kind" in step for step in plan_steps), plan_steps
        assert not any("USE TEMP B-TREE" in step for step in plan_steps), plan_steps

    # R2-OD-11：单零件工时导入遇到异图号报“这一行不属于当前零件”。
    target_ref = file_api.ref()
    foreign_hours = encode_process_file(
        "hours", [{"business_code": "OTHER-PART", "sequence": 10, "unit_hours": 1.0}], "csv"
    ).content
    foreign_preview = success(file_api.upload("hours", foreign_hours, fmt="csv", target=target_ref))["data"]
    assert foreign_preview["can_confirm"] is False
    assert foreign_preview["rows"][0]["errors"] == [
        {"row": 2, "field": "business_code", "code": "invalid_input", "message": "这一行不属于当前零件。请只导入当前零件的工序。"}
    ]

    # R3-OD-5：端到端验证工艺 XLSX 往返回读保真 \r 与 \r\n（兼容有/无 lxml）；裸 \r 分支直接用真实 XML 字节覆盖。
    from core.services.workbench.process.file_codec import decode_process_file

    cr_route = "10: 车削\r\n20: 铣削"
    cr_remark = "甲\r\n乙\r丙"
    cr_xlsx = encode_process_file(
        "route",
        [{"business_code": "CR-XLSX-01", "label": "回车件", "route_raw": cr_route, "remark": cr_remark}],
        "xlsx",
    ).content
    decoded_cr, _ = decode_process_file("route", cr_xlsx, "xlsx")
    assert len(decoded_cr) == 1 and decoded_cr[0]["errors"] == []
    assert decoded_cr[0]["values"]["route_raw"] == cr_route
    assert decoded_cr[0]["values"]["remark"] == cr_remark

    real_spool = process_file_xml.SpooledTemporaryFile
    spool_calls = []

    def tracked_spool(*args, **kwargs):
        spool_calls.append(1)
        return real_spool(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(process_file_xml, "SpooledTemporaryFile", tracked_spool)
        wb_plain = openpyxl.Workbook(write_only=True)
        try:
            ws_plain = wb_plain.create_sheet("plain")
            ws_plain.append(["A1", "无回车普通文本\n换行"])
            process_file_xml.preserve_carriage_returns(ws_plain)
            assert spool_calls == []
        finally:
            wb_plain.close()

        wb_cr = openpyxl.Workbook(write_only=True)
        try:
            ws_cr = wb_cr.create_sheet("cr")
            ws_cr.append(["A1", "占位"])
            ws_cr.close()
            raw_sheet_xml = (
                b'<?xml version="1.0" encoding="utf-8"?>'
                b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                b'<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>\xe7\x94\xb2\r\n\xe4\xb9\x99\r\xe4\xb8\x99</t></is></c></row></sheetData>'
                b"</worksheet>"
            )
            with open(ws_cr._writer.out, "wb") as raw_out:
                raw_out.write(raw_sheet_xml)
            patch.setattr(ws_cr, "close", lambda: None)
            process_file_xml.preserve_carriage_returns(ws_cr)
            assert len(spool_calls) == 1
            with open(ws_cr._writer.out, "rb") as raw_xml:
                rewritten = raw_xml.read()
                assert b"\r" not in rewritten
                assert b"\xe7\x94\xb2&#13;\n\xe4\xb9\x99&#13;\xe4\xb8\x99" in rewritten
        finally:
            wb_cr.close()


