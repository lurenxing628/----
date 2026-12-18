"""三类“留空等人选”的原因只产出一次：路线预检、路线文件、详情与列表按工序最终事实给出同一个待选原因；
归属保存会新建的外协段在预检里交代。"""

import uuid

from tests.workbench.process_file_api_support import file_api_fixture
from tests.workbench.process_stage_api_support import BASE, PART, success

_file_api_fixture = file_api_fixture

_PENDING_ROUTE = "10热处理20调质30发黑40未登记工序"
_PENDING_PART = "PROC-002"


def _create_resource(api, kind, code, label, fields, relationships=None):
    token = success(api.client.get(BASE + "/entities/" + kind))["data"]["create_context"]["write_token"]
    payload = {"business_code": code, "label": label, "fields": fields}
    if relationships is not None:
        payload["relationships"] = relationships
    return success(api.client.post(BASE + "/entities/" + kind + "/create", json={
        "request_key": "create-" + uuid.uuid4().hex, "write_token": token, "input": payload}))


def _update_resource(api, kind, code, payload):
    ref = api.ref(kind, code)
    token = success(api.client.get(BASE + "/entities/" + kind + "/" + ref))["data"]["write_context"]["write_token"]
    return success(api.client.post(BASE + "/entities/" + kind + "/" + ref + "/update", json={
        "request_key": "update-" + uuid.uuid4().hex, "write_token": token, "input": payload}))


def _second_supplier(api):
    _create_resource(api, "supplier", "PROC-S2", "第二热处理厂", {"default_days": 4.5},
                     {"op_type_refs": [api.ref("op_type", "PROC-EX")]})


def _pending_catalog(api):
    """热处理两家可承接，调质自制外协都可，发黑没有供应商承接。"""
    _second_supplier(api)
    _create_resource(api, "op_type", "PROC-BOTH", "调质", {"category": "both"})
    _create_resource(api, "op_type", "PROC-BLACK", "发黑", {"category": "external"})


def _route(text):
    return {"route": {"mode": "text", "route_raw": text}, "discard_group_refs": []}


def _route_preview(api, text, code=PART):
    body = {"mode": "text", "route_raw": text, "snapshot_ref": api.detail(code)["meta"]["snapshot_ref"]}
    return success(api.post("route-preview", body, code))["data"]


def _pending_by_sequence(operations):
    return {row["sequence"]: row["pending"] for row in operations}


def _codes(pending):
    return {seq: None if value is None else (value["code"], value["candidate_count"]) for seq, value in pending.items()}


_EXPECTED = {10: ("supplier_choice_required", 2), 20: ("source_choice_required", None),
             30: ("no_supplier_available", 0), 40: ("op_type_required", None)}
_COUNTS = {"op_type_required": 1, "source_choice_required": 1, "supplier_choice_required": 1, "no_supplier_available": 1}
_MOVED_CODES = {"source_choice_required", "multiple_supplier_candidates", "supplier_missing"}


def _list_row(api, code):
    listed = success(api.client.get(BASE + "/entities/part", query_string={"size": 50}))["data"]
    return next(row for row in listed["entities"] if row["business_code"] == code)


def test_route_reasons_stay_the_same_before_and_after_saving_and_every_read_counts_them_alike(file_api):
    _pending_catalog(file_api)
    first = _route_preview(file_api, _PENDING_ROUTE, _PENDING_PART)
    assert _codes(_pending_by_sequence(first["operations"])) == _EXPECTED
    assert all(not _MOVED_CODES & {issue["code"] for issue in row["issues"]} for row in first["operations"])
    assert all(value["message"] for value in _pending_by_sequence(first["operations"]).values())

    [file_row] = file_api.preview_rows("route", [{"business_code": _PENDING_PART, "route_raw": _PENDING_ROUTE}])["data"]["rows"]
    shown = {item["sequence"]: item["operation"]["pending"] for item in file_row["route_summary"]["differences"]}
    assert shown == _pending_by_sequence(first["operations"])

    file_api.confirm("route_confirm", _route(_PENDING_ROUTE), _PENDING_PART)
    again = _route_preview(file_api, _PENDING_ROUTE, _PENDING_PART)
    assert _pending_by_sequence(again["operations"]) == _pending_by_sequence(first["operations"])

    detail = file_api.detail(_PENDING_PART)["data"]
    assert _pending_by_sequence(detail["operations"]) == _pending_by_sequence(first["operations"])
    assert {row["sequence"]: row["op_type_category"] for row in detail["operations"]} == {
        10: "external", 20: "both", 30: "external", 40: None}
    assert detail["relationships"]["pending_counts"] == _list_row(file_api, _PENDING_PART)["relationships"][
        "pending_counts"] == _COUNTS
    assert {"unclassified_count", "missing_supplier_count"}.isdisjoint(detail["relationships"])
    candidates = {key: set(value) for key, value in detail["supplier_candidates"].items()}
    assert candidates == {file_api.ref("op_type", "PROC-EX"): {file_api.ref("supplier", "PROC-S"), file_api.ref("supplier", "PROC-S2")}}


