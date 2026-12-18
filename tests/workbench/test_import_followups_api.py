"""导入预检之后的两件共用事，只走公开接口造数：

- 问题清单：10 张保留预检表与批次都能按这份预检下载带 BOM 的 CSV，每个问题写一行；
- 剔错重检：8 张独立主数据表去掉报错的原行后按同一份保留源完整重跑预检，不重传文件。
"""

import csv
import sqlite3
from contextlib import closing
from io import BytesIO, StringIO

import pytest

from tests.workbench.batch_support import BASE as BATCH_BASE
from tests.workbench.batch_support import batch_database, list_data  # noqa: F401
from tests.workbench.calendar_file_support import file_bytes
from tests.workbench.material_actions_api_support import expire_contexts

BASE = "/api/workbench/v1"
DAY, OTHER = "2026-10-01", "2026-10-02"
SHIFT = ("工作日", "08:00", "16:00")
STANDARD = ["Excel 行号", "编号", "处理结果", "问题说明"]

# 表 -> 导入路径前缀、表头、同码冲突的两行、可以留下的一行、额外表单项、冲突行“出错的列”
CASES = {
    "op_type": ("/imports/op_type", ("编号", "名称", "归属"),
                (("OT-A", "车", "自制"), ("OT-A", "铣", "自制")), ("OT-B", "磨", "自制"), {"category": "internal"}, "编号"),
    "machine": ("/imports/machine", ("编号", "名称", "状态"),
                (("M-A", "设备甲", "可用"), ("M-A", "设备乙", "可用")), ("M-B", "设备丙", "可用"), {}, "编号"),
    "operator": ("/imports/operator", ("编号", "名称", "状态"),
                 (("O-A", "张三", "可用"), ("O-A", "李四", "可用")), ("O-B", "王五", "可用"), {}, "编号"),
    "supplier": ("/imports/supplier", ("编号", "名称", "状态", "默认周期"),
                 (("S-A", "甲厂", "可用", "2"), ("S-A", "乙厂", "可用", "2")), ("S-B", "丙厂", "可用", "2"), {}, "编号"),
    "material": ("/imports/material", ("物料编号", "名称"),
                 (("MAT-A", "圆钢"), ("MAT-A", "方钢")), ("MAT-B", "铝板"), {}, "物料编号"),
    "operator_machine": ("/relation-files/operator_machine", ("工号", "设备编号", "技能等级", "主操设备"),
                         (("P-1", "D-1", "普通", "否"), ("P-1", "D-1", "熟练", "否")), ("P-1", "D-2", "普通", "否"), {},
                         "设备编号"),
    "work_calendar": ("/calendar-files/work_calendar", ("日期", "类型", "班次开始", "班次结束"),
                      ((DAY,) + SHIFT, (DAY,) + SHIFT), (OTHER,) + SHIFT, {}, "日期"),
    "operator_calendar": ("/calendar-files/operator_calendar", ("工号", "日期", "类型", "班次开始", "班次结束"),
                          (("P-1", DAY) + SHIFT, ("P-1", DAY) + SHIFT), ("P-1", OTHER) + SHIFT, {}, "日期"),
}
STEMS = {"op_type": "工种", "machine": "设备", "operator": "人员", "supplier": "供应商", "material": "物料",
         "operator_machine": "可操作设备", "work_calendar": "工作日历", "operator_calendar": "个人日历"}


@pytest.fixture
def client(app_client):
    # 可操作设备与个人日历要先有人员和设备：按页面同一条导入链路建好。
    for kind, rows in (("operator", [("P-1", "赵六", "可用")]), ("machine", [("D-1", "车床", "可用"), ("D-2", "铣床", "可用")])):
        preview = upload(app_client, kind, rows)
        assert preview["can_confirm"], preview
        assert confirm(app_client, kind, preview, "followup-seed-" + kind + "-01").status_code == 200
    return app_client


def upload(client, table, rows, headers=None):
    prefix, default_headers, _pair, _kept, extra, _column = CASES[table]
    content = file_bytes(rows, headers=headers or default_headers)
    response = client.post(BASE + prefix + "/preview", data={
        "file": (BytesIO(content), table + ".csv"), "format": "csv", "mode": "upsert", **extra},
        content_type="multipart/form-data")
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["data"]


