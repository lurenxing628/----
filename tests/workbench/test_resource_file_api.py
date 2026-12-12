"""Actual Flask registration, frozen scope, no-write previews and receipt replay."""

import csv
import json
import re
from contextlib import contextmanager
from io import BytesIO, StringIO

import pytest
from flask import Blueprint

from tests.workbench.material_actions_api_support import database, expire_contexts, snapshot, without_startup_logs
from tests.workbench.resource_entity_support import WRITE_NOW, identity_for
from tests.workbench.resource_file_support import exported, file_bytes

BASE = "/api/workbench/v1"


def registered(app):
    from web.routes.workbench.resource_actions import register_resource_action_routes
    if not any(rule.rule == BASE + "/imports/<kind>/preview" for rule in app.url_map.iter_rules()):
        bp = Blueprint("resource_actions_test", __name__)
        register_resource_action_routes(bp)
        app.register_blueprint(bp)
    return app.test_client()


@pytest.fixture
def client(db_env):
    from app import create_app
    return registered(create_app())


def upload(client, kind, rows, *, category=None, fmt="csv", headers=None, extra=None):
    from core.models.workbench_resource_file import column_label

    # 用例按列键描述文件；文件里写导出、模板用的中文列名（导入只认中文列名）。
    keys = headers or (("business_code", "label", "category") if kind == "op_type" else ("business_code", "label", "status"))
    labels = tuple(column_label(kind, key) for key in keys)
    fields = {"file": (BytesIO(file_bytes(rows, fmt, labels)), "input." + fmt), "format": fmt, "mode": "upsert"}
    if category is not None:
        fields["category"] = category
    fields.update(extra or {})
    return client.post(BASE + "/imports/" + kind + "/preview", data=fields, content_type="multipart/form-data")


def command(client, kind, preview, *, key="resource-api-request-00001", operation="import", extra=None):
    body = {"request_key": key, "write_token": preview["write_context"]["write_token"], "input": {"preview_ref": preview["preview_ref"]}}
    body.update(extra or {})
    path = "/imports/" + kind + "/confirm" if operation == "import" else "/entities/" + kind + "/bulk-confirm"
    return client.post(BASE + path, json=body)


CATEGORY_LABELS = {"internal": "自制", "external": "外协"}


def new_preview(client, kind, category=None):
    # 导入文件只认导出写出的中文；范围参数 category 仍是接口代号。
    headers = ["business_code", "label", "category" if kind == "op_type" else "status"]
    cell = CATEGORY_LABELS[category] if category else "可用"
    rows = [["R1", "Resource 1", cell], ["R2", "Resource 2", cell]]
    if kind == "supplier":
        headers.append("default_days")
        rows = [row + [2.5] for row in rows]
    response = upload(client, kind, rows, category=category, headers=headers)
    assert response.status_code == 200, response.get_data(as_text=True)
    result = response.get_json()
    # 导入预览只交回本次的写上下文，不发读快照令牌：确认凭 write_token 与 preview_ref。
    assert result["meta"]["snapshot_ref"] is None and result["data"]["can_confirm"]
    return result["data"]


@pytest.mark.parametrize('kind,category', [('op_type', 'external')])
def test_real_registration_public_preview_and_committed_restart_replay(client, kind, category):
    before = snapshot(client)
    preview = new_preview(client, kind, category)
    assert preview["write_context"]["write_token"] == preview["preview_ref"]
    assert preview["write_context"]["expires_at"] == preview["expires_at"]
    assert snapshot(client) == before
    assert preview["operation"] == kind + ".import"
    assert "scope" not in preview
    if category:
        assert preview["category"] == category
    row = preview["rows"][0]
    assert set(row) == {"row", "business_code", "entity_ref", "action", "result", "before", "after", "changes", "errors", "notes", "requires_confirmation", "reference_count", "reference_fields"}
    assert set(row["after"]) <= {item["key"] for item in preview["columns"]}
    assert "entity_key" not in json.dumps(preview) and "revision" not in json.dumps(preview)
    first = command(client, kind, preview)
    assert first.status_code == 200, first.get_data(as_text=True)
    with database(client) as conn:
        conn.executemany("UPDATE OpTypes SET remark=? WHERE op_type_id=?", [("", "R1"), ("keep", "R2")])
        conn.commit()
        content = exported(conn, kind, "csv", category=category).content
    response = client.post(BASE + "/imports/" + kind + "/preview", data={
        "file": (BytesIO(content), "input.csv"), "format": "csv", "mode": "upsert", "category": category},
        content_type="multipart/form-data")
    assert response.status_code == 200, response.get_data(as_text=True)
    roundtrip = response.get_json()["data"]
    assert all(row["errors"] == [] and row["result"] == "unchanged" for row in roundtrip["rows"])
    response = upload(client, kind, [("R2", "'")], category=category, headers=("business_code", "remark"))
    assert response.status_code == 200, response.get_data(as_text=True)
    row = response.get_json()["data"]["rows"][0]
    assert row["errors"] == [] and row["changes"] == {} and row["result"] == "unchanged"
    assert row["after"]["remark"] == "keep"
    expire_contexts(client)
    replay = command(client, kind, preview)
    assert replay.get_json() == {**first.get_json(), "replayed": True}
    from app import create_app
    restarted = registered(create_app())
    before = without_startup_logs(snapshot(restarted))
    replay = command(restarted, kind, preview)
    assert replay.get_json() == {**first.get_json(), "replayed": True}
    assert without_startup_logs(snapshot(restarted)) == before


@pytest.mark.parametrize("kind", ("op_type", "machine", "operator", "supplier"))
def test_resource_import_rejects_english_column_names(client, kind):
    # 导入只认导出、模板写出的中文列名；英文列键不再作为别名被接受。
    english = ("business_code", "label", "category" if kind == "op_type" else "status")
    fields = {"file": (BytesIO(file_bytes([("R9", "Resource 9", "外协" if kind == "op_type" else "可用")], "csv", english)),
                       "input.csv"), "format": "csv", "mode": "upsert", **({"category": "external"} if kind == "op_type" else {})}
    before = snapshot(client)
    response = client.post(BASE + "/imports/" + kind + "/preview", data=fields, content_type="multipart/form-data")
    assert response.status_code == 422, response.get_json()
    error = response.get_json()["error"]
    assert error["code"] == "invalid_input" and error["fields"][0]["path"] == "headers"
    assert snapshot(client) == before


def test_resource_csv_saved_in_gb18030_imports_and_unreadable_bytes_stay_rejected(client):
    """中文版 Excel 另存的普通 CSV 是 GB18030（GBK）编码：先按 UTF-8 读，读不出再严格按 GB18030 读；
    两种都读不出的字节照旧整份拒收，提示里不再要求“UTF-8”。"""
    def preview(content):
        return client.post(BASE + "/imports/machine/preview", data={
            "file": (BytesIO(content), "input.csv"), "format": "csv", "mode": "upsert"}, content_type="multipart/form-data")

    response = preview("编号,名称,状态\r\nGB-M1,车床一号,可用\r\n".encode("gb18030"))
    assert response.status_code == 200, response.get_data(as_text=True)
    rows = response.get_json()["data"]["rows"]
    assert [(row["business_code"], row["result"], row["after"]["label"], row["errors"]) for row in rows] == [
        ("GB-M1", "new", "车床一号", [])]
    before = snapshot(client)
    rejected = preview("编号,名称,状态\r\nGB-M2,".encode("gb18030") + b"\xff\r\n")
    assert rejected.status_code == 422, rejected.get_data(as_text=True)
    error = rejected.get_json()["error"]
    assert error["code"] == "invalid_input" and error["fields"][0]["path"] == "file"
    assert "UTF-8" not in error["message"]
    assert snapshot(client) == before


@pytest.mark.parametrize("kind,category,extra", (("machine", None, {"format": "txt"}), ("machine", None, {"mode": "replace"}),
                                                  ("op_type", "both", {})))
def test_resource_upload_admission_rejects_before_reading_the_file(client, kind, category, extra):
    before = snapshot(client)
    response = upload(client, kind, [("R1", "Resource 1", "自制" if kind == "op_type" else "可用")], category=category, extra=extra)
    error = response.get_json()["error"]
    assert (response.status_code, error["code"], error["fields"]) == (400, "invalid_input", [])
    assert snapshot(client) == before


