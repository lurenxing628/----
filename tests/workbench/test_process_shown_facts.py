"""工艺预检与详情显示的是实际存着的事实：路线文件原样或换写法回导也逐道交出与路线表单同一套明细，且不按当前词典重读已存原文；
路线文件只说有没有批次引用；文件错行只报真错的那一格；已删除的工序只作历史陈列，不进当前办理清单。"""

from core.services.workbench.process.file_codec import decode_process_file
from tests.workbench.process_file_api_support import file_api_fixture
from tests.workbench.process_stage_api_support import BASE, PART, success
from tests.workbench.test_process_pending_choices import (
    _create_resource,
    _pending_by_sequence,
    _pending_catalog,
    _route,
    _route_preview,
    _second_supplier,
    _update_resource,
)
from tests.workbench.test_process_ticket_batch_scope import _create_batch

_file_api_fixture = file_api_fixture

_EMPTY_PART = "PROC-002"
_SHOWN_OPERATION = ("source_suggestion", "supplier_label", "external_days", "basis", "pending", "issues")


def _exported_route(api, code):
    """系统导出文件里这个零件的路线写法（逐道“序号: 名称”，与原文不同但同义）。"""
    _, _, download = api.export("route", selection="explicit", refs=[api.ref(code=code)])
    decoded, _ = decode_process_file("route", download.data, "csv")
    [row] = decoded
    return row["values"]["route_raw"]


def _echoes(api, code):
    """回导已存路线的两种写法：原文，以及系统导出的同义写法。"""
    stored = api.rows("Parts", "part_no=?", (code,))[0]["route_raw"]
    exported = _exported_route(api, code)
    assert exported != stored
    return stored, exported


def _route_row(api, code, text):
    preview = api.preview_rows("route", [{"business_code": code, "route_raw": text}])
    assert preview["data"]["can_confirm"], preview
    [row] = preview["data"]["rows"]
    return preview, row


def _shown(form):
    return [{key: op[key] for key in _SHOWN_OPERATION} for op in form["operations"]]


def test_echoing_the_saved_route_shows_every_operation_as_the_form_does_and_writes_nothing(file_api):
    """录入后分别回导原文与导出写法：都不写入，都逐道交出待选原因，与同一时刻的路线表单一致。"""
    _pending_catalog(file_api)
    file_api.confirm("route_confirm", _route("10热处理20调质30发黑"), _EMPTY_PART)
    before = file_api.preserved()
    for text in _echoes(file_api, _EMPTY_PART):
        form = _route_preview(file_api, text, _EMPTY_PART)
        preview, row = _route_row(file_api, _EMPTY_PART, text)
        summary = row["route_summary"]
        assert row["result"] == "unchanged" and row["changes"] == {}
        assert [(item["sequence"], item["change"], item["before"], item["after"]) for item in summary["differences"]] == [
            (10, "retained", "热处理", "热处理"), (20, "retained", "调质", "调质"), (30, "retained", "发黑", "发黑")]
        assert [item["operation"] for item in summary["differences"]] == _shown(form)
        assert {item["sequence"]: item["operation"]["pending"]["code"] for item in summary["differences"]} == {
            10: "supplier_choice_required", 20: "source_choice_required", 30: "no_supplier_available"}
        assert {item["sequence"]: item["operation"]["pending"] for item in summary["differences"]} == \
            _pending_by_sequence(form["operations"])
        assert (summary["counts"], summary["diagnostics"], summary["can_confirm_route"]) == (
            form["counts"], form["diagnostics"], True)
        receipt = success(file_api.file_post("route", "confirm", file_api.file_body(preview)))
        assert receipt["result"] == "unchanged"
        assert file_api.preserved() == before


def test_echoing_the_saved_route_shows_a_deactivated_supplier_and_survives_its_rename(file_api):
    """停用已选供应商后回导：逐道明细里看得到供应商失效与合并段失效；只给它改名，原票照样能确认且零写入。"""
    _second_supplier(file_api)
    _update_resource(file_api, "supplier", "PROC-S", {"fields": {"status": "inactive"}})
    for text in _echoes(file_api, PART):
        form = _route_preview(file_api, text)
        preview, row = _route_row(file_api, PART, text)
        shown = next(item["operation"] for item in row["route_summary"]["differences"] if item["sequence"] == 20)
        name = file_api.rows("Suppliers", "supplier_id='PROC-S'")[0]["name"]
        assert shown["pending"] is None and shown["supplier_label"] == name
        assert {"supplier_invalid", "external_group_supplier_invalid"} <= {issue["code"] for issue in shown["issues"]}
        assert [item["operation"] for item in row["route_summary"]["differences"]] == _shown(form)
        assert row["route_summary"]["diagnostics"] == form["diagnostics"]

        _update_resource(file_api, "supplier", "PROC-S", {"label": name + "（改名）"})
        before = file_api.preserved()
        receipt = success(file_api.file_post("route", "confirm", file_api.file_body(preview)))
        assert receipt["result"] == "unchanged"
        assert file_api.preserved() == before


def test_echoing_the_saved_text_is_not_read_again_against_op_types_registered_since(file_api):
    """先登记“面铣”保存 104面铣，再登记“4面铣”：原文回导仍是不变、不报歧义，逐道明细照已存模板给出。"""
    _create_resource(file_api, "op_type", "OP-MILL", "面铣", {"category": "internal"})
    file_api.confirm("route_confirm", _route("104面铣"), _EMPTY_PART)
    _create_resource(file_api, "op_type", "OP-MILL4", "4面铣", {"category": "internal"})
    before = file_api.preserved()
    preview, row = _route_row(file_api, _EMPTY_PART, "104面铣")
    assert row["result"] == "unchanged" and row["errors"] == []
    summary = row["route_summary"]
    assert summary["can_confirm_route"] and summary["diagnostics"] == []
    assert [(item["sequence"], item["change"], item["after"]) for item in summary["differences"]] == [
        (104, "retained", "面铣")]
    assert success(file_api.file_post("route", "confirm", file_api.file_body(preview)))["result"] == "unchanged"
    assert file_api.preserved() == before


