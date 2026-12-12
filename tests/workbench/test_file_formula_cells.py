"""XLSX 公式格按 Excel 保存的计算结果读：有结果的当普通值导入，没保存结果的在实际导入的那张表上定位报格错误。

只读第一张数据表；说明页等其余工作表里的公式不影响导入。缓存下来的错误值（如 #DIV/0!）照旧是格错误。
"""

import re
from io import BytesIO
from zipfile import ZipFile

import openpyxl

from core.errors import ValidationError
from core.services.workbench.facts.file_source import source_rows
from core.services.workbench.material.file_codec import read_material_file

_MATERIAL_HEADERS = ["物料编号", "名称", "库存数量", "备注"]


def _error(message, row=1, field="file"):
    return ValidationError(message, field=field, details={"row": row})


def _book_bytes(book):
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def _patched(content, part, cells):
    """把 ``part`` 里坐标为 ``cells`` 键的格子整格换成给定的 XML，模拟 Excel 保存下来的公式格。"""
    output = BytesIO()
    with ZipFile(BytesIO(content)) as source, ZipFile(output, "w") as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == part:
                xml = data.decode("utf-8")
                for coordinate, replacement in cells.items():
                    xml, count = re.subn('<c r="' + coordinate + '"[^>]*>.*?</c>', replacement, xml, count=1)
                    assert count == 1, coordinate
                data = xml.encode("utf-8")
            target.writestr(item, data)
    return output.getvalue()


def _material_book(*rows):
    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(_MATERIAL_HEADERS)
    for row in rows:
        sheet.append(list(row))
    return book


def test_formula_cells_with_saved_results_import_as_plain_values():
    """Excel 保存的公式结果（数值、文字）按普通值导入；结果是空文字的公式格就是空格子，留空保持原样。"""
    content = _patched(_book_bytes(_material_book(["MAT-F1", "名称", 0, "x"], ["MAT-F2", "名称", 0, "x"])),
                       "xl/worksheets/sheet1.xml", {
                           "C2": '<c r="C2"><f>2*3</f><v>6</v></c>',
                           "D2": '<c r="D2" t="str"><f>"常"&amp;"备"</f><v>常备</v></c>',
                           "C3": '<c r="C3"><f>1/4</f><v>0.25</v></c>',
                           "D3": '<c r="D3" t="str"><f>IF(1&gt;2,"x","")</f><v></v></c>',
                       })
    rows, _notices = read_material_file(content, "xlsx")
    assert [(row["values"], row["errors"]) for row in rows] == [
        ({"business_code": "MAT-F1", "label": "名称", "stock_qty": 6, "remark": "常备"}, []),
        ({"business_code": "MAT-F2", "label": "名称", "stock_qty": 0.25}, []),
    ]


def test_formula_without_saved_result_is_a_located_cell_error_and_saved_errors_stay_errors():
    """没保存计算结果的公式格（openpyxl 等工具写的公式、或 <v> 缺失）按物理坐标报格错误；第 3 行空着也不错位。
    缓存下来的错误值仍是格错误。"""
    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(_MATERIAL_HEADERS)
    sheet.append(["MAT-F1", "名称", "=1+1", "x"])
    sheet.cell(4, 1, "MAT-F3")
    sheet.cell(4, 2, "名称")
    sheet.cell(4, 3, 0)
    sheet.cell(4, 4, "x")
    content = _patched(_book_bytes(book), "xl/worksheets/sheet1.xml", {
        "D4": '<c r="D4" t="str"><f>A4</f></c>',
        "C4": '<c r="C4" t="e"><f>1/0</f><v>#DIV/0!</v></c>',
    })
    rows = list(source_rows(content, "xlsx", {}, error=_error))
    assert [(number, sorted(errors)) for number, _values, errors in rows] == [(1, []), (2, [2]), (3, []), (4, [2, 3])]
    (_n2, values2, errors2), (_n4, _values4, errors4) = rows[1], rows[3]
    assert values2[2] is None and "没有保存计算结果" in errors2[2]
    assert "没有保存计算结果" in errors4[3]
    assert "错误值" in errors4[2] and "公式" not in errors4[2]
    material, _notices = read_material_file(content, "xlsx")
    assert [[(error["field"], "没有保存计算结果" in error["message"]) for error in row["errors"]] for row in material] == [
        [("stock_qty", True)], [("stock_qty", False), ("remark", True)]]