@pytest.mark.parametrize("fmt", ("csv", "xlsx"))
def test_export_file_is_written_after_the_read_snapshot_is_released(client, monkeypatch, fmt):
    """整份导出行在读快照里读完；生成文件时读事务已结束，不挡别人提交写入。资源、物料两条下载路由同一做法。"""
    from flask import g

    from core.services.workbench.material import files as material_files
    from core.services.workbench.resource import files as resource_files
    from tests.workbench.material_actions_api_support import export_preview, register_actions, seed
    from web.routes.workbench import material_actions_export, resource_file_exports

    register_actions(client.application)
    assert command(client, "machine", new_preview(client, "machine")).status_code == 200
    seed(client)
    seen = []

    def spy(module, name, kind):
        original = getattr(module, name)

        def wrapped(*args, **kwargs):
            seen.append((kind, g.db.in_transaction))
            return original(*args, **kwargs)
        monkeypatch.setattr(module, name, wrapped)

    spy(resource_files.WorkbenchResourceFileService, "export_rows", "read")
    spy(resource_file_exports, "write_resource_file", "write")
    spy(material_files.WorkbenchMaterialFileService, "export_rows", "read")
    spy(material_actions_export, "write_material_file", "write")
    listed = client.get(BASE + "/entities/machine", query_string={"size": 200})
    assert listed.status_code == 200, listed.get_data(as_text=True)
    approved = client.post(BASE + "/exports/machine/preview", json={
        "selection": "all", "scope": {}, "page_size": 200, "snapshot_ref": listed.get_json()["meta"]["snapshot_ref"]}).get_json()
    result = client.get(BASE + "/exports/machine", query_string={"export_ref": approved["data"]["export_ref"], "format": fmt})
    assert result.status_code == 200, result.get_json()
    assert int(result.headers["X-Workbench-Row-Count"]) == approved["data"]["row_count"] > 0
    assert seen == [("read", True), ("write", False)]
    seen.clear()
    approved = export_preview(client, "all")
    result = client.get(BASE + "/exports/material", query_string={"export_ref": approved["data"]["export_ref"], "format": fmt})
    assert result.status_code == 200, result.get_json()
    assert seen == [("read", True), ("write", False)]


def test_resource_and_material_downloads_compare_live_facts_with_the_preview_snapshot(client):
    """下载只核实时事实：预检后资料变了，凭原导出凭据下载返 409，不按新资料出文件。资源、物料两条下载路由同一做法。"""
    from tests.workbench.material_actions_api_support import download, export_preview, register_actions, seed

    register_actions(client.application)
    assert command(client, "machine", new_preview(client, "machine")).status_code == 200
    seed(client)
    listed = client.get(BASE + "/entities/machine", query_string={"size": 200})
    assert listed.status_code == 200, listed.get_data(as_text=True)
    machines = client.post(BASE + "/exports/machine/preview", json={
        "selection": "all", "scope": {}, "page_size": 200, "snapshot_ref": listed.get_json()["meta"]["snapshot_ref"]})
    assert machines.status_code == 200, machines.get_data(as_text=True)
    materials = export_preview(client, "all")
    with database(client) as conn:
        conn.execute("UPDATE Machines SET name='改过的设备' WHERE machine_id='R1'")
        conn.execute("UPDATE Materials SET name='改过的物料' WHERE material_id='MAT00001'")
        conn.commit()
    stale = (client.get(BASE + "/exports/machine",
                        query_string={"export_ref": machines.get_json()["data"]["export_ref"], "format": "csv"}),
             download(client, materials, "csv"))
    for response in stale:
        assert response.status_code == 409 and response.get_json()["error"]["code"] == "snapshot_stale", response.get_data(as_text=True)


@pytest.mark.parametrize("selection", ("all", "filtered", "selected"))
def test_resource_export_shares_captured_facts_for_preview_and_csv(client, monkeypatch, selection):
    from core.services.workbench.resource.queries import WorkbenchResourceQueryService

    with database(client) as conn:
        conn.executemany("INSERT INTO OpTypes(op_type_id,name,category) VALUES (?,?,'internal')",
                         [("EXPORT-T1", "Turning"), ("EXPORT-T2", "Milling")])
        conn.executemany("INSERT INTO Machines(machine_id,name,status) VALUES (?,?,'active')",
                         [("EXPORT-M1", "Lathe"), ("EXPORT-M2", "Second")])
        conn.executemany("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,?)",
                         [("EXPORT-M1", "EXPORT-T1"), ("EXPORT-M2", "EXPORT-T1"), ("EXPORT-M1", "EXPORT-T2")])
        conn.execute("INSERT INTO WorkbenchMachineGroups(group_id,name) VALUES ('EXPORT-G1','Group')")
        conn.execute("INSERT INTO WorkbenchMachineGroupMembers(machine_id,group_id) VALUES ('EXPORT-M1','EXPORT-G1')")
        conn.commit()
    scope = {"query": "EXPORT-M1"}
    listed = client.get(BASE + "/entities/machine", query_string={**scope, "size": 200})
    assert listed.status_code == 200, listed.get_json()
    body = {"selection": selection, "scope": scope, "page_size": 200,
            "snapshot_ref": listed.get_json()["meta"]["snapshot_ref"]}
    if selection == "selected":
        body["refs"] = [listed.get_json()["data"]["entities"][0]["ref"]]
    queries = []
    read_snapshot = WorkbenchResourceQueryService.read_snapshot

    @contextmanager
    def observed(reader, *args, **kwargs):
        reader.conn.set_trace_callback(queries.append)
        try:
            with read_snapshot(reader, *args, **kwargs) as fingerprint:
                yield fingerprint
        finally:
            reader.conn.set_trace_callback(None)

    consumed_tables = ("Machines", "MachineOpTypes", "WorkbenchMachineGroupMembers", "OperatorMachine")
    unconsumed_tables = ("OpTypes", "WorkbenchMachineGroups")

    def select_star_counts(tables):
        return {table: sum(bool(re.match(r"\s*SELECT\s+\*\s+FROM\s+" + table + r"\b", sql, re.IGNORECASE))
                           for sql in queries) for table in tables}

    def assert_no_unconsumed_target_reads():
        assert not any(
            re.search(r"\b(?:" + "|".join(unconsumed_tables) + r")\b", sql, re.IGNORECASE)
            for sql in queries
        ), queries

    monkeypatch.setattr(WorkbenchResourceQueryService, "read_snapshot", observed)
    approved = client.post(BASE + "/exports/machine/preview", json=body)
    assert approved.status_code == 200, approved.get_json()
    assert select_star_counts(consumed_tables) == dict.fromkeys(consumed_tables, 0), queries
    assert_no_unconsumed_target_reads()
    if selection == "selected":
        assert sum("FROM WorkbenchEntityRefs" in sql for sql in queries) == 1, queries
    else:
        assert sum("FROM Machines" in sql for sql in queries) == 1, queries
    queries.clear()
    result = client.get(BASE + "/exports/machine", query_string={
        "export_ref": approved.get_json()["data"]["export_ref"], "format": "csv"})
    assert result.status_code == 200, result.get_json()
    assert select_star_counts(consumed_tables) == dict.fromkeys(consumed_tables, 1), queries
    assert_no_unconsumed_target_reads()
    assert sum("WorkbenchEntityRefs" in sql for sql in queries) == 1, queries
    assert not any("WHERE active=1 AND kind=?" in sql for sql in queries), queries
    rows = list(csv.reader(StringIO(result.data.decode("utf-8-sig"))))
    headers = rows[0]
    assert not any("ref" in field for field in headers)
    data = [dict(zip(headers, (value[1:] if value.startswith("'") else value for value in row))) for row in rows[1:]]
    expected = ["EXPORT-M1", "EXPORT-M2"] if selection == "all" else ["EXPORT-M1"]
    assert [row["编号"] for row in data] == expected
    assert int(result.headers["X-Workbench-Row-Count"]) == approved.get_json()["data"]["row_count"] == len(expected)
    assert "自制工种编号" not in headers
    assert {key: data[0][key] for key in ("名称", "设备组编号", "可做工种编号")} == {
        "名称": "Lathe", "设备组编号": "EXPORT-G1", "可做工种编号": "EXPORT-T1、EXPORT-T2"}


@pytest.mark.parametrize(
    "sort,direction,expected_codes",
    (
        ("label", "asc", ["EXPORT-M2", "EXPORT-M1"]),
        ("business_code", "desc", ["EXPORT-M2", "EXPORT-M1"]),
    ),
)
def test_filtered_export_without_column_filters_preserves_toolbar_sort_order(client, sort, direction, expected_codes):
    with database(client) as conn:
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXPORT-T1','Turning','internal')")
        conn.executemany(
            "INSERT INTO Machines(machine_id,name,status) VALUES (?,?,'active')",
            [("EXPORT-M1", "Zulu Lathe"), ("EXPORT-M2", "Alpha Mill")],
        )
        conn.executemany("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'EXPORT-T1')",
                         [("EXPORT-M1",), ("EXPORT-M2",)])
        conn.commit()
    scope = {"sort": sort, "direction": direction}
    listed = client.get(BASE + "/entities/machine", query_string={**scope, "size": 200})
    assert listed.status_code == 200, listed.get_json()
    listed_codes = [item["business_code"] for item in listed.get_json()["data"]["entities"]]
    assert listed_codes == expected_codes
    approved = client.post(
        BASE + "/exports/machine/preview",
        json={
            "selection": "filtered",
            "scope": scope,
            "page_size": 200,
            "snapshot_ref": listed.get_json()["meta"]["snapshot_ref"],
        },
    )
    assert approved.status_code == 200, approved.get_json()
    result = client.get(
        BASE + "/exports/machine",
        query_string={"export_ref": approved.get_json()["data"]["export_ref"], "format": "csv"},
    )
    assert result.status_code == 200, result.get_json()
    rows = list(csv.reader(StringIO(result.data.decode("utf-8-sig"))))
    headers = rows[0]
    exported_codes = [
        dict(zip(headers, (value[1:] if value.startswith("'") else value for value in row)))["编号"]
        for row in rows[1:]
    ]
    assert exported_codes == expected_codes