def confirm(client, table, preview, key):
    return client.post(BASE + CASES[table][0] + "/confirm", json={
        "request_key": key, "write_token": preview["write_context"]["write_token"],
        "input": {"preview_ref": preview["preview_ref"]}})


def test_simulation_workbooks_import_into_fresh_database(app_client, repo_root, db_env):
    """Exercise the actual delivery files; route and hours must agree before batch creation."""
    if not (repo_root / "模板数据" / "README.md").is_file():
        pytest.skip("local-only v53 simulation workbooks are absent")
    groups = BASE + "/entities/machine_group"
    for code in ("S001", "S002"):
        token = app_client.get(groups).get_json()["data"]["create_context"]["write_token"]
        response = app_client.post(groups + "/create", json={
            "request_key": "fixture-machine-group-" + code, "write_token": token,
            "input": {"business_code": code, "label": code, "fields": {"status": "active"}, "relationships": {}}})
        assert response.status_code == 200, response.get_json()

    files = [
        ("自制工种清单", "imports/op_type", "internal", 4),
        ("外协工种清单", "imports/op_type", "external", 33),
        ("设备清单", "imports/machine", None, 7),
        ("人员清单", "imports/operator", None, 9),
        ("供应商清单", "imports/supplier", None, 6),
        ("可操作设备清单", "relation-files/operator_machine", None, 16),
        ("零件工艺路线", "process-files/route", None, 25),
        ("零件工序工时 - 模拟", "process-files/hours", None, 299),
        ("批次清单", "entities/batch", None, 34),
    ]
    for index, (name, route, category, expected) in enumerate(files):
        path = BASE + "/" + route
        fields = {"format": "xlsx", "mode": "upsert"}
        if category:
            fields["category"] = category
        if route == "entities/batch":
            snapshot = app_client.get(path).get_json()["meta"]["snapshot_ref"]
            fields = {"mode": "overwrite", "scope": "{}", "snapshot_ref": snapshot}
            path += "/import-"
        else:
            path += "/"
        file = repo_root / "模板数据" / (name + ".xlsx")
        with file.open("rb") as source:
            response = app_client.post(path + "preview", data={**fields, "file": (source, file.name)})
        assert response.status_code == 200, (name, response.get_json())
        data = response.get_json()["data"]
        assert data["can_confirm"], (name, [r["errors"] for r in data["rows"] if r.get("errors")][:3])
        assert len(data["rows"]) == expected, name
        payload = {"preview_ref": data["preview_ref"]}
        if route.startswith("process-files/"):
            payload["discard_group_refs"] = []
        saved = app_client.post(path + "confirm", json={
            "write_token": data["write_context"]["write_token"], "request_key": f"fixture-import-{index:02d}",
            "input": payload})
        assert saved.status_code == 200 and saved.get_json()["result"] == "committed", (name, saved.get_json())

    with closing(sqlite3.connect(db_env)) as db:
        assert db.execute("SELECT count(*), count(hours_confirmed_at) FROM Parts").fetchone() == (25, 25)
        assert db.execute("SELECT count(*), count(DISTINCT plan_code) FROM Batches").fetchone() == (34, 10)
        assert db.execute("SELECT count(*) FROM BatchOperations").fetchone() == (404,)


def prune(client, table, ref):
    return client.post(BASE + CASES[table][0] + "/preview-prune", json={"preview_ref": ref})


def issues(path, ref, client):
    return client.get(BASE + path + "/import-errors", query_string={"preview_ref": ref})


def sheet(response, filename):
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.mimetype == "text/csv" and response.headers["Cache-Control"] == "no-store"
    assert response.headers["Content-Disposition"].endswith("''" + quote(filename))
    assert response.data.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(StringIO(response.data.decode("utf-8-sig"))))


def quote(text):
    from urllib.parse import quote as url_quote

    return url_quote(text)


def rejected_messages(preview):
    return {row["row"]: [error["message"] for error in row["errors"]] for row in preview["rows"] if row["errors"]}


