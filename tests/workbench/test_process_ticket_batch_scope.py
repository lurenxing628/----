"""工艺写票只绑纯工艺事实：预检后给同图号新建批次，七个工艺写入口的原票照样能确认；
路线文件只绑“有没有批次引用”这个判断，不绑具体个数。"""

import uuid

import pytest

from tests.workbench.process_file_api_support import file_api_fixture
from tests.workbench.process_stage_api_support import BASE, PART, rejected, success

_file_api_fixture = file_api_fixture


def _create_batch(api, part_no, code):
    token = success(api.client.get(BASE + "/entities/batch"))["data"]["create_context"]["write_token"]
    fields = {"quantity": 3, "due_date": "2026-12-31", "priority": "normal", "ready_status": "yes",
              "ready_date": None, "remark": "预检之后新建"}
    payload = {"business_code": code, "part_ref": api.ref(code=part_no), "fields": fields}
    success(api.client.post(BASE + "/entities/batch/create", json={
        "request_key": "batch-" + uuid.uuid4().hex, "write_token": token, "input": payload}))


def _second_supplier(api):
    token = success(api.client.get(BASE + "/entities/supplier"))["data"]["create_context"]["write_token"]
    payload = {"business_code": "PROC-S2", "label": "第二热处理厂", "fields": {"default_days": 4.5},
               "relationships": {"op_type_refs": [api.ref("op_type", "PROC-EX")]}}
    success(api.client.post(BASE + "/entities/supplier/create", json={
        "request_key": "supplier-" + uuid.uuid4().hex, "write_token": token, "input": payload}))


def _stage(action, payload_of):
    def prepare(api):
        body = api.body(action, payload_of(api))
        return lambda: api.post(action, body)
    return prepare


def _groups(api):
    entity = api.detail()["data"]
    return {"groups": [{"ref": entity["external_groups"][0]["ref"],
                        "operation_refs": [row["ref"] for row in entity["operations"] if row["source"] == "external"],
                        "supplier_ref": entity["operations"][1]["supplier_ref"], "total_days": 8.125}],
            "discard_group_refs": []}


def _hours(api):
    payload = api.hours()
    payload["operations"][0]["setup_hours"] = 0.75
    return payload


def _file(kind, rows):
    def prepare(api):
        preview = api.preview_rows(kind, rows)
        assert preview["data"]["can_confirm"], preview
        body = api.file_body(preview)
        return lambda: api.file_post(kind, "confirm", body)
    return prepare


def _reassign(api):
    _second_supplier(api)
    listed = success(api.client.get(BASE + "/entities/part"))
    preview = success(api.client.post(BASE + "/process/parts/reassign-supplier-preview", json={
        "refs": [api.ref()], "from_supplier_ref": api.ref("supplier", "PROC-S"),
        "to_supplier_ref": api.ref("supplier", "PROC-S2"), "scope": {}, "snapshot_ref": listed["meta"]["snapshot_ref"]}))
    data = preview["data"]
    assert data["can_confirm"] and data["summary"]["update"] == 1, data
    body = {"request_key": "reassign-" + uuid.uuid4().hex, "write_token": data["write_context"]["write_token"],
            "input": {"preview_ref": data["preview_ref"]}}
    return lambda: api.client.post(BASE + "/process/parts/reassign-supplier-confirm", json=body)


_ENTRIES = {
    "reassign": _reassign,
    "route_form": _stage("route_confirm", lambda api: {"route": {"mode": "text", "route_raw": "10车削20热处理30检验40检验"},
                                                       "discard_group_refs": []}),
    "source_form": _stage("source_confirm", lambda api: api.source()),
    "groups_form": _stage("groups_confirm", _groups),
    "hours_form": _stage("hours_confirm", _hours),
    "route_file": _file("route", [{"business_code": PART, "label": "批次之后改名"}]),
    "hours_file": _file("hours", [{"business_code": PART, "sequence": 10, "unit_hours": 2}]),
}


@pytest.mark.parametrize("entry", sorted(_ENTRIES))
def test_a_new_batch_of_the_same_part_leaves_every_process_ticket_current(file_api, entry):
    confirm = _ENTRIES[entry](file_api)
    _create_batch(file_api, PART, "R9-" + entry.upper())
    assert success(confirm())["result"] in ("committed", "unchanged")


def test_route_file_binds_whether_a_part_is_referenced_by_batches(file_api):
    """已有 1 批再增到 2 批不必重新预检；原本没被批次用到的零件有了第一批，“修改后已有批次不会自动更新”的提醒随之出现，
    原预检就过期。"""
    preview = file_api.preview_rows("route", [{"business_code": PART, "label": "改名一"},
                                              {"business_code": "PROC-002", "label": "改名二"}])
    referenced, free = preview["data"]["rows"]
    assert (referenced["has_batch_reference"], free["has_batch_reference"]) == (True, False)
    _create_batch(file_api, PART, "R9-SECOND")
    again = file_api.preview_rows("route", [{"business_code": PART, "label": "改名一"},
                                            {"business_code": "PROC-002", "label": "改名二"}])
    assert again["data"]["rows"] == preview["data"]["rows"]
    _create_batch(file_api, "PROC-002", "R9-FIRST")
    rejected(file_api.file_post("route", "confirm", file_api.file_body(preview)), "stale_write")