def test_operator_export_reference_columns_read_like_the_preview_page_and_reimport_unchanged(client):
    """只读参考列按导入预检页面同一格写：明细逐条逐项写“项目：值”（创建时间换算成工厂本地时间），技能级别、是否主要、
    停用原因、是否写中文，空明细写“未选”，没有值写“未填写”；只读文本不做回导编码（前导反斜线不加倍），CSV 非空文本格加撇，
    XLSX 非空文本格是文本格。人员技能按三态导出：未声明写真正空格子（CSV 为空串、XLSX 为 None），明确无技能写“清除”，
    有技能写编号列表；CSV、XLSX 原样导回均判未改；将未声明人员清空“技能已声明”并填“清除”，才是明确声明没有技能。"""
    import openpyxl

    with database(client) as conn:
        conn.executemany("INSERT INTO OpTypes(op_type_id,name,category) VALUES (?,?,'internal')",
                         [("OT-RA", "车削"), ("OT-RB", "铣削")])
        conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('MC-RF','车床','active')")
        conn.executemany("INSERT INTO Operators(operator_id,name,status,remark) VALUES (?,?,?,?)", [
            ("OP-RF-1", "张三", "active", None), ("OP-RF-2", "李四", "inactive", "=1+1"),
            ("OP-RF-3", "王五", "active", "\\现场备注")])
        conn.executemany("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared,inactive_reason) VALUES (?,?,?)",
                         [("OP-RF-1", 0, None), ("OP-RF-2", 1, "leave")])
        # 工种技能只由人员技能列表写入（只交人员号、工种号），级别与主次取表默认“普通 / 否”；“熟练 / 是”只能在设备授权里选。
        conn.executemany("INSERT INTO OperatorSkill(operator_id,op_type_id,created_at) VALUES ('OP-RF-3',?,?)",
                         [("OT-RA", "2026-09-13 00:30:00"), ("OT-RB", "2026-09-13 01:00:00")])
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,skill_level,is_primary,created_at) "
                     "VALUES ('OP-RF-3','MC-RF','expert','yes','2026-09-13 02:00:00')")
        conn.commit()
    listed = client.get(BASE + "/entities/operator", query_string={"size": 200})
    assert listed.status_code == 200, listed.get_data(as_text=True)
    approved = client.post(BASE + "/exports/operator/preview", json={
        "selection": "all", "scope": {}, "page_size": 200, "snapshot_ref": listed.get_json()["meta"]["snapshot_ref"]})
    assert approved.status_code == 200, approved.get_data(as_text=True)
    files = {}
    for fmt in ("csv", "xlsx"):
        result = client.get(BASE + "/exports/operator",
                            query_string={"export_ref": approved.get_json()["data"]["export_ref"], "format": fmt})
        assert result.status_code == 200, result.get_data(as_text=True)
        files[fmt] = result.data
    raw_csv = list(csv.reader(StringIO(files["csv"].decode("utf-8-sig"))))
    headers = raw_csv[0]
    skill_col = headers.index("技能工种编号")
    book = openpyxl.load_workbook(BytesIO(files["xlsx"]))
    sheet = book.worksheets[0]
    assert [cell.value for cell in sheet[1]] == headers
    # 未声明人员 OP-RF-1 的“技能工种编号”是真正空格子（不加撇、不为 \N）；其余每个格子均带防公式前缀 / 文本类型。
    assert all(
        value == "" if row[0] == "'OP-RF-1" and idx == skill_col else value.startswith("'")
        for row in raw_csv[1:]
        for idx, value in enumerate(row)
    )
    assert all(
        cell.value is None if row[0].value == "OP-RF-1" and idx == skill_col else cell.data_type == "s"
        for row in sheet.iter_rows(min_row=2)
        for idx, cell in enumerate(row)
    )
    read_back = {
        "csv": {row[0][1:]: dict(zip(headers, (value[1:] if value.startswith("'") else value for value in row))) for row in raw_csv[1:]},
        "xlsx": {row[0].value: dict(zip(headers, (cell.value for cell in row))) for row in sheet.iter_rows(min_row=2)},
    }
    book.close()
    # “备注”是可写列，按回导编码写：空写 \N，反斜杠开头的再转义一次；只读参考列照页面写法，空写“未填写”。
    reference = ("技能工种编号", "备注", "停用原因（只读）", "原班组编号（只读）", "技能已声明（只读）",
                 "原技能明细（只读）", "原设备授权（只读）")
    expected_common = {
        "OP-RF-2": ("清除", "=1+1", "请假", "未填写", "是", "未选", "未选"),
        "OP-RF-3": ("OT-RA、OT-RB", "\\\\现场备注", "未填写", "未填写", "是",
                    "工种编号：OT-RA · 技能级别：普通 · 是否主要：否 · 创建时间：2026-09-13 08:30:00；"
                    "工种编号：OT-RB · 技能级别：普通 · 是否主要：否 · 创建时间：2026-09-13 09:00:00",
                    "设备编号：MC-RF · 工号：OP-RF-3 · 技能级别：熟练 · 是否主要：是 · 创建时间：2026-09-13 10:00:00"),
    }
    expected_by_fmt = {
        "csv": {"OP-RF-1": ("", "\\N", "未填写", "未填写", "否", "未选", "未选"), **expected_common},
        "xlsx": {"OP-RF-1": (None, "\\N", "未填写", "未填写", "否", "未选", "未选"), **expected_common},
    }
    for fmt, rows in read_back.items():
        assert {code: tuple(row[key] for key in reference) for code, row in rows.items()} == expected_by_fmt[fmt], fmt
        assert not any(value == r"\N" for row in rows.values() for key, value in row.items() if "只读" in key), fmt

    def preview(content, fmt):
        response = client.post(BASE + "/imports/operator/preview", data={
            "file": (BytesIO(content), "input." + fmt), "format": fmt, "mode": "upsert"}, content_type="multipart/form-data")
        assert response.status_code == 200, response.get_data(as_text=True)
        return {row["business_code"]: (row["result"], row["errors"], row["changes"]) for row in response.get_json()["data"]["rows"]}

    unchanged = dict.fromkeys(expected_by_fmt["csv"], ("unchanged", [], {}))
    declared = dict(unchanged, **{"OP-RF-1": ("update", [], {"skills_declared": {"before": False, "after": True}})})
    column = headers.index("技能已声明（只读）")
    assert preview(files["csv"], "csv") == unchanged
    # 将未声明人员的只读占位清空并把技能列填成“清除”→ 明确声明没有任何技能。
    def _patch_csv_row(row):
        if row[0] != "'OP-RF-1":
            return row
        updated = list(row)
        updated[skill_col] = "'清除"
        updated[column] = ""
        return updated

    blanked = StringIO(newline="")
    csv.writer(blanked).writerows([_patch_csv_row(row) for row in raw_csv])
    assert preview(blanked.getvalue().encode("utf-8-sig"), "csv") == declared
    assert preview(files["xlsx"], "xlsx") == unchanged
    book = openpyxl.load_workbook(BytesIO(files["xlsx"]))
    sheet = book.worksheets[0]
    target_row = next(row for row in sheet.iter_rows(min_row=2) if row[0].value == "OP-RF-1")
    target_row[skill_col].value = "清除"
    target_row[column].value = None
    blanked_xlsx = BytesIO()
    book.save(blanked_xlsx)
    book.close()
    assert preview(blanked_xlsx.getvalue(), "xlsx") == declared


@pytest.mark.parametrize("kind", ("machine", "operator", "supplier"))
def test_resource_status_instructions_match_new_and_existing_row_rules(client, kind):
    from core.models.workbench_resource_file import REQUIRED, table_descriptor

    status = next(column for column in table_descriptor(kind)["columns"] if column["key"] == "status")
    assert REQUIRED[kind] == ("business_code",) and status["required"] is False
    assert status["value_hint"] == "只填固定状态值；新增时必须填，已有的留空保持原样"
    assert status["error_hint"] == "新增时留空，或填了固定状态值以外的文字"
    missing = upload(client, kind, [("T20-NEW", "New resource", "")])
    assert missing.status_code == 200, missing.get_json()
    rejected = missing.get_json()["data"]
    assert rejected["can_confirm"] is False
    assert any(error["field"] == "status" and "新增" in error["message"] for error in rejected["rows"][0]["errors"])
    assert command(client, kind, new_preview(client, kind)).status_code == 200
    unchanged_status = upload(client, kind, [("R1", "Renamed resource", "")])
    assert unchanged_status.status_code == 200, unchanged_status.get_json()
    row = unchanged_status.get_json()["data"]["rows"][0]
    assert row["errors"] == [] and row["before"]["status"] == row["after"]["status"] == "active"


@pytest.mark.parametrize("kind,label,other_label", (("machine", "可做工种编号", "外协工种编号"),
                                                   ("supplier", "外协工种编号", "可做工种编号")))
def test_resource_work_type_errors_use_the_same_kind_specific_column_label(client, kind, label, other_label):
    from core.models.workbench_resource_file import column_label, public_columns

    assert column_label(kind, "op_type_codes") == label
    assert next(column["label"] for column in public_columns(kind) if column["key"] == "op_type_codes") == label
    assert column_label("operator", "shift_profile_code") == "班次编号"
    assert column_label("machine", "remark") == "备注"
    headers = ["business_code", "label", "status", "op_type_codes"]
    values = ["T20-MISSING", "Missing work type", "可用", "T20-UNKNOWN-TYPE"]
    if kind == "supplier":
        headers.append("default_days")
        values.append("2.5")
    response = upload(client, kind, [values], headers=headers)
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    assert data["can_confirm"] is False
    error, = data["rows"][0]["errors"]
    assert error["field"] == "op_type_codes"
    assert label in error["message"] and other_label not in error["message"]