@pytest.mark.parametrize("table", list(CASES))
def test_problem_sheet_lists_every_row_error_with_its_column(client, table):
    pair, kept, column = CASES[table][2], CASES[table][3], CASES[table][5]
    preview = upload(client, table, [*pair, kept])
    messages = rejected_messages(preview)
    assert sorted(messages) == [2, 3] and not preview["can_confirm"]
    lines = sheet(issues(CASES[table][0], preview["preview_ref"], client), STEMS[table] + "导入问题.csv")
    assert lines[0] == STANDARD + ["出错的列"]
    codes = {row["row"]: row["business_code"] for row in preview["rows"]}
    assert lines[1:] == [[str(number), codes[number], "这一行没有导入", message, column]
                         for number in (2, 3) for message in messages[number]]


@pytest.mark.parametrize("kind,content,stem,extra_headers,extra_values", [
    ("route", "business_code,label\r\n   ,名称\r\nP-NEW,新零件\r\n", "零件工艺路线", ["出错的列", "工序号", "严重度"], ["图号", "", "错误"]),
    ("hours", "business_code,sequence,unit_hours\r\n,10,1\r\n", "零件工序工时", ["出错的列"], ["图号"]),
])
def test_process_problem_sheet_leaves_a_blank_code_blank(client, kind, content, stem, extra_headers, extra_values):
    response = client.post(BASE + "/process-files/" + kind + "/preview", data={
        "file": (BytesIO(content.encode("utf-8-sig")), "input.csv"), "format": "csv", "mode": "upsert"})
    assert response.status_code == 200, response.get_data(as_text=True)
    preview = response.get_json()["data"]
    lines = sheet(issues("/process-files/" + kind, preview["preview_ref"], client), stem + "导入问题.csv")
    assert lines == [STANDARD + extra_headers, ["2", "", "这一行没有导入", "图号不能留空。请补填后重新导入。", *extra_values]]


def test_problem_sheet_refuses_an_expired_or_foreign_preview(client):
    preview = upload(client, "machine", [*CASES["machine"][2]])
    # 同一保存区里另一类资料的预检不能借这条路下载。
    foreign = issues("/imports/operator", preview["preview_ref"], client)
    assert foreign.status_code == 409 and foreign.get_json()["error"]["code"] == "snapshot_stale"
    expire_contexts(client)
    expired = issues("/imports/machine", preview["preview_ref"], client)
    assert expired.status_code == 409 and expired.get_json()["error"]["code"] == "snapshot_stale"
    assert "问题清单没有下载" in expired.get_json()["error"]["message"]


@pytest.mark.parametrize("table", list(CASES))
def test_prune_drops_the_conflicting_group_and_reruns_with_original_row_numbers(client, table):
    pair, kept = CASES[table][2], CASES[table][3]
    first = upload(client, table, [*pair, kept])
    assert sorted(rejected_messages(first)) == [2, 3]
    response = prune(client, table, first["preview_ref"])
    assert response.status_code == 200, response.get_data(as_text=True)
    pruned = response.get_json()["data"]
    assert [row["row"] for row in pruned["rows"]] == [4]
    assert pruned["can_confirm"] and pruned["rows"][0]["errors"] == []
    assert pruned["preview_ref"] != first["preview_ref"]
    assert pruned["write_context"]["write_token"] == pruned["preview_ref"]
    assert pruned["actual_source_ref"] == first["actual_source_ref"]
    # 剔过之后的「重新预检」按保留源原样重跑：库没变，就还是同一份预检。
    again = prune(client, table, pruned["preview_ref"])
    assert again.status_code == 200 and again.get_json()["data"]["preview_ref"] == pruned["preview_ref"]
    committed = confirm(client, table, pruned, "followup-prune-" + table)
    assert committed.status_code == 200, committed.get_data(as_text=True)
    assert committed.get_json()["result"] == "committed"


def test_pruned_import_writes_only_the_kept_row(client):
    first = upload(client, "machine", [*CASES["machine"][2], CASES["machine"][3]])
    pruned = prune(client, "machine", first["preview_ref"]).get_json()["data"]
    assert confirm(client, "machine", pruned, "followup-prune-machine-rows").status_code == 200
    from tests.workbench.material_actions_api_support import database

    with database(client) as conn:
        stored = [row[0] for row in conn.execute("SELECT machine_id FROM Machines ORDER BY machine_id")]
    assert stored == ["D-1", "D-2", "M-B"]