def test_only_the_imported_sheet_is_checked_for_formulas_without_saved_results():
    """说明页里没保存结果的公式不影响导入；数据表按 workbook.xml 第一张表经关系文件定位，不按部件文件名猜。"""
    book = _material_book(["MAT-F1", "名称", 1, "x"])
    book.create_sheet("说明").append(["=1+1", "=A1*2"])
    plain = _book_bytes(book)
    rows, _notices = read_material_file(plain, "xlsx")
    assert [(row["values"]["business_code"], row["errors"]) for row in rows] == [("MAT-F1", [])]

    # 把第二个部件排成第一张表：导入的是 sheet2.xml，它里面没保存结果的公式要报；sheet1.xml 变成第二张，不再看。
    book = openpyxl.Workbook()
    book.worksheets[0].append(["=1+1"])
    data = book.create_sheet("数据")
    data.append(_MATERIAL_HEADERS)
    data.append(["MAT-F2", "名称", "=2+2", "x"])
    reordered = BytesIO()
    with ZipFile(BytesIO(_book_bytes(book))) as source, ZipFile(reordered, "w") as target:
        for item in source.infolist():
            part = source.read(item.filename)
            if item.filename == "xl/workbook.xml":
                xml = part.decode("utf-8")
                sheets = re.findall(r"<sheet [^>]*/>", xml)
                assert len(sheets) == 2
                xml = xml.replace(sheets[0] + sheets[1], sheets[1] + sheets[0])
                part = xml.encode("utf-8")
            target.writestr(item, part)
    rows, _notices = read_material_file(reordered.getvalue(), "xlsx")
    assert [(row["values"]["business_code"], [error["field"] for error in row["errors"]]) for row in rows] == [
        ("MAT-F2", ["stock_qty"])]
    assert "没有保存计算结果" in rows[0]["errors"][0]["message"]