def test_supplier_import_default_days_admit_the_external_days_range(client):
    # 导入与供应商表单共用同一准入：默认周期 (0, 36500] 天，超出或不大于 0 这一行就不导入。
    rows = [["R1", "Resource 1", "可用", "36500"], ["R2", "Resource 2", "可用", "36500.5"],
            ["R3", "Resource 3", "可用", "0"], ["R4", "Resource 4", "可用", "-1"]]
    response = upload(client, "supplier", rows, headers=["business_code", "label", "status", "default_days"])
    assert response.status_code == 200, response.get_data(as_text=True)
    data = response.get_json()["data"]
    first, *refused = data["rows"]
    assert first["errors"] == [] and first["after"]["default_days"] == 36500
    for row in refused:
        assert [error["message"] for error in row["errors"]] == ["默认周期必须大于 0 天且不超过 36500 天（100 年）。"]
    assert data["can_confirm"] is False


def test_op_type_import_marks_in_file_duplicate_labels_across_existing_and_conflicting_rows(client):
    assert command(client, "op_type", new_preview(client, "op_type", "external")).status_code == 200
    response = upload(
        client,
        "op_type",
        [
            ("R1", "", "外协", "keep existing label"),
            ("R2", "Resource 1", "外协", "rename to R1 label"),
            ("R3", "Resource 1", "外协", "new with R1 label"),
        ],
        category="external",
        headers=("business_code", "label", "category", "remark"),
    )
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    assert data["can_confirm"] is False
    for row in data["rows"]:
        assert any(
            err["field"] == "label"
            and err["code"] == "duplicate_entry"
            and "第 2, 3, 4 行" in err["message"]
            for err in row["errors"]
        ), row


def test_rows_rejected_as_in_file_duplicates_no_longer_ask_for_extra_review(client):
    # 同一编号在文件里出现两次、都改了状态：两行按重复拒绝，不会写入，也就不再要求额外核对；单独一行时停用仍要核对。
    assert command(client, "supplier", new_preview(client, "supplier")).status_code == 200
    twice = upload(client, "supplier", [("R1", "Resource 1", "停用"), ("R1", "Resource 1", "停用")])
    assert twice.status_code == 200, twice.get_json()
    assert [(row["result"], row["errors"][-1]["code"], row["requires_confirmation"]) for row in twice.get_json()["data"]["rows"]] == [
        ("rejected", "duplicate_entry", False), ("rejected", "duplicate_entry", False)]
    once = upload(client, "supplier", [("R1", "Resource 1", "停用")])
    assert [(row["result"], row["requires_confirmation"]) for row in once.get_json()["data"]["rows"]] == [("update", True)]


@pytest.mark.parametrize("kind", ("op_type", "machine", "operator", "supplier"))
def test_resource_import_reference_count_is_unknown_only_for_a_row_that_names_no_record(client, kind):
    # 漏了编号的行认不出是哪一条：关联数未知（null，页面显示“—”）；新编号没有任何关联，是真实的 0。
    response = upload(client, kind, [("", "只有名称"), ("NEW-1", "新编号")],
                      category="external" if kind == "op_type" else None, headers=("business_code", "label"))
    assert response.status_code == 200, response.get_json()
    assert [(row["business_code"], row["reference_count"]) for row in response.get_json()["data"]["rows"]] == [
        (None, None), ("NEW-1", 0)]


def test_resource_bulk_delete_count_is_unknown_for_a_selected_record_already_deleted(client):
    # 选中的两台设备里 R1 已在别处删掉：失效那一行认不出是哪一条，关联数未知（null，页面显示“—”，与物料批删一致）；
    # 认得出的 R2 照常给真实数。
    def bulk_preview(refs):
        listed = client.get(BASE + "/entities/machine").get_json()
        response = client.post(BASE + "/entities/machine/bulk-preview", json={
            "action": "delete", "refs": refs, "scope": {}, "snapshot_ref": listed["meta"]["snapshot_ref"]})
        assert response.status_code == 200, response.get_json()
        return response.get_json()["data"]

    assert command(client, "machine", new_preview(client, "machine")).status_code == 200
    refs = {row["business_code"]: row["ref"] for row in client.get(BASE + "/entities/machine").get_json()["data"]["entities"]}
    deleted = command(client, "machine", bulk_preview([refs["R1"]]), key="resource-api-request-00002", operation="bulk")
    assert deleted.status_code == 200, deleted.get_json()
    rows = bulk_preview([refs["R1"], refs["R2"]])["rows"]
    assert [(row["business_code"], row["result"], row["reference_count"]) for row in rows] == [
        (None, "rejected", None), ("R2", "delete", 0)]


def test_op_type_import_rejects_label_owned_by_another_saved_code_as_row_duplicate(client):
    # 名称已被库里另一个编号占用：新增行和改名行都按行级重复报错，不让整份文件变成 409。
    assert command(client, "op_type", new_preview(client, "op_type", "external")).status_code == 200
    response = upload(client, "op_type", [("R2", "Resource 1", "外协"), ("R3", "Resource 2", "外协")],
                      category="external")
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    assert data["can_confirm"] is False
    for row, label in zip(data["rows"], ("Resource 1", "Resource 2")):
        error, = row["errors"]
        assert (error["field"], error["code"]) == ("label", "duplicate_entry") and label in error["message"], row


def test_resource_import_matches_saved_records_by_exact_business_code_and_rejects_padded_new_codes(client):
    from core.errors import ValidationError
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_resource_input import normalize_resource_input
    from core.models.workbench_supplier import normalize_supplier_input
    from core.services.workbench.resource.queries import WorkbenchResourceQueryService

    assert command(client, "op_type", new_preview(client, "op_type", "external")).status_code == 200
    ext_seed = upload(client, "op_type", [("R 1", "Spaced Resource 1", "外协")], category="external").get_json()["data"]
    assert command(client, "op_type", ext_seed, key="seed-spaced-ext-optype").status_code == 200
    int_seed = upload(
        client,
        "op_type",
        [("OT-PAD", "Trimmed Internal", "自制"), ("OT PAD", "Spaced Internal", "自制")],
        category="internal",
    ).get_json()["data"]
    assert command(client, "op_type", int_seed, key="seed-spaced-int-optype").status_code == 200
    with database(client) as conn:
        grp_reader = WorkbenchResourceQueryService(conn, "machine_group")
        for grp_code, grp_name in (("G-PAD", "Trimmed Group"), ("G PAD", "Spaced Group")):
            norm = grp_reader.domain.normalize_input(
                "create", {"business_code": grp_code, "label": grp_name, "fields": {"status": "active"}}
            )
            with TransactionManager(conn).transaction():
                prep = grp_reader.preparation_for("create", norm)
                change = grp_reader.domain.prepare("create", norm, None, prep)
                grp_reader.domain.apply_prepared(change, now=WRITE_NOW)
        conn.commit()
    mach_seed = upload(
        client,
        "machine",
        [("M1", "Trimmed Machine", "可用", '"OT-PAD"'), ("M 1", "Spaced Machine", "可用", '"OT-PAD"')],
        headers=("business_code", "label", "status", "op_type_codes"),
    ).get_json()["data"]
    assert command(client, "machine", mach_seed, key="seed-spaced-machines").status_code == 200

    # 表单创建入口同样按 29 空白码点原文拒绝首尾空白，且工种名称拒绝 \r / \n 换行符（不禁 \x85 / \u2028）
    for padded in (" R9 ", "\u00a0R9", "\u3000R9\u3000", "\x85R9"):
        with pytest.raises(ValidationError, match="首尾空格"):
            normalize_resource_input("machine", "create", {"business_code": padded, "label": "M"})
        with pytest.raises(ValidationError, match="首尾空格"):
            normalize_supplier_input("create", {"business_code": padded, "label": "S", "fields": {"default_days": 1}})
    for bad_label in ("车削\n", "车\r削", "\n车削"):
        with pytest.raises(ValidationError, match="工种名称不能包含换行符"):
            normalize_resource_input("op_type", "create", {"business_code": "OT-NL", "label": bad_label})
    assert normalize_resource_input(
        "op_type", "create", {"business_code": "OT-NEL", "label": "车\x85削\u2028工种"}
    )["label"] == "车\x85削\u2028工种"

    # 文件导入：不存在的带首尾空白新编号及带换行工种名必须拒绝，含内部空格编号精确匹配自身而不串改无空格兄弟
    rejected_new = upload(
        client,
        "op_type",
        [
            ("R 1", "Spaced Resource 1 renamed", "外协"),
            (" R9 ", "Resource 9", "外协"),
            ("\u3000R10\u3000", "Resource 10", "外协"),
            ("R11", "多行\n工种", "外协"),
        ],
        category="external",
    )
    assert rejected_new.status_code == 200, rejected_new.get_json()
    rejected_data = rejected_new.get_json()["data"]
    assert rejected_data["can_confirm"] is False
    assert rejected_data["rows"][0]["business_code"] == "R 1"
    assert rejected_data["rows"][0]["action"] == "update"
    assert rejected_data["rows"][0]["errors"] == []
    for idx, expected_code, row_no in ((1, " R9 ", 3), (2, "\u3000R10\u3000", 4)):
        assert rejected_data["rows"][idx]["business_code"] == expected_code
        assert rejected_data["rows"][idx]["errors"] == [
            {
                "row": row_no,
                "field": "business_code",
                "code": "invalid_input",
                "message": "编号不能有首尾空格，请重新输入。",
            }
        ]
    assert rejected_data["rows"][3]["errors"] == [
        {"row": 5, "field": "label", "code": "invalid_input", "message": "工种名称不能包含换行符。"}
    ]

    valid_update = upload(
        client,
        "op_type",
        [("R 1", "Spaced Resource 1 renamed", "外协")],
        category="external",
    )
    assert valid_update.status_code == 200, valid_update.get_json()
    valid_preview = valid_update.get_json()["data"]
    assert valid_preview["can_confirm"] is True
    assert command(client, "op_type", valid_preview, key="resource-spaced-optype-update").status_code == 200
    with database(client) as conn:
        names = dict(
            conn.execute(
                "SELECT op_type_id, name FROM OpTypes WHERE op_type_id IN ('R1', 'R 1')"
            ).fetchall()
        )
    assert names == {"R1": "Resource 1", "R 1": "Spaced Resource 1 renamed"}

    # 关联编号列：含内部空格编号可精确引用，不存在的带首尾空格编号仍报格式错误
    bad_rel = upload(
        client,
        "machine",
        [("M 1", "Spaced Machine", "可用", " G-NONE ", '"OT PAD"')],
        headers=("business_code", "label", "status", "group_code", "op_type_codes"),
    )
    assert bad_rel.status_code == 200, bad_rel.get_json()
    bad_rel_row = bad_rel.get_json()["data"]["rows"][0]
    assert any(err["field"] == "group_code" and "不能填空格" in err["message"] for err in bad_rel_row["errors"])

    good_rel = upload(
        client,
        "machine",
        [("M 1", "Spaced Machine Updated", "可用", "G PAD", '"OT PAD"')],
        headers=("business_code", "label", "status", "group_code", "op_type_codes"),
    )
    assert good_rel.status_code == 200, good_rel.get_json()
    good_rel_preview = good_rel.get_json()["data"]
    assert good_rel_preview["can_confirm"] is True, good_rel_preview
    assert good_rel_preview["rows"][0]["after"]["group_code"] == "G PAD"
    assert good_rel_preview["rows"][0]["after"]["op_type_codes"] == ["OT PAD"]
    assert command(client, "machine", good_rel_preview, key="resource-spaced-machine-update").status_code == 200