def test_prune_refuses_an_expired_preview_and_a_file_with_nothing_left(client):
    preview = upload(client, "work_calendar", [*CASES["work_calendar"][2]])
    empty = prune(client, "work_calendar", preview["preview_ref"])
    assert empty.status_code == 422, empty.get_data(as_text=True)
    assert "没有可保留的有效行" in empty.get_json()["error"]["message"]
    expire_contexts(client)
    expired = prune(client, "work_calendar", preview["preview_ref"])
    assert expired.status_code == 409 and expired.get_json()["error"]["code"] == "snapshot_stale"


def test_prune_rechecks_the_last_available_supplier_against_current_data(client):
    headers = CASES["supplier"][1]
    seed = upload(client, "supplier", [("S-A", "甲厂", "可用", "2"), ("S-B", "乙厂", "可用", "2")])
    assert confirm(client, "supplier", seed, "followup-supplier-seed-1").status_code == 200
    # 停用甲厂时乙厂还可用，这一行本身没问题；第 3 行状态填错。
    first = upload(client, "supplier", [("S-A", "", "停用", ""), ("S-C", "丁厂", "乱填", "2")], headers=headers)
    assert sorted(rejected_messages(first)) == [3]
    later = upload(client, "supplier", [("S-B", "", "停用", "")], headers=headers)
    assert confirm(client, "supplier", later, "followup-supplier-later").status_code == 200
    # 剔掉第 3 行重跑时乙厂已经停用：再停甲厂就一家可用的都没有了，按剔后的最终集合与库里现状照样拒绝。
    pruned = prune(client, "supplier", first["preview_ref"]).get_json()["data"]
    assert [row["row"] for row in pruned["rows"]] == [2]
    assert not pruned["can_confirm"] and pruned["rows"][0]["errors"][0]["code"] == "constraint_conflict"