def test_readonly_cell_error_still_counts_as_filled_across_all_five_file_families():
    """只读格放没缓存公式或非法日期格式时仍算实际填写过（保留只读列提醒），可写格的格错照旧按行拒绝。"""
    from core.services.workbench.facts.file_codec import read_resource_file
    from core.services.workbench.resource.calendar_files.file_codec import read_calendar_file
    from core.services.workbench.resource.relation_files.file_codec import read_relation_file

    def _xlsx_with_cells(headers, row_values, formats=None):
        book = openpyxl.Workbook()
        sheet = book.worksheets[0]
        sheet.append(list(headers))
        sheet.append(list(row_values))
        for col_idx, fmt in (formats or {}).items():
            sheet.cell(2, col_idx).number_format = fmt
        return _book_bytes(book)

    # 1) 资源：只读列「原设备授权（只读）」放未缓存公式、「技能已声明（只读）」放仅星期日期格式；可写列「备注」放未缓存公式照旧拒。
    res_bytes = _xlsx_with_cells(
        ["编号", "名称", "状态", "技能工种编号", "技能已声明（只读）", "原设备授权（只读）", "备注"],
        ["OP-RO", "张三", "可用", "清除", 46000, "=1+1", "=2+2"],
        formats={5: "dddd"},
    )
    res_rows, _ = read_resource_file("operator", res_bytes, "xlsx")
    assert "skills_declared" in res_rows[0]["values"] and res_rows[0]["values"]["skills_declared"] is None
    assert "machine_authorizations" in res_rows[0]["values"] and res_rows[0]["values"]["machine_authorizations"] is None
    assert [err["field"] for err in res_rows[0]["errors"]] == ["remark"]

    # 2) 物料：只读列「创建时间」放未缓存公式，不报错且保留在 values 里。
    mat_bytes = _xlsx_with_cells(["物料编号", "名称", "创建时间"], ["MAT-RO", "圆钢", "=1+1"])
    mat_rows, _ = read_material_file(mat_bytes, "xlsx")
    assert "created_at" in mat_rows[0]["values"] and mat_rows[0]["values"]["created_at"] is None
    assert mat_rows[0]["errors"] == []

    # 3) 人机关系：只读列「人员姓名（只读）」放未缓存公式。
    rel_bytes = _xlsx_with_cells(["工号", "设备编号", "人员姓名（只读）"], ["OP-1", "M-1", "=1+1"])
    rel_rows, _ = read_relation_file("operator_machine", rel_bytes, "xlsx")
    assert "operator_label" in rel_rows[0]["values"] and rel_rows[0]["values"]["operator_label"] is None
    assert rel_rows[0]["errors"] == []

    # 4) 全局日历：只读列「可排工时（小时）（只读）」放未缓存公式。
    cal_bytes = _xlsx_with_cells(["日期", "类型", "可排工时（小时）（只读）"], ["2026-10-01", "工作日", "=1+1"])
    cal_rows, _ = read_calendar_file("work_calendar", cal_bytes, "xlsx")
    assert "shift_hours" in cal_rows[0]["values"] and cal_rows[0]["values"]["shift_hours"] is None
    assert cal_rows[0]["errors"] == []

    # 5) 个人日历：只读列「人员姓名（只读）」放仅星期格式数字。
    op_cal_bytes = _xlsx_with_cells(
        ["工号", "日期", "人员姓名（只读）"], ["OP-1", "2026-10-01", 46000], formats={3: "dddd"}
    )
    op_cal_rows, _ = read_calendar_file("operator_calendar", op_cal_bytes, "xlsx")
    assert "operator_label" in op_cal_rows[0]["values"] and op_cal_rows[0]["values"]["operator_label"] is None
    assert op_cal_rows[0]["errors"] == []