def test_internal_op_type_import_with_merge_mode_is_a_row_conflict(client):
    response = upload(client, "op_type", [("T-INT", "Internal type", "自制", "分别设置")], category="internal",
                      headers=("business_code", "label", "category", "default_merge_mode"))
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    assert data["can_confirm"] is False
    error, = data["rows"][0]["errors"]
    assert error["code"] == "constraint_conflict" and "外协周期规则" in error["message"]


@pytest.mark.parametrize("query,status", [("op_type?format=csv&category=both", 422), ("op_type?format=csv", 400),
                                          ("op_type?format=csv&category=internal", 200), ("machine?format=csv", 200),
                                          ("machine?format=csv&category=internal", 400)])
def test_resource_template_admits_category_at_route(client, query, status):
    response = client.get(BASE + "/templates/" + query)
    assert response.status_code == status, response.get_data(as_text=True)
    if status == 422:
        assert [field["path"] for field in response.get_json()["error"]["fields"]] == ["category"]


def test_resource_xlsx_import_rejects_nonstandard_workbook_package(client):
    from zipfile import ZipFile

    template_xlsx = client.get(BASE + "/templates/machine?format=xlsx").data
    patched = BytesIO()
    with ZipFile(BytesIO(template_xlsx)) as src, ZipFile(patched, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = data.replace(
                    b"spreadsheetml.sheet.main+xml",
                    b"spreadsheetml.template.main+xml",
                )
            dst.writestr(item, data)
    response = client.post(
        BASE + "/imports/machine/preview",
        data={"file": (BytesIO(patched.getvalue()), "machine.xlsx"), "format": "xlsx", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert response.status_code == 422
    assert "标准 XLSX 工作簿" in response.get_json()["error"]["message"]


def test_relation_counts_and_supplier_relation_count_skip_unused_profile_joins_and_link_materialization(client, monkeypatch):
    """R1-OD-13：已加载 table_facts 时关系导出预检（选中与列筛选）仍统一走 SQL COUNT；工种供应商关联 COUNT 不左联 WorkbenchSupplierProfiles。"""
    from core.models.workbench_resource_query import ResourcePageRequest
    from core.services.workbench.facts.table_cells import text_cell
    from core.services.workbench.resource.queries import WorkbenchResourceQueryService
    from core.services.workbench.resource.relation_files.files import WorkbenchRelationFileService
    from data.repositories.workbench_resource_relation_repo import WorkbenchResourceRelationRepository

    with database(client) as conn:
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('OT-REL-EXT','外协镀镍','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name,default_days,status) VALUES ('SUP-REL-1','镀镍厂',3,'inactive')")
        conn.execute("INSERT INTO WorkbenchSupplierProfiles(supplier_id,inactive_reason) VALUES ('SUP-REL-1','pending_review')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('SUP-REL-1','OT-REL-EXT')")
        conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('OP-REL-1','赵六','active')")
        conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('MC-REL-1','磨床','active')")
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('OP-REL-1','MC-REL-1')")
        conn.commit()

        rel_sql = []
        conn.set_trace_callback(rel_sql.append)
        try:
            rows, total = WorkbenchResourceRelationRepository(conn).page("OT-REL-EXT", "suppliers", offset=0, limit=20)
        finally:
            conn.set_trace_callback(None)
        assert total == 1 and rows[0]["inactive_reason"] == "pending_review"
        assert [sql for sql in rel_sql if "SELECT COUNT(*)" in sql] == []
        page_queries = [sql for sql in rel_sql if "SELECT c.supplier_id" in sql]
        assert len(page_queries) == 1 and "COUNT(*) OVER()" in page_queries[0]
        assert "WorkbenchSupplierProfiles" in page_queries[0]

        overflow_sql = []
        conn.set_trace_callback(overflow_sql.append)
        try:
            empty_rows, overflow_total = WorkbenchResourceRelationRepository(conn).page(
                "OT-REL-EXT", "suppliers", offset=20, limit=20
            )
        finally:
            conn.set_trace_callback(None)
        assert empty_rows == [] and overflow_total == 1
        count_queries = [sql for sql in overflow_sql if "SELECT COUNT(*)" in sql]
        assert len(count_queries) == 1 and "WorkbenchSupplierProfiles" not in count_queries[0]

        reader = WorkbenchResourceQueryService(conn, "operator")
        rel_service = WorkbenchRelationFileService(conn, "operator_machine", reader=reader)
        op_identity = identity_for(conn, "operator", "OP-REL-1")
        monkeypatch.setattr(
            WorkbenchRelationFileService,
            "_links_for",
            lambda *_a, **_kw: pytest.fail("preview_export must count in SQL instead of materializing _links_for"),
        )
        with reader.read_snapshot() as scope:
            scope.table_index(ResourcePageRequest(kind="operator"))
            _, sel_count = rel_service.preview_export(
                scope, "selected", request=ResourcePageRequest(kind="operator"), selected_refs=[op_identity.ref]
            )
            col_req = ResourcePageRequest(
                kind="operator",
                column_filters={"label": {"mode": "include", "values": [text_cell("赵六").key]}},
            )
            _, col_count = rel_service.preview_export(scope, "filtered", request=col_req)
        assert sel_count == 1 and col_count == 1


def test_resource_import_new_row_collects_padded_code_and_status_errors_without_revalidating_code(client, monkeypatch):
    """R3-MIN-5 & R3-OD-2b：新建行含首尾空白编号且状态错误/留空（或供应商缺默认周期）时同行同时报出两项错误；合法新号仅执行一次 business_code_text。"""
    from core.models import workbench_resource_input
    from core.services.workbench.resource import files as resource_files

    bad_machine = upload(
        client,
        "machine",
        [
            (" M-PAD-BAD ", "车床甲", "非法状态"),
            (" M-PAD-EMPTY ", "车床乙", ""),
        ],
    )
    assert bad_machine.status_code == 200, bad_machine.get_data(as_text=True)
    machine_data = bad_machine.get_json()["data"]
    assert machine_data["can_confirm"] is False
    row_invalid_status, row_blank_status = machine_data["rows"]
    assert {err["field"] for err in row_invalid_status["errors"]} == {"business_code", "status"}
    assert any("首尾空格" in err["message"] for err in row_invalid_status["errors"])
    assert {err["field"] for err in row_blank_status["errors"]} == {"business_code", "status"}
    assert any("首尾空格" in err["message"] for err in row_blank_status["errors"])
    assert any("必须填状态" in err["message"] for err in row_blank_status["errors"])

    bad_supplier = upload(
        client,
        "supplier",
        [(" S-PAD-NODAYS ", "外协厂", "可用", "")],
        headers=("business_code", "label", "status", "default_days"),
    )
    assert bad_supplier.status_code == 200, bad_supplier.get_data(as_text=True)
    supplier_row, = bad_supplier.get_json()["data"]["rows"]
    assert {err["field"] for err in supplier_row["errors"]} == {"business_code", "default_days"}

    text_calls = []
    decoded_calls = []
    real_admit_decoded = workbench_resource_input.admit_decoded_business_code

    def spy_code_text(value, *, label="编号"):
        text_calls.append((value, label))
        raise AssertionError("已解码文件导入不应再调用 business_code_text 重查类型与 NUL")

    def spy_admit_decoded(code, *, label="编号"):
        decoded_calls.append((code, label))
        return real_admit_decoded(code, label=label)

    monkeypatch.setattr(workbench_resource_input, "business_code_text", spy_code_text)
    monkeypatch.setattr(workbench_resource_input, "admit_decoded_business_code", spy_admit_decoded)
    monkeypatch.setattr(resource_files, "admit_decoded_business_code", spy_admit_decoded)
    ok_resp = upload(client, "machine", [("M-ONCE-1", "单次验号车床", "可用")])
    assert ok_resp.status_code == 200 and ok_resp.get_json()["data"]["can_confirm"] is True
    assert text_calls == []
    assert decoded_calls == [("M-ONCE-1", "编号")]

    # R4-OD-2b：工种导入复用单次去首尾空白名称，正文准入不再调用 resource_text 二次 strip。
    op_label_calls = []
    real_resource_text = workbench_resource_input.resource_text

    def spy_resource_text(value, path, *, nullable=False):
        if path == "label":
            op_label_calls.append(value)
        return real_resource_text(value, path, nullable=nullable)

    monkeypatch.setattr(workbench_resource_input, "resource_text", spy_resource_text)
    op_resp = upload(
        client,
        "op_type",
        [("OT-ONCE-1", "  精密车削  ")],
        headers=("business_code", "label"),
        category="internal",
    )
    assert op_resp.status_code == 200 and op_resp.get_json()["data"]["can_confirm"] is True
    assert op_resp.get_json()["data"]["rows"][0]["after"]["label"] == "精密车削"
    assert op_label_calls == []


def test_narrow_operator_and_relation_exports_on_indexed_scope_never_scan_full_operator_machine(client):
    """R3-OD-8：列筛选分页取票后窄导出 1 行人员及 1 行人机关系，严禁执行无 WHERE 的 SELECT * FROM OperatorMachine / Machines。"""
    from core.services.workbench.facts.table_cells import text_cell

    with database(client) as conn:
        conn.executemany(
            "INSERT INTO Operators(operator_id, name, status) VALUES (?, ?, 'active')",
            [("OP-NAR-1", "定向张三"), ("OP-NAR-2", "无关李四")],
        )
        conn.executemany(
            "INSERT INTO Machines(machine_id, name, status) VALUES (?, ?, 'active')",
            [("MC-NAR-1", "定向车床"), ("MC-NAR-2", "无关铣床")],
        )
        conn.executemany(
            "INSERT INTO OperatorMachine(operator_id, machine_id, skill_level, is_primary) VALUES (?, ?, 'normal', 'yes')",
            [("OP-NAR-1", "MC-NAR-1"), ("OP-NAR-2", "MC-NAR-2")],
        )
        conn.commit()

    col_filters = {"label": {"mode": "include", "values": [text_cell("定向张三").key]}}
    listed = client.post(
        BASE + "/entities/operator/query",
        json={"column_filters": col_filters, "size": 20, "page": 1},
    )
    assert listed.status_code == 200, listed.get_data(as_text=True)
    listed_body = listed.get_json()
    assert [item["business_code"] for item in listed_body["data"]["entities"]] == ["OP-NAR-1"]
    snapshot_ref = listed_body["meta"]["snapshot_ref"]

    op_prev = client.post(
        BASE + "/exports/operator/preview",
        json={"selection": "filtered", "scope": {"column_filters": col_filters}, "page_size": 20, "snapshot_ref": snapshot_ref},
    ).get_json()
    rel_prev = client.post(
        BASE + "/relation-files/operator_machine/export-preview",
        json={"selection": "filtered", "scope": {"column_filters": col_filters}, "page_size": 20, "snapshot_ref": snapshot_ref},
    ).get_json()
    assert op_prev["data"]["row_count"] == 1 and rel_prev["data"]["row_count"] == 1

    from core.services.workbench.resource.queries import WorkbenchResourceQueryService

    traced_sql = []
    real_read_snapshot = WorkbenchResourceQueryService.read_snapshot

    @contextmanager
    def traced_snapshot(reader, *args, **kwargs):
        reader.conn.set_trace_callback(traced_sql.append)
        try:
            with real_read_snapshot(reader, *args, **kwargs) as scoped:
                yield scoped
        finally:
            reader.conn.set_trace_callback(None)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(WorkbenchResourceQueryService, "read_snapshot", traced_snapshot)
        op_dl = client.get(BASE + "/exports/operator", query_string={"export_ref": op_prev["data"]["export_ref"], "format": "csv"})
        assert op_dl.status_code == 200
        op_om_queries = [sql for sql in traced_sql if "OperatorMachine" in sql]
        assert op_om_queries and all("WHERE" in sql.upper() for sql in op_om_queries), op_om_queries

        traced_sql.clear()
        rel_dl = client.get(
            BASE + "/relation-files/operator_machine/export",
            query_string={"export_ref": rel_prev["data"]["export_ref"], "format": "csv"},
        )
        assert rel_dl.status_code == 200
        rel_om_queries = [sql for sql in traced_sql if "OperatorMachine" in sql]
        assert rel_om_queries and all("WHERE" in sql.upper() for sql in rel_om_queries), rel_om_queries
        rel_mc_queries = [sql for sql in traced_sql if re.search(r"\bMachines\b", sql)]
        assert rel_mc_queries and all("WHERE" in sql.upper() for sql in rel_mc_queries), rel_mc_queries


def test_resource_detail_404_zero_orphan_tokens_and_narrow_operator_query_reuses_closure(client, monkeypatch):
    """R4-MIN-6 + R4-OD-4c + R4-OD-6 + R4-OD-7：资源详情无票 404 零孤儿票、旧票保 409、详情单次强关联读取；人员窄查询不拉全表且技能仅分组一次，导出预检不跑排序。"""
    from collections import defaultdict

    from core.services.workbench.facts.table_cells import relation_cell
    from core.services.workbench.facts.table_index import ResourceTableIndex
    from core.services.workbench.resource.queries import WorkbenchResourceQueryService
    from core.services.workbench.resource.table_facts import ResourceTableFacts

    with database(client) as conn:
        conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('OT-NAR', '窄工种', 'internal')")
        conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('OT-OTHER', '无关工种', 'internal')")
        conn.executemany(
            "INSERT INTO Operators(operator_id, name, status) VALUES (?, ?, 'active')",
            [("OP-ONLY-1", "唯一命中王五"), ("OP-NOISE-2", "陪跑甲"), ("OP-NOISE-3", "陪跑乙")],
        )
        conn.executemany(
            "INSERT INTO OperatorSkill(operator_id, op_type_id) VALUES (?, ?)",
            [("OP-ONLY-1", "OT-NAR"), ("OP-NOISE-2", "OT-OTHER")],
        )
        conn.execute("INSERT INTO Machines(machine_id, name, status) VALUES ('M-DEL-404', '待删机台', 'active')")
        conn.commit()
        del_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='M-DEL-404' AND active=1"
        ).fetchone()[0]

    # 1) R4-MIN-6 & R4-OD-4c：正常详情单步强关联读取，删除后旧票续读返 409，无票首读返 404 且零新增读票。
    detail_sql = []
    real_read_snapshot = WorkbenchResourceQueryService.read_snapshot

    @contextmanager
    def traced_snapshot(reader, *args, **kwargs):
        reader.conn.set_trace_callback(detail_sql.append)
        try:
            with real_read_snapshot(reader, *args, **kwargs) as scoped:
                yield scoped
        finally:
            reader.conn.set_trace_callback(None)

    with monkeypatch.context() as mp_det:
        mp_det.setattr(WorkbenchResourceQueryService, "read_snapshot", traced_snapshot)
        ok_det = client.get(f"{BASE}/entities/machine/{del_ref}")
    assert ok_det.status_code == 200
    old_snap = ok_det.get_json()["meta"]["snapshot_ref"]
    machine_main_sqls = [sql for sql in detail_sql if re.search(r"\bMachines\b", sql)]
    assert len(machine_main_sqls) == 1 and "CROSS JOIN Machines" in machine_main_sqls[0], detail_sql

    with database(client) as conn:
        conn.execute("DELETE FROM Machines WHERE machine_id='M-DEL-404'")
        conn.commit()

    stale_det = client.get(f"{BASE}/entities/machine/{del_ref}", query_string={"snapshot_ref": old_snap})
    assert stale_det.status_code == 409 and stale_det.get_json()["error"]["code"] == "snapshot_stale"

    read_tokens = client.application.extensions["aps_public_opaque_tokens"]["workbench-read-v1"]["tokens"]
    before_tokens = set(read_tokens)
    missing_det = client.get(f"{BASE}/entities/machine/{del_ref}")
    assert missing_det.status_code == 404 and missing_det.get_json()["error"]["code"] == "entity_not_found"
    assert set(read_tokens) == before_tokens

    # 2) R4-OD-6：搜索+列筛选只命中 1 人时，不跑无 WHERE 的全表查询，且 skills 在索引与分页投影中仅分组 1 次。
    skill_group_builds = []
    real_grouped = ResourceTableFacts.grouped

    def spy_grouped(facts_obj, name, key):
        already = (name, key) in facts_obj._groups
        res = real_grouped(facts_obj, name, key)
        if not already and name == "skills":
            skill_group_builds.append(dict(res) if isinstance(res, defaultdict) else res)
        return res

    detail_sql.clear()
    col_filters = {"skill_refs": {"mode": "include", "values": [relation_cell(["窄工种"]).key]}}
    with monkeypatch.context() as mp_nar:
        mp_nar.setattr(WorkbenchResourceQueryService, "read_snapshot", traced_snapshot)
        mp_nar.setattr(ResourceTableFacts, "grouped", spy_grouped)
        q_resp = client.post(
            BASE + "/entities/operator/query",
            json={"query": "唯一命中", "column_filters": col_filters, "size": 20, "page": 1},
        )
    assert q_resp.status_code == 200, q_resp.get_data(as_text=True)
    assert [row["business_code"] for row in q_resp.get_json()["data"]["entities"]] == ["OP-ONLY-1"]
    assert len(skill_group_builds) == 1
    operator_sqls = [sql for sql in detail_sql if re.search(r"\bOperators\b", sql)]
    # R5-OD-5a + R5-OD-4a：窄索引主表仅用 1 条无 ORDER BY 的强关联查询读取（零二次 raw_rows），另加 2 条 status_counts 聚合。
    assert len([sql for sql in operator_sqls if "SELECT source.*" in sql]) == 1, operator_sqls
    assert not any("SELECT * FROM Operators" in sql for sql in operator_sqls), operator_sqls
    assert not any("ORDER BY" in sql.upper() for sql in operator_sqls), operator_sqls
    for table_name in ("Operators", "OperatorSkill", "OpTypes", "WorkbenchOperatorProfiles"):
        table_sqls = [sql for sql in detail_sql if re.search(rf"\b{table_name}\b", sql)]
        assert table_sqls and all("WHERE" in sql.upper() for sql in table_sqls), (table_name, table_sqls)

    # 3) R4-OD-7：资源导出预检与人机关系导出预检只计数量/传 IN 集合，不调用 order_keys 排序。
    nar_snap = q_resp.get_json()["meta"]["snapshot_ref"]
    with monkeypatch.context() as mp_ord:
        mp_ord.setattr(
            ResourceTableIndex,
            "order_keys",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("导出预检只取计数/集合，不应触发排序")),
        )
        p1 = client.post(
            BASE + "/exports/operator/preview",
            json={"selection": "filtered", "scope": {"query": "唯一命中", "column_filters": col_filters}, "page_size": 20, "snapshot_ref": nar_snap},
        )
        p2 = client.post(
            BASE + "/relation-files/operator_machine/export-preview",
            json={"selection": "filtered", "scope": {"query": "唯一命中", "column_filters": col_filters}, "page_size": 20, "snapshot_ref": nar_snap},
        )
    assert p1.status_code == 200 and p1.get_json()["data"]["row_count"] == 1
    assert p2.status_code == 200 and p2.get_json()["data"]["row_count"] == 0


def test_unordered_index_relation_export_shared_maps_and_single_pass_import_relations(client, monkeypatch):
    """R5-OD-4a/4b & R5-OD-5a/5b/5c：资源/物料建索引 SQL 零 ORDER BY；人机关系下载不跟表格排序且同范围复用不逐人核对；索引与页投影共享主行和档案映射；机/人/供 CSV+XLSX 预检工种关系零二次格式校验与判重。"""
    from core.models import workbench_resource_input, workbench_supplier
    from core.models.workbench_material_query import MaterialPageRequest
    from core.models.workbench_resource_query import ResourcePageRequest
    from core.services.workbench.facts.table_cells import text_cell
    from core.services.workbench.facts.table_index import ResourceTableIndex
    from core.services.workbench.material.queries import WorkbenchMaterialQueryService
    from core.services.workbench.resource.queries import WorkbenchResourceQueryService
    from web.routes.workbench.relation_files import register_relation_file_routes

    if not any(rule.rule.startswith(BASE + "/relation-files/") for rule in client.application.url_map.iter_rules()):
        rel_bp = Blueprint("relation_files_r5_test", __name__)
        register_relation_file_routes(rel_bp)
        client.application.register_blueprint(rel_bp)

    with database(client) as conn:
        conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('OT-R5-INT', '车削R5', 'internal')")
        conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('OT-R5-EXT', '镀铬R5', 'external')")
        conn.executemany(
            "INSERT INTO Operators(operator_id, name, status) VALUES (?, ?, 'active')",
            [("OP-R5-1", "Zulu"), ("OP-R5-2", "Alpha")],
        )
        conn.execute("INSERT INTO Machines(machine_id, name, status) VALUES ('MC-R5-1', '磨床R5', 'active')")
        conn.executemany(
            "INSERT INTO OperatorMachine(operator_id, machine_id, skill_level, is_primary) VALUES (?, 'MC-R5-1', 'normal', 'no')",
            [("OP-R5-1",), ("OP-R5-2",)],
        )
        conn.executemany(
            "INSERT INTO Materials(material_id, name, spec, unit, stock_qty, status) VALUES (?, ?, 'S', '件', 1, 'active')",
            [("MAT-R5-1", "甲料"), ("MAT-R5-2", "乙料")],
        )
        conn.commit()

        # 1) R5-OD-4a & R5-OD-5a：物料/工种/人员建索引无 SQL ORDER BY；人员索引与页投影共享同一份 records 与 profiles 字典。
        mat_sql = []
        conn.set_trace_callback(mat_sql.append)
        try:
            with WorkbenchMaterialQueryService(conn).read_snapshot() as mat_scope:
                mat_facets = mat_scope.facets(MaterialPageRequest(query="MAT-R5-"), "label", "", 1, 100)
        finally:
            conn.set_trace_callback(None)
        assert mat_facets["row_count"] == 2
        mat_index_sqls = [sql for sql in mat_sql if "FROM Materials" in sql]
        assert len(mat_index_sqls) == 1 and "ORDER BY" not in mat_index_sqls[0].upper(), mat_index_sqls

        op_reader = WorkbenchResourceQueryService(conn, "operator")
        req = ResourcePageRequest(
            kind="operator",
            query="OP-R5-",
            column_filters={"label": {"mode": "include", "values": [text_cell("Alpha").key, text_cell("Zulu").key]}},
        )
        with op_reader.read_snapshot() as res_scope:
            records, _ = res_scope.page(req)
            facts = res_scope.table_facts_for(req)
            assert facts is not None
            assert ("operator", "operator_id") not in facts._raw_maps
            assert ("operator_profiles", "operator_id") not in facts._raw_maps
            assert facts.raw_lookup("operator", "operator_id") is facts.metrics.records["operator"]
            assert facts.raw_lookup("operator_profiles", "operator_id") is facts.metrics.profiles["operator"]
        assert [rec.identity.entity_key for rec in records] == ["OP-R5-1", "OP-R5-2"]

    # 2) R5-OD-4b & R5-OD-5b：人机关系下载（即使表格按姓名降序或技能降序）零 SQL ORDER BY、零 Python order_keys，仍按工号正序写出。
    desc_scope = {"query": "OP-R5-", "sort": "label", "direction": "desc"}
    listed_desc = client.get(BASE + "/entities/operator", query_string={**desc_scope, "size": 20}).get_json()
    assert [row["business_code"] for row in listed_desc["data"]["entities"]] == ["OP-R5-1", "OP-R5-2"]
    rel_prev = client.post(
        BASE + "/relation-files/operator_machine/export-preview",
        json={"selection": "filtered", "scope": desc_scope, "page_size": 20, "snapshot_ref": listed_desc["meta"]["snapshot_ref"]},
    ).get_json()
    export_sql = []
    real_read_snapshot = WorkbenchResourceQueryService.read_snapshot

    @contextmanager
    def traced_rel_snapshot(reader, *args, **kwargs):
        reader.conn.set_trace_callback(export_sql.append)
        try:
            with real_read_snapshot(reader, *args, **kwargs) as scoped:
                yield scoped
        finally:
            reader.conn.set_trace_callback(None)

    with monkeypatch.context() as mp_rel:
        mp_rel.setattr(WorkbenchResourceQueryService, "read_snapshot", traced_rel_snapshot)
        mp_rel.setattr(
            ResourceTableIndex,
            "order_keys",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("人机关系下载固定按工号正序输出，不应调用 order_keys")),
        )
        rel_dl = client.get(
            BASE + "/relation-files/operator_machine/export",
            query_string={"export_ref": rel_prev["data"]["export_ref"], "format": "csv"},
        )
    assert rel_dl.status_code == 200
    op_key_sqls = [sql for sql in export_sql if "SELECT source.operator_id AS business_code" in sql]
    assert len(op_key_sqls) == 1 and "ORDER BY" not in op_key_sqls[0].upper(), export_sql
    rel_csv_rows = list(csv.reader(StringIO(rel_dl.data.decode("utf-8-sig"))))
    assert [row[0][1:] if row[0].startswith("'") else row[0] for row in rel_csv_rows[1:]] == ["OP-R5-1", "OP-R5-2"]

    # 3) R5-OD-5c：机器、人员、供应商的 CSV 与 XLSX 共 6 次真实预检不重跑表单关系校验与判重。
    with monkeypatch.context() as mp_imp:
        mp_imp.setattr(
            workbench_resource_input,
            "_normalize_relations",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("文件导入关系已由 _relation 解析，不应重跑 _normalize_relations")),
        )
        mp_imp.setattr(
            workbench_supplier,
            "_relationships",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("供应商文件导入关系已由 _relation 解析，不应重跑 _relationships")),
        )
        for fmt in ("csv", "xlsx"):
            m_resp = upload(
                client,
                "machine",
                [("MC-IMP-R5", "导入机台", "可用", "OT-R5-INT")],
                fmt=fmt,
                headers=("business_code", "label", "status", "op_type_codes"),
            )
            assert m_resp.status_code == 200 and m_resp.get_json()["data"]["can_confirm"] is True
            o_resp = upload(
                client,
                "operator",
                [("OP-IMP-R5", "导入人员", "在岗", "OT-R5-INT")],
                fmt=fmt,
                headers=("business_code", "label", "status", "skill_codes"),
            )
            assert o_resp.status_code == 200 and o_resp.get_json()["data"]["can_confirm"] is True
            s_resp = upload(
                client,
                "supplier",
                [("SUP-IMP-R5", "导入外协厂", "启用", 3, "OT-R5-EXT")],
                fmt=fmt,
                headers=("business_code", "label", "status", "default_days", "op_type_codes"),
            )
            assert s_resp.status_code == 200 and s_resp.get_json()["data"]["can_confirm"] is True

    # 4) R6-OD-12：机器、人员、供应商文件导入在预检与确认两阶段均直接复用首次解析的关联记录，不再经 preparation.identity / selected_record 二次定位。
    from core.services.workbench.resource.states import ResourceChangePreparation

    with monkeypatch.context() as mp_rel_reuse:
        mp_rel_reuse.setattr(
            ResourceChangePreparation,
            "identity",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("文件导入不应二次调用 preparation.identity")),
        )
        mp_rel_reuse.setattr(
            ResourceChangePreparation,
            "selected_record",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("文件导入不应二次调用 preparation.selected_record")),
        )
        for idx, (kind_name, row_vals, hdrs) in enumerate(
            (
                ("machine", [("MC-IMP-R5", "导入机台一", "可用", "OT-R5-INT")], ("business_code", "label", "status", "op_type_codes")),
                ("machine", [("MC-IMP-R5", "导入机台二", "可用", "OT-R5-INT")], ("business_code", "label", "status", "op_type_codes")),
                ("operator", [("OP-IMP-R5", "导入人员一", "在岗", "OT-R5-INT")], ("business_code", "label", "status", "skill_codes")),
                ("operator", [("OP-IMP-R5", "导入人员二", "在岗", "OT-R5-INT")], ("business_code", "label", "status", "skill_codes")),
                ("supplier", [("SUP-IMP-R5", "导入外协厂一", "启用", 3, "OT-R5-EXT")], ("business_code", "label", "status", "default_days", "op_type_codes")),
                ("supplier", [("SUP-IMP-R5", "导入外协厂二", "启用", 5, "OT-R5-EXT")], ("business_code", "label", "status", "default_days", "op_type_codes")),
            ),
            1,
        ):
            prev = upload(client, kind_name, row_vals, fmt="csv", headers=hdrs).get_json()["data"]
            assert prev["can_confirm"] is True
            conf = command(client, kind_name, prev, key=f"r6-od-12-reuse-{idx:03d}")
            assert conf.status_code == 200 and conf.get_json()["result"] == "committed"