def _replace_preview(client, rows):
    snapshot_ref = list_data(client)["meta"]["snapshot_ref"]
    from core.services.workbench.batch.file_codec import write_batch_file

    response = client.post(BATCH_BASE + "/import-preview", data={
        "mode": "replace", "scope": "{}", "snapshot_ref": snapshot_ref,
        "file": (BytesIO(write_batch_file(rows)), "batches.xlsx")}, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def test_batch_problem_sheet_lists_row_errors_and_undeletable_batches_without_a_row(batch_client):
    client = batch_client
    # 整批替换要删掉库里文件没写的批次；B1 已进正式计划删不掉，FREE-001 删得掉、不算问题。
    preview = _replace_preview(client, [["NEW-1", None, "P1", 5, "2026-10-20", "普通", "未齐套", "", ""],
                                        ["NEW-2", None, "P1", -1, "2026-10-20", "普通", "未齐套", "", ""]])
    assert not preview["can_confirm"]
    assert preview["write_context"] is None and isinstance(preview["expires_at"], str) and preview["expires_at"]
    (row_error,) = [message for row in preview["rows"] for message in row["errors"]]
    (deleted_error,) = [message for item in preview["deleted"] for message in item["errors"]]
    assert [item["before"]["business_code"] for item in preview["deleted"] if item["errors"]] == ["B1"]
    downloaded = client.get(BATCH_BASE + "/import-errors", query_string={"preview_ref": preview["preview_ref"]})
    assert sheet(downloaded, "批次导入问题.csv") == [
        STANDARD, ["3", "NEW-2", "这一行没有导入", row_error], ["", "B1", "整份没有导入", deleted_error]]

    # 仅库内待删批次受阻（文件行全部通过）：write_context 为 None 但顶层 expires_at 仍有值，问题单只列 B1 且行号留空。
    delete_only = _replace_preview(client, [[None, "723", "P1", 5, "2026-10-20", "普通", "未齐套", "", ""]])
    assert not delete_only["can_confirm"]
    assert delete_only["write_context"] is None and isinstance(delete_only["expires_at"], str) and delete_only["expires_at"]
    assert all(not row["errors"] for row in delete_only["rows"])
    delete_only_sheet = client.get(BATCH_BASE + "/import-errors", query_string={"preview_ref": delete_only["preview_ref"]})
    assert sheet(delete_only_sheet, "批次导入问题.csv") == [
        STANDARD, ["", "B1", "整份没有导入", deleted_error]]

    # 同作用域的批次导出票不能冒充导入预检票下载问题单；与过期/不存在票统一返回 409 snapshot_stale 与准确文案。
    expected_msg = "预检结果已过期，问题清单没有下载。请重新预检后再点「下载问题清单」。"
    export_preview = client.post(BATCH_BASE + "/export-preview", json={
        "selection": "filtered", "scope": {"snapshot_ref": list_data(client)["meta"]["snapshot_ref"]}})
    assert export_preview.status_code == 200, export_preview.get_json()
    foreign = client.get(BATCH_BASE + "/import-errors",
                         query_string={"preview_ref": export_preview.get_json()["data"]["export_ref"]})
    assert foreign.status_code == 409
    assert foreign.get_json()["error"]["code"] == "snapshot_stale"
    assert foreign.get_json()["error"]["message"] == expected_msg

    missing = client.get(BATCH_BASE + "/import-errors", query_string={"preview_ref": "0" * 32})
    assert missing.status_code == 409
    assert missing.get_json()["error"]["code"] == "snapshot_stale"
    assert missing.get_json()["error"]["message"] == expected_msg

    expire_contexts(client)
    expired = client.get(BATCH_BASE + "/import-errors", query_string={"preview_ref": preview["preview_ref"]})
    assert expired.status_code == 409, expired.get_json()
    assert expired.get_json()["error"]["code"] == "snapshot_stale"
    assert expired.get_json()["error"]["message"] == expected_msg
    assert "文件还没有导入" not in expired.get_json()["error"]["message"]


def test_route_problem_sheet_outputs_diagnostics_with_sequence_and_severity(client):
    """路线问题清单直接消费 route_summary.diagnostics 输出工序号、严重度与说明；仅警告的路线照旧可确认。"""
    seed = upload(client, "op_type", [("OT-C", "车削", "自制"), ("OT-X", "铣削", "自制"), ("OT-Z", "钻孔", "自制")])
    assert confirm(client, "op_type", seed, "followup-route-seed-ot").status_code == 200

    content = "图号,名称,工艺路线\r\nP-DUP,重复零件,10车削/20铣削/20钻孔\r\nP-MIX,混合诊断,10未知工种/20铣削/20钻孔\r\n"
    resp = client.post(
        BASE + "/process-files/route/preview",
        data={"file": (BytesIO(content.encode("utf-8-sig")), "route.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    preview = resp.get_json()["data"]
    assert not preview["can_confirm"]
    lines = sheet(issues("/process-files/route", preview["preview_ref"], client), "零件工艺路线导入问题.csv")
    assert lines[0] == STANDARD + ["出错的列", "工序号", "严重度"]
    assert not any("请按下面的逐条提示改好" in row[3] for row in lines[1:])
    assert ["2", "P-DUP", "这一行没有导入", "工序号20重复出现，未自动合并或丢弃。", "工艺路线", "20", "错误"] in lines[1:]
    mix_rows = [row for row in lines[1:] if row[1] == "P-MIX"]
    assert ["3", "P-MIX", "这一行没有导入", "工序号20重复出现，未自动合并或丢弃。", "工艺路线", "20", "错误"] in mix_rows
    assert any(row[5] == "10" and row[6] == "警告" for row in mix_rows)

    # 只有警告且可确认的路线照旧可确认。
    warn_only = "图号,名称,工艺路线\r\nP-WARN,仅警告零件,10未登记工种\r\n"
    warn_resp = client.post(
        BASE + "/process-files/route/preview",
        data={"file": (BytesIO(warn_only.encode("utf-8-sig")), "warn.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert warn_resp.status_code == 200, warn_resp.get_data(as_text=True)
    warn_preview = warn_resp.get_json()["data"]
    assert warn_preview["can_confirm"] is True
    assert any(d["severity"] == "warning" for d in warn_preview["rows"][0]["route_summary"]["diagnostics"])
    done = client.post(
        BASE + "/process-files/route/confirm",
        json={
            "request_key": "followup-route-warn-ok",
            "write_token": warn_preview["write_context"]["write_token"],
            "input": {"preview_ref": warn_preview["preview_ref"], "discard_group_refs": []},
        },
    )
    assert done.status_code == 200 and done.get_json()["result"] == "committed"


def test_hours_number_and_csv_enum_errors_avoid_inaccurate_hints(client):
    """工时定额填文字不再说不能填公式（带缓存公式仍可用）；五张资料/物料表 CSV 不再提示请照下拉选项填写。"""
    import openpyxl

    from tests.workbench.test_file_formula_cells import _book_bytes, _patched

    # 1) 建自制工种与零件工序供工时预检
    seed_ot = upload(client, "op_type", [("OT-H1", "车削", "自制")])
    assert confirm(client, "op_type", seed_ot, "followup-hours-seed-ot").status_code == 200
    route_resp = client.post(
        BASE + "/process-files/route/preview",
        data={
            "file": (BytesIO("图号,名称,工艺路线\r\nP-H1,工时零件,10车削\r\n".encode("utf-8-sig")), "r.csv"),
            "format": "csv",
            "mode": "upsert",
        },
        content_type="multipart/form-data",
    )
    r_prev = route_resp.get_json()["data"]
    assert client.post(
        BASE + "/process-files/route/confirm",
        json={
            "request_key": "followup-hours-seed-route",
            "write_token": r_prev["write_context"]["write_token"],
            "input": {"preview_ref": r_prev["preview_ref"], "discard_group_refs": []},
        },
    ).status_code == 200

    bad_hours = client.post(
        BASE + "/process-files/hours/preview",
        data={
            "file": (BytesIO("图号,工序,单件工时(h)\r\nP-H1,10,abc\r\n".encode("utf-8-sig")), "h.csv"),
            "format": "csv",
            "mode": "upsert",
        },
        content_type="multipart/form-data",
    )
    assert bad_hours.status_code == 200
    hours_msg = bad_hours.get_json()["data"]["rows"][0]["errors"][0]["message"]
    assert "公式" not in hours_msg

    # 带数值缓存的公式 =3/2 可以正常预检通过
    wb = openpyxl.Workbook()
    ws = wb.worksheets[0]
    ws.append(["图号", "工序", "单件工时(h)"])
    ws.append(["P-H1", 10, 0])
    cached_xlsx = _patched(_book_bytes(wb), "xl/worksheets/sheet1.xml", {"C2": "<c r=\"C2\"><f>3/2</f><v>1.5</v></c>"})
    ok_hours = client.post(
        BASE + "/process-files/hours/preview",
        data={"file": (BytesIO(cached_xlsx), "h.xlsx"), "format": "xlsx", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert ok_hours.status_code == 200 and ok_hours.get_json()["data"]["can_confirm"] is True

    # 2) 五张表（4 资源 + 物料）CSV 填错枚举时不含“请照下拉选项填写”
    enum_cases = (
        ("op_type", ("编号", "名称", "归属"), [("OT-BAD", "错归属", "乱填")]),
        ("machine", ("编号", "名称", "状态"), [("M-BAD", "错状态", "乱填")]),
        ("operator", ("编号", "名称", "状态"), [("O-BAD", "错状态", "乱填")]),
        ("supplier", ("编号", "名称", "状态", "默认周期"), [("S-BAD", "错状态", "乱填", "2")]),
        ("material", ("物料编号", "名称", "状态"), [("MAT-BAD", "错状态", "乱填")]),
    )
    for table, headers, rows in enum_cases:
        prev = upload(client, table, rows, headers=headers)
        assert not prev["can_confirm"], table
        msg = prev["rows"][0]["errors"][0]["message"]
        assert "请照下拉选项填写" not in msg, (table, msg)


def test_resource_and_material_field_errors_publish_column_keys_and_csv_labels(client):
    """五张资料和物料表的行错误给出文件列键，同票问题清单显示对应中文列名。"""
    import openpyxl

    from tests.workbench.material_actions_api_support import database
    from tests.workbench.test_file_formula_cells import _book_bytes

    def _upload_xlsx(table, headers, rows):
        prefix, _default_headers, _pair, _kept, extra, _column = CASES[table]
        wb = openpyxl.Workbook()
        ws = wb.worksheets[0]
        ws.append(list(headers))
        for r in rows:
            ws.append(list(r))
        content = _book_bytes(wb)
        resp = client.post(
            BASE + prefix + "/preview",
            data={"file": (BytesIO(content), table + ".xlsx"), "format": "xlsx", "mode": "upsert", **extra},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        return resp.get_json()["data"]

    def _assert_same_ticket(table, preview, expected_field, expected_label):
        from core.models.workbench_material_file import table_descriptor as material_table_descriptor

        assert preview["can_confirm"] is False, table
        row = preview["rows"][0]
        assert row["result"] == "rejected", (table, row)
        assert [err["field"] for err in row["errors"]] == [expected_field], (table, row["errors"])
        columns = material_table_descriptor()["columns"] if table == "material" else preview["columns"]
        columns_by_key = {col["key"]: col["label"] for col in columns}
        assert columns_by_key[expected_field] == expected_label, (table, columns_by_key)
        lines = sheet(issues(CASES[table][0], preview["preview_ref"], client), STEMS[table] + "导入问题.csv")
        assert lines[0] == STANDARD + ["出错的列"]
        assert lines[1:] == [["2", row["business_code"], "这一行没有导入", row["errors"][0]["message"], expected_label]], (table, lines)

    # 出口 1（resource/files.py）：工种、设备、人员数字备注，供应商缺默认周期
    _assert_same_ticket("op_type", _upload_xlsx("op_type", ("编号", "名称", "归属", "备注"), [["OT-NUM-R", "数备工种", "自制", 123]]), "remark", "备注")
    _assert_same_ticket("machine", _upload_xlsx("machine", ("编号", "名称", "状态", "备注"), [["M-NUM-R", "数备设备", "可用", 123]]), "remark", "备注")
    _assert_same_ticket("operator", _upload_xlsx("operator", ("编号", "名称", "状态", "备注"), [["O-NUM-R", "数备人员", "可用", 123]]), "remark", "备注")
    _assert_same_ticket("supplier", upload(client, "supplier", [("S-NODAYS", "缺周期厂", "可用", "")], headers=("编号", "名称", "状态", "默认周期")), "default_days", "默认周期")

    # 出口 2（material/files.py ValidationError）：物料非法负数库存与数字备注
    _assert_same_ticket("material", upload(client, "material", [("MAT-NEG", "负库存料", "-1")], headers=("物料编号", "名称", "库存数量")), "stock_qty", "库存数量")
    _assert_same_ticket("material", _upload_xlsx("material", ("物料编号", "名称", "备注"), [["MAT-NUM-R", "数备料", 123]]), "remark", "备注")

    # 出口 3（material/files.py WorkbenchCommandRejected）：已引用物料修改单位
    seed_mat = upload(client, "material", [("MAT-LOCKED", "在用料", "kg")], headers=("物料编号", "名称", "单位"))
    assert seed_mat["can_confirm"] is True
    assert confirm(client, "material", seed_mat, "followup-seed-mat-locked-01").status_code == 200
    with database(client) as conn:
        conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P-LOCK', '锁定件')")
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date) "
            "VALUES ('B-LOCK', 'P-LOCK', '锁定件', 2, '2026-12-01')"
        )
        conn.execute("INSERT INTO BatchMaterials(batch_id, material_id, required_qty) VALUES ('B-LOCK', 'MAT-LOCKED', 5.0)")
        conn.commit()
    locked_preview = upload(client, "material", [("MAT-LOCKED", "g")], headers=("物料编号", "单位"))
    _assert_same_ticket("material", locked_preview, "unit", "单位")

    # 出口 4（resource/files.py ResourceColumnRejected）：四张资料表 7 处领域拒绝交出明确文件列键，且表单 409 信封维持 fields == []
    def _create_entity(kind, code, label, fields, key):
        token = client.get(BASE + "/entities/" + kind).get_json()["data"]["create_context"]["write_token"]
        resp = client.post(
            BASE + "/entities/" + kind + "/create",
            json={"request_key": key, "write_token": token, "input": {"business_code": code, "label": label, "fields": fields}},
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        return resp.get_json()["data"]["entity_ref"]

    _create_entity("op_type", "OT-EXT-R3", "外协工种", {"category": "external"}, "r3-seed-ot-ext-0001")
    _create_entity("op_type", "OT-INT-R3", "自制工种", {"category": "internal"}, "r3-seed-ot-int-0001")
    both_ref = _create_entity("op_type", "OT-BOTH-R3", "通用工种", {"category": "both"}, "r3-seed-ot-both-001")
    _create_entity("machine_group", "MG-OFF-R3", "停用设备组", {"status": "inactive"}, "r3-seed-mg-off-0001")
    _create_entity(
        "shift_profile",
        "SP-OFF-R3",
        "停用班次",
        {
            "status": "inactive",
            "anchor_date": "2026-09-09",
            "cycle_days": 1,
            "pattern": [{"day_offset": 0, "is_rest": False, "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}]}],
        },
        "r3-seed-sp-off-0001",
    )
    bind_both = upload(client, "machine", [("D-1", "", "", "OT-BOTH-R3")], headers=("编号", "名称", "状态", "可做工种编号"))
    assert bind_both["can_confirm"] is True
    assert confirm(client, "machine", bind_both, "r3-bind-ot-both-0001").status_code == 200

    _assert_same_ticket("operator", upload(client, "operator", [("O-EXT-SK", "外协技工", "可用", "OT-EXT-R3")], headers=("编号", "名称", "状态", "技能工种编号")), "skill_codes", "技能工种编号")
    _assert_same_ticket("operator", upload(client, "operator", [("O-OFF-SP", "停班人员", "可用", "SP-OFF-R3")], headers=("编号", "名称", "状态", "班次编号")), "shift_profile_code", "班次编号")
    _assert_same_ticket("machine", upload(client, "machine", [("M-EXT-OT", "外协机台", "可用", "OT-EXT-R3")], headers=("编号", "名称", "状态", "可做工种编号")), "op_type_codes", "可做工种编号")
    _assert_same_ticket("machine", upload(client, "machine", [("M-OFF-GRP", "停组机台", "可用", "MG-OFF-R3")], headers=("编号", "名称", "状态", "设备组编号")), "group_code", "设备组编号")
    _assert_same_ticket("supplier", upload(client, "supplier", [("S-INT-OT", "自制料厂", "可用", "2", "OT-INT-R3")], headers=("编号", "名称", "状态", "默认周期", "外协工种编号")), "op_type_codes", "外协工种编号")
    _assert_same_ticket("op_type", upload(client, "op_type", [("OT-BAD-MODE", "错策略工种", "自制", "合并设置")], headers=("编号", "名称", "归属", "外协周期策略")), "default_merge_mode", "外协周期策略")
    _assert_same_ticket("op_type", upload(client, "op_type", [("OT-BOTH-R3", "", "自制")], headers=("编号", "名称", "归属")), "category", "归属")

    # 表单入口走同一领域拒绝（ResourceColumnRejected）时，公开 409 错误信封保持 code == constraint_conflict 且 fields == [] 不变。
    ot_token = client.get(BASE + "/entities/op_type").get_json()["data"]["create_context"]["write_token"]
    form_mode = client.post(
        BASE + "/entities/op_type/create",
        json={
            "request_key": "r3-form-mode-conflict-1",
            "write_token": ot_token,
            "input": {"business_code": "OT-FORM-MODE", "label": "表单错策略", "fields": {"category": "internal", "default_merge_mode": "merged"}},
        },
    )
    assert form_mode.status_code == 409, form_mode.get_data(as_text=True)
    mode_err = form_mode.get_json()["error"]
    assert mode_err["code"] == "constraint_conflict" and mode_err["fields"] == []

    both_token = client.get(BASE + "/entities/op_type/" + both_ref).get_json()["data"]["write_context"]["write_token"]
    form_cat = client.post(
        BASE + "/entities/op_type/" + both_ref + "/update",
        json={
            "request_key": "r3-form-cat-conflict-01",
            "write_token": both_token,
            "input": {"fields": {"category": "internal"}},
        },
    )
    assert form_cat.status_code == 409, form_cat.get_data(as_text=True)
    cat_err = form_cat.get_json()["error"]
    assert cat_err["code"] == "constraint_conflict" and cat_err["fields"] == []