def test_operator_skills_three_state_export_roundtrip_and_legacy_import(app_client):
    """人员技能三态导出（未声明=空格、明确无技能=清除、有技能=列表）、删后重建、只读格错不改写与旧文件新增兼容。"""
    import csv
    from io import StringIO

    base = "/api/workbench/v1"

    def _upload(kind, content, fmt, extra=None):
        resp = app_client.post(
            base + "/imports/" + kind + "/preview",
            data={"file": (BytesIO(content), kind + "." + fmt), "format": fmt, "mode": "upsert", **(extra or {})},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        return resp.get_json()["data"]

    def _confirm(kind, preview, key):
        resp = app_client.post(
            base + "/imports/" + kind + "/confirm",
            json={
                "request_key": key,
                "write_token": preview["write_context"]["write_token"],
                "input": {"preview_ref": preview["preview_ref"]},
            },
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        return resp.get_json()

    def _csv_bytes(headers, rows):
        buf = StringIO(newline="")
        csv.writer(buf, lineterminator="\r\n").writerows([headers, *rows])
        return buf.getvalue().encode("utf-8-sig")

    def _xlsx_bytes(headers, rows, formats=None):
        book = openpyxl.Workbook()
        sheet = book.worksheets[0]
        sheet.append(list(headers))
        for r in rows:
            sheet.append(list(r))
        for (r_idx, c_idx), fmt in (formats or {}).items():
            sheet.cell(r_idx, c_idx).number_format = fmt
        return _book_bytes(book)

    def _operators_map():
        resp = app_client.get(base + "/entities/operator", query_string={"size": 200})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        return body["meta"]["snapshot_ref"], {
            item["business_code"]: (
                item["ref"],
                item["relationships"]["skills_declared"],
                sorted(s["business_code"] for s in item["relationships"]["skills"]),
            )
            for item in body["data"]["entities"]
        }

    # 1) 建自制工种 OT-3S 与三态人员：OP-U（未声明）、OP-E（明确无技能）、OP-S（有技能 OT-3S）。
    ot_prev = _upload("op_type", _csv_bytes(["编号", "名称", "归属"], [["OT-3S", "车削3S", "自制"]]), "csv", {"category": "internal"})
    _confirm("op_type", ot_prev, "io1-three-state-seed-ot-01")
    op_prev = _upload(
        "operator",
        _csv_bytes(
            ["编号", "名称", "状态", "技能工种编号"],
            [["OP-U", "未声明甲", "可用", ""], ["OP-E", "空技能乙", "可用", "清除"], ["OP-S", "有技能丙", "可用", "OT-3S"]],
        ),
        "csv",
    )
    _confirm("operator", op_prev, "io1-three-state-seed-ops-01")
    snap, ops = _operators_map()
    assert {k: (v[1], v[2]) for k, v in ops.items()} == {
        "OP-U": (False, []),
        "OP-E": (True, []),
        "OP-S": (True, ["OT-3S"]),
    }

    # 2) 导出 CSV 与 XLSX：未声明必须写出真正的空格子（既不是 \N 也不是 清除，CSV 不带撇）。
    exp_prev = app_client.post(
        base + "/exports/operator/preview",
        json={"selection": "all", "scope": {}, "page_size": 200, "snapshot_ref": snap},
    )
    assert exp_prev.status_code == 200, exp_prev.get_data(as_text=True)
    export_ref = exp_prev.get_json()["data"]["export_ref"]
    exported = {}
    for fmt in ("csv", "xlsx"):
        dl = app_client.get(base + "/exports/operator", query_string={"export_ref": export_ref, "format": fmt})
        assert dl.status_code == 200, dl.get_data(as_text=True)
        exported[fmt] = dl.data

    csv_rows = list(csv.reader(StringIO(exported["csv"].decode("utf-8-sig"))))
    skill_col = csv_rows[0].index("技能工种编号")
    decl_col = csv_rows[0].index("技能已声明（只读）")
    csv_by_code = {r[0].lstrip("'"): r for r in csv_rows[1:]}
    assert csv_by_code["OP-U"][skill_col] == ""
    assert csv_by_code["OP-U"][decl_col] == "'否"
    assert csv_by_code["OP-E"][skill_col] == "'清除"
    assert csv_by_code["OP-S"][skill_col] == "'OT-3S"

    wb = openpyxl.load_workbook(BytesIO(exported["xlsx"]))
    ws = wb.worksheets[0]
    xlsx_by_code = {r[0].value: [c.value for c in r] for r in ws.iter_rows(min_row=2)}
    wb.close()
    assert xlsx_by_code["OP-U"][skill_col] is None
    assert xlsx_by_code["OP-U"][decl_col] == "否"
    assert xlsx_by_code["OP-E"][skill_col] == "清除"
    assert xlsx_by_code["OP-S"][skill_col] == "OT-3S"

    # 3) 原样回导 CSV & XLSX 均 unchanged。
    for fmt in ("csv", "xlsx"):
        rt = _upload("operator", exported[fmt], fmt)
        assert {r["business_code"]: r["result"] for r in rt["rows"]} == {"OP-U": "unchanged", "OP-E": "unchanged", "OP-S": "unchanged"}, fmt

    # 3b) 新版导出文件只把未声明人员 OP-U 的「技能工种编号」改为「清除」、保留只读格「否」：
    #     CSV & XLSX 均维持 unchanged（仍未声明）；真正清空只读格或删列再填「清除」才更新为明确无技能。
    edited_csv_rows = [list(row) for row in csv_rows]
    for row in edited_csv_rows[1:]:
        if row[0].lstrip("'") == "OP-U":
            row[skill_col] = "'清除"
    buf = StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(edited_csv_rows)
    only_writable_csv = buf.getvalue().encode("utf-8-sig")

    wb_edit = openpyxl.load_workbook(BytesIO(exported["xlsx"]))
    ws_edit = wb_edit.worksheets[0]
    for row_cells in ws_edit.iter_rows(min_row=2):
        if row_cells[0].value == "OP-U":
            row_cells[skill_col].value = "清除"
    only_writable_xlsx = _book_bytes(wb_edit)

    for fmt, edited_bytes in (("csv", only_writable_csv), ("xlsx", only_writable_xlsx)):
        prev_keep = _upload("operator", edited_bytes, fmt)
        assert prev_keep["can_confirm"] is True, fmt
        assert {r["business_code"]: r["result"] for r in prev_keep["rows"]} == {
            "OP-U": "unchanged",
            "OP-E": "unchanged",
            "OP-S": "unchanged",
        }, fmt

    for fmt, declare_bytes in (
        (
            "csv",
            _csv_bytes(
                ["编号", "名称", "状态", "技能工种编号", "技能已声明（只读）"],
                [["OP-U", "未声明甲", "可用", "'清除", ""]],
            ),
        ),
        (
            "xlsx",
            _xlsx_bytes(
                ["编号", "名称", "状态", "技能工种编号"],
                [["OP-U", "未声明甲", "可用", "清除"]],
            ),
        ),
    ):
        prev_decl = _upload("operator", declare_bytes, fmt)
        assert prev_decl["can_confirm"] is True, fmt
        row_u = prev_decl["rows"][0]
        assert row_u["result"] == "update", fmt
        assert row_u["changes"] == {"skills_declared": {"before": False, "after": True}}, fmt

    # 3c) 人员表描述：可写列写清如何把已有未登记人员明确登记为无技能，只读列与通用规则不限定“仅旧文件”，不用禁用词“清空”。
    from core.models.workbench_resource_file import table_descriptor

    op_desc = table_descriptor("operator")
    by_key = {col["key"]: col for col in op_desc["columns"]}
    assert "技能已声明（只读）" in by_key["skill_codes"]["value_hint"]
    assert "删除该列" in by_key["skill_codes"]["value_hint"]
    assert "清空" not in by_key["skill_codes"]["value_hint"]
    assert "仅导入旧文件" not in by_key["skills_declared"]["value_hint"]
    assert "仅旧文件" not in by_key["skills_declared"]["value_hint"]
    assert "清空" not in by_key["skills_declared"]["value_hint"]
    rules_text = "\n".join(op_desc["general_rules"])
    assert "仅旧文件" not in rules_text
    assert "留空保持，填清除表示移除全部" not in rules_text
    assert "技能已声明（只读）" in rules_text

    # 4) 已有未声明人员：旧格式「清除 + 只读占位改为未缓存公式 / 仅星期日期」仍保持 unchanged；授权参考列放未缓存公式不丢提醒。
    for idx, content in enumerate(
        (
            _xlsx_bytes(
                ["编号", "名称", "状态", "技能工种编号", "技能已声明（只读）", "原设备授权（只读）"],
                [["OP-U", "未声明甲", "可用", "清除", "=1+1", "=2+2"]],
            ),
            _xlsx_bytes(
                ["编号", "名称", "状态", "技能工种编号", "技能已声明（只读）", "原设备授权（只读）"],
                [["OP-U", "未声明甲", "可用", "清除", 46000, "=2+2"]],
                formats={(2, 5): "dddd"},
            ),
        ),
        1,
    ):
        prev = _upload("operator", content, "xlsx")
        assert prev["can_confirm"] is True
        assert prev["rows"][0]["result"] == "unchanged"
        assert "machine_authorizations" in prev["rows"][0]["reference_fields"]
        _confirm("operator", prev, f"io1-three-state-ro-err-{idx:02d}")
        _, ops_after = _operators_map()
        assert ops_after["OP-U"][1] is False

    # 5) 同库删后重建（CSV & XLSX 两种格式）：三态完整保真。
    for fmt in ("csv", "xlsx"):
        cur_snap, cur_ops = _operators_map()
        bulk_prev = app_client.post(
            base + "/entities/operator/bulk-preview",
            json={"action": "delete", "refs": [v[0] for v in cur_ops.values()], "scope": {}, "page_size": 200, "snapshot_ref": cur_snap},
        )
        assert bulk_prev.status_code == 200, bulk_prev.get_data(as_text=True)
        bp = bulk_prev.get_json()["data"]
        bulk_ok = app_client.post(
            base + "/entities/operator/bulk-confirm",
            json={
                "request_key": "io1-three-state-bulk-del-" + fmt,
                "write_token": bp["write_context"]["write_token"],
                "input": {"preview_ref": bp["preview_ref"]},
            },
        )
        assert bulk_ok.status_code == 200, bulk_ok.get_data(as_text=True)

        re_prev = _upload("operator", exported[fmt], fmt)
        assert re_prev["can_confirm"] is True
        assert {r["business_code"]: r["result"] for r in re_prev["rows"]} == {"OP-U": "new", "OP-E": "new", "OP-S": "new"}
        _confirm("operator", re_prev, "io1-three-state-reimport-" + fmt)
        _, rebuilt = _operators_map()
        assert {k: (v[1], v[2]) for k, v in rebuilt.items()} == {
            "OP-U": (False, []),
            "OP-E": (True, []),
            "OP-S": (True, ["OT-3S"]),
        }, fmt

    # 6) 旧文件（「清除 + 只读占位」）导入到不存在的人员（CSV & XLSX）：
    #    占位=否 -> 未声明；占位=是 -> 明确无技能；占位格错 -> 未声明；无占位/清空占位 -> 明确无技能。
    legacy_csv = _csv_bytes(
        ["编号", "名称", "状态", "技能工种编号", "技能已声明（只读）"],
        [
            ["LEG-C-NO", "旧CSV否", "可用", "'清除", "'否"],
            ["LEG-C-YES", "旧CSV是", "可用", "'清除", "'是"],
            ["LEG-C-BLANK", "旧CSV空", "可用", "'清除", ""],
        ],
    )
    leg_c_prev = _upload("operator", legacy_csv, "csv")
    assert leg_c_prev["can_confirm"] is True
    _confirm("operator", leg_c_prev, "io1-three-state-legacy-csv-01")

    legacy_xlsx = _patched(
        _xlsx_bytes(
            ["编号", "名称", "状态", "技能工种编号", "技能已声明（只读）"],
            [
                ["LEG-X-NO", "旧XLSX否", "可用", "清除", "否"],
                ["LEG-X-YES", "旧XLSX是", "可用", "清除", "是"],
                ["LEG-X-FML", "旧XLSX公式", "可用", "清除", "=1+1"],
                ["LEG-X-DATE", "旧XLSX星期", "可用", "清除", 46000],
                ["LEG-X-ERR", "旧XLSX错误值", "可用", "清除", "placeholder"],
                ["LEG-X-BLANK", "旧XLSX空", "可用", "清除", None],
            ],
            formats={(5, 5): "dddd"},
        ),
        "xl/worksheets/sheet1.xml",
        {"E6": '<c r="E6" t="e"><f>1/0</f><v>#DIV/0!</v></c>'},
    )
    leg_x_prev = _upload("operator", legacy_xlsx, "xlsx")
    assert leg_x_prev["can_confirm"] is True
    _confirm("operator", leg_x_prev, "io1-three-state-legacy-xlsx-01")

    _, final_ops = _operators_map()
    assert final_ops["LEG-C-NO"][1] is False
    assert final_ops["LEG-C-YES"][1] is True
    assert final_ops["LEG-C-BLANK"][1] is True
    assert final_ops["LEG-X-NO"][1] is False
    assert final_ops["LEG-X-YES"][1] is True
    assert final_ops["LEG-X-FML"][1] is False
    assert final_ops["LEG-X-DATE"][1] is False
    assert final_ops["LEG-X-ERR"][1] is False
    assert final_ops["LEG-X-BLANK"][1] is True