def test_a_text_correction_is_told_apart_from_a_plain_retention_in_the_route_file(file_api):
    """文件只把第 30 道改成未登记的现场写法：仅更正文字，绑定、定额与章原样保留。"""
    before = file_api.rows("PartOperations", "part_no=? AND seq=30", (PART,))[0]
    part = file_api.rows("Parts", "part_no=?", (PART,))[0]
    preview, row = _route_row(file_api, PART, "10车削20热处理30终检")
    assert [(item["sequence"], item["change"]) for item in row["route_summary"]["differences"]] == [
        (10, "retained"), (20, "retained"), (30, "text_corrected")]
    assert success(file_api.file_post("route", "confirm", file_api.file_body(preview)))["result"] == "committed"
    after = file_api.rows("PartOperations", "part_no=? AND seq=30", (PART,))[0]
    assert after["op_type_name"] == "终检"
    assert {**after, "op_type_name": None, "updated_at": None} == {**before, "op_type_name": None, "updated_at": None}
    stamps = ("route_confirmed_at", "source_confirmed_at", "hours_confirmed_at")
    assert {key: file_api.rows("Parts", "part_no=?", (PART,))[0][key] for key in stamps} == {key: part[key] for key in stamps}


def test_route_file_rows_tell_whether_batches_use_the_part_and_bulk_delete_still_counts_them(file_api):
    """同图号两批：路线文件只说“已有批次引用”，不报个数；零件批量删除仍给出真实处数。"""
    _create_batch(file_api, PART, "SHOWN-SECOND")
    preview = file_api.preview_rows("route", [{"business_code": PART, "label": "改名一"},
                                              {"business_code": _EMPTY_PART, "label": "改名二"},
                                              {"business_code": "FILE-NEW", "label": "新零件"}])
    rows = preview["data"]["rows"]
    assert [row["has_batch_reference"] for row in rows] == [True, False, False]
    assert all({"reference_count", "requires_confirmation"}.isdisjoint(row) for row in rows)
    # 没填路线、只改名称的行保持轻量，不带逐道明细。
    assert [row["route_summary"] for row in rows] == [None, None, None]

    listed = success(file_api.client.get(BASE + "/entities/part"))
    bulk = success(file_api.client.post(BASE + "/process/parts/bulk-preview", json={
        "refs": [file_api.ref()], "scope": {}, "snapshot_ref": listed["meta"]["snapshot_ref"]}))
    [row] = bulk["data"]["rows"]
    assert (row["result"], row["reference_count"]) == ("rejected", 2)


def test_file_rows_report_only_the_cells_that_are_wrong(file_api):
    """路线行只漏图号：认不出零件，原记录与批次引用都说不上；工时行只漏序号或只漏图号：认出的那一格照常交出。"""
    route_row, cleared = file_api.preview_rows("route", [{"label": "只填名称", "route_raw": "10车削"},
                                                         {"business_code": PART, "route_raw": None}])["data"]["rows"]
    assert (route_row["business_code"], route_row["before"], route_row["has_batch_reference"]) == (None, None, None)
    assert [error["field"] for error in route_row["errors"]] == ["business_code"]
    # 被拒的路线行同样只说有没有批次引用，不带批次个数与额外核对要求。
    assert (cleared["result"], cleared["has_batch_reference"]) == ("rejected", True)
    assert all({"reference_count", "requires_confirmation"}.isdisjoint(row) for row in (route_row, cleared))

    file_api.prepare()
    no_sequence, no_code = file_api.preview_rows("hours", [{"business_code": PART, "unit_hours": 2},
                                                          {"sequence": 10, "unit_hours": 2}])["data"]["rows"]
    assert (no_sequence["business_code"], no_sequence["sequence"]) == (PART, None)
    assert [error["field"] for error in no_sequence["errors"]] == ["sequence"]
    assert (no_code["business_code"], no_code["sequence"]) == (None, 10)
    assert [error["field"] for error in no_code["errors"]] == ["business_code"]
    assert no_sequence["before"] is None and no_code["before"] is None


def test_a_deleted_operation_is_history_not_a_current_gap(file_api):
    """删去一道未登记工种的工序后零件就绪：历史行保留序号、名称和停用状态，不再报缺项、不等人选；恢复时按恢复后的事实重新诊断。"""
    file_api.confirm("route_confirm", _route("10热处理20现场工序"), _EMPTY_PART)
    file_api.confirm("route_confirm", _route("10热处理"), _EMPTY_PART)
    detail = file_api.detail(_EMPTY_PART)["data"]
    assert detail["workflow"]["stage"] == "ready"
    assert set(detail["relationships"]["pending_counts"].values()) == {0}
    [history] = [row for row in detail["operations"] if row["status"] != "active"]
    assert (history["sequence"], history["label"], history["status"]) == (20, "现场工序", "deleted")
    assert (history["issues"], history["pending"]) == ([], None)
    assert all(row["issues"] == [] for row in detail["operations"])

    restored = _route_preview(file_api, "10热处理20现场工序", _EMPTY_PART)
    again = next(row for row in restored["operations"] if row["sequence"] == 20)
    assert again["pending"]["code"] == "op_type_required"
    assert {"source_unknown", "op_type_unbound"} <= {issue["code"] for issue in again["issues"]}