def test_op_type_category_descriptor_template_instructions_and_workbench_terms_contracts(client):
    """契约 2 & 契约 4b：工种模板与预检提示按 internal/external 分流且保持 file_stem='工种'；词表新增路径与快筛映射。"""
    import openpyxl

    from core.models.workbench_resource_file import INSTRUCTIONS, instructions_for, table_descriptor
    from core.models.workbench_table_descriptor import INSTRUCTION_SHEET
    from core.models.workbench_terms import (
        ACTUAL_GANTT_FEEDBACK_FILTER_LABELS,
        CALIBRATION_STATUS_FILTER_LABELS,
        MAINTENANCE_ENTRY_PATHS,
    )

    general = table_descriptor("op_type")
    internal = table_descriptor("op_type", category="internal")
    external = table_descriptor("op_type", category="external")
    assert (general["display_name"], general["file_stem"]) == ("工种", "工种")
    assert (internal["display_name"], internal["file_stem"]) == ("自制工种", "工种")
    assert (external["display_name"], external["file_stem"]) == ("外协工种", "工种")
    assert instructions_for("op_type") == INSTRUCTIONS["op_type"]
    assert "自制工种" in instructions_for("op_type", "internal")
    assert "外协工种" in instructions_for("op_type", "external")
    assert internal["sample_rows"] != external["sample_rows"]

    internal_cat = next(c for c in internal["columns"] if c["key"] == "category")
    external_cat = next(c for c in external["columns"] if c["key"] == "category")
    internal_merge = next(c for c in internal["columns"] if c["key"] == "default_merge_mode")
    external_merge = next(c for c in external["columns"] if c["key"] == "default_merge_mode")
    assert internal_cat["enum"] == ("自制", "自制和外协都可")
    assert "自制或自制和外协都可" in internal_cat["value_hint"] and "自制、外协" not in internal_cat["value_hint"]
    assert "自制、自制和外协都可" in internal_cat["error_hint"] and "三种" not in internal_cat["error_hint"]
    assert "按每行实际归属决定" in internal_merge["value_hint"] and "自制和外协都可" in internal_merge["value_hint"]
    assert "归属为自制时留空" in internal_merge["value_hint"]
    assert "对归属为自制的行填写了外协周期策略" in internal_merge["error_hint"]
    assert external_cat["enum"] == ("外协", "自制和外协都可")
    assert "外协或自制和外协都可" in external_cat["value_hint"] and "自制、外协" not in external_cat["value_hint"]
    assert "外协、自制和外协都可" in external_cat["error_hint"] and "三种" not in external_cat["error_hint"]
    assert "按每行实际归属决定" in external_merge["value_hint"] and "外协或自制和外协都可" in external_merge["value_hint"]

    for category, title_prefix, filename_prefix, expected_hint in (
        ("internal", "自制工种导入填写说明", "自制工种导入模板.xlsx", "自制或自制和外协都可"),
        ("external", "外协工种导入填写说明", "外协工种导入模板.xlsx", "外协或自制和外协都可"),
    ):
        tpl = client.get(BASE + f"/templates/op_type?format=xlsx&category={category}")
        assert tpl.status_code == 200
        disposition = tpl.headers.get("Content-Disposition", "")
        assert "自制自制" not in disposition and "外协外协" not in disposition
        wb = openpyxl.load_workbook(BytesIO(tpl.data), read_only=True)
        try:
            sheet_rows = list(wb[INSTRUCTION_SHEET].iter_rows(values_only=True))
        finally:
            wb.close()
        first_cell = sheet_rows[0][0]
        assert first_cell == title_prefix, (category, filename_prefix)
        cat_sheet_row = next(r for r in sheet_rows if r and r[0] == "归属")
        cat_row_text = " ".join(str(cell or "") for cell in cat_sheet_row)
        assert expected_hint in cat_row_text and "自制、外协或自制和外协都可" not in cat_row_text
        merge_sheet_row = next(r for r in sheet_rows if r and r[0] == "外协周期策略")
        merge_row_text = " ".join(str(cell or "") for cell in merge_sheet_row)
        assert "按每行实际归属决定" in merge_row_text and "自制和外协都可" in merge_row_text

        prev = upload(
            client,
            "op_type",
            [("CAT-" + category.upper(), "类别测试", "自制" if category == "internal" else "外协")],
            category=category,
        )
        assert prev.status_code == 200
        assert prev.get_json()["data"]["instructions"] == instructions_for("op_type", category)

    assert MAINTENANCE_ENTRY_PATHS["op_type_internal"] == "基础资料 → 自制工种"
    assert MAINTENANCE_ENTRY_PATHS["machine_group"] == "基础资料 → 设备 → 维护设备组"
    assert MAINTENANCE_ENTRY_PATHS["shift_profile"] == "基础资料 → 人员 → 维护班次"
    assert MAINTENANCE_ENTRY_PATHS["part"] == "基础资料 → 工艺"
    assert CALIBRATION_STATUS_FILTER_LABELS["collecting"] == "积累中"
    assert CALIBRATION_STATUS_FILTER_LABELS["has_samples"] == "已有可用记录"
    assert ACTUAL_GANTT_FEEDBACK_FILTER_LABELS == {"all": "全部工序", "reported": "有报工", "unreported": "待报工"}