def test_an_existing_blank_supplier_is_never_filled_in_when_one_candidate_is_left(file_api):
    _pending_catalog(file_api)
    file_api.confirm("route_confirm", _route(_PENDING_ROUTE), _PENDING_PART)
    _update_resource(file_api, "supplier", "PROC-S2", {"fields": {"status": "inactive"}})

    preview = _route_preview(file_api, _PENDING_ROUTE, _PENDING_PART)
    left = _pending_by_sequence(preview["operations"])[10]
    assert (left["code"], left["candidate_count"]) == ("supplier_choice_required", 1) and "1 家" in left["message"]
    file_api.confirm("route_confirm", _route(_PENDING_ROUTE), _PENDING_PART)
    [row] = file_api.rows("PartOperations", "part_no=? AND seq=10", (_PENDING_PART,))
    assert (row["supplier_id"], row["ext_us"]) == (None, None)


def test_a_retained_operation_shows_its_chosen_supplier_was_deactivated(file_api):
    _second_supplier(file_api)
    _update_resource(file_api, "supplier", "PROC-S", {"fields": {"status": "inactive"}})
    preview = _route_preview(file_api, "10车削20热处理30检验")
    retained = next(row for row in preview["operations"] if row["sequence"] == 20)
    assert retained["pending"] is None and retained["supplier_label"] == "热处理厂"
    assert {"supplier_invalid", "external_group_supplier_invalid"} <= {issue["code"] for issue in retained["issues"]}
    assert {"code": "supplier_invalid", "severity": "warning", "sequence": 20,
            "message": "这道工序的供应商不存在、已停用或有停用原因，或未登记本序能力。"} in preview["diagnostics"]


def test_source_preview_tells_the_segment_its_save_creates_and_the_save_creates_it(file_api):
    _second_supplier(file_api)
    _update_resource(file_api, "op_type", "PROC-EX", {"fields": {"default_merge_mode": "merged"}})
    file_api.confirm("route_confirm", _route("10车削20热处理30检验40热处理50热处理"))
    assert file_api.rows("ExternalGroups", "part_no=? AND start_seq=40", (PART,)) == []

    payload = file_api.source()
    news = {row["ref"]: row["sequence"] for row in file_api.detail()["data"]["operations"] if row["sequence"] in (40, 50)}
    # 两道各选一家：不是同一家供应商的连续段，不会新建段。
    for row in payload["operations"]:
        if row["ref"] in news:
            row["supplier_ref"] = file_api.ref("supplier", "PROC-S" if news[row["ref"]] == 40 else "PROC-S2")
    assert success(file_api.preview("source_confirm", payload))["data"]["created_groups"] == []
    chosen = file_api.ref("supplier", "PROC-S2")
    for row in payload["operations"]:
        if row["ref"] in news:
            row["supplier_ref"] = chosen
    preview = success(file_api.preview("source_confirm", payload))["data"]
    assert preview["affected_groups"] == []
    assert preview["created_groups"] == [
        {"start_sequence": 40, "end_sequence": 50, "supplier_label": "第二热处理厂", "total_days": 4.5}]

    body = {"request_key": "source-" + uuid.uuid4().hex, "write_token": preview["write_context"]["write_token"],
            "input": payload}
    assert success(file_api.post("source_confirm", body))["result"] == "committed"
    [group] = file_api.rows("ExternalGroups", "part_no=? AND start_seq=40", (PART,))
    assert (group["end_seq"], group["merge_mode"], group["total_us"], group["supplier_id"]) == (50, "merged", 388_800_000_000, "PROC-S2")
    members = file_api.rows("PartOperations", "ext_group_id=? AND status='active'", (group["group_id"],))
    assert [row["seq"] for row in members] == [40, 50]
