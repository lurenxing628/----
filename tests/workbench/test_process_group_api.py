"""Outsourcing-stage preview, confirmation and receipt replay."""

import uuid
from datetime import datetime

import pytest

from tests.workbench.process_stage_api_support import (
    BASE,
    PART,
    rejected,
    seed_stage_scale,
    stage_api_fixture,
    success,
    unscheduled_stage_api_fixture,
)

_api_fixture = stage_api_fixture
_unscheduled_api_fixture = unscheduled_stage_api_fixture


def edit(api, days=8.125):
    entity = api.detail()["data"]
    return {
        "groups": [
            {
                "ref": entity["external_groups"][0]["ref"],
                "operation_refs": [row["ref"] for row in entity["operations"] if row["source"] == "external"],
                "supplier_ref": entity["operations"][1]["supplier_ref"],
                "total_days": days,
            }
        ],
        "discard_group_refs": [],
    }


def _update_resource_via_api(api, kind, code, payload):
    ref = api.ref(kind, code)
    detail = success(api.client.get(f"{BASE}/entities/{kind}/{ref}"))["data"]
    token = detail["write_context"]["write_token"]
    return success(
        api.client.post(
            f"{BASE}/entities/{kind}/{ref}/update",
            json={"request_key": "res-upd-" + uuid.uuid4().hex, "write_token": token, "input": payload},
        )
    )


def _keep_backup_supplier(api):
    """全厂至少要留一家可用供应商：另备一家与本零件工序无关的可用供应商，停用工序所用的供应商才不被这条保护拦下。"""
    api.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('PROC-S-KEEP','备用外协厂',172800000000,'active')")


@pytest.mark.parametrize("action", ("route_confirm", "source_confirm", "hours_confirm", "groups_confirm"))
def test_single_part_write_context_ignores_unrelated_template_changes(stage_api, action):
    api = stage_api
    api.prepare()
    payload = {
        "route_confirm": lambda: {"route": api.route(), "discard_group_refs": []},
        "source_confirm": api.source,
        "hours_confirm": api.hours,
        "groups_confirm": lambda: edit(api),
    }[action]()
    body = api.body(action, payload)
    with api.database() as conn:
        seed_stage_scale(conn, "UNRELATED", 3)
    assert success(api.post(action, body))["result"] in ("committed", "unchanged")


@pytest.mark.parametrize("snapshot_ref", (None, "", 7, "stale"))
def test_stage_preview_requires_a_current_detail_read(stage_api, snapshot_ref):
    api = stage_api
    api.prepare("source")
    payload = api.source()
    if snapshot_ref == "stale":
        snapshot_ref = api.detail()["meta"]["snapshot_ref"]
        api.execute("UPDATE Parts SET remark='已变更' WHERE part_no=?", (PART,))
    body = rejected(api.post("stage-preview", {"action": "source_confirm", "input": payload, "snapshot_ref": snapshot_ref}),
                    "snapshot_stale")
    assert "data" not in body
    assert success(api.preview("source_confirm", payload))["data"]["write_context"]["write_token"]


@pytest.mark.parametrize("rename", (
    "UPDATE Machines SET name=? WHERE machine_id='STAGE-M'",
    "UPDATE Operators SET name=? WHERE operator_id='STAGE-O'",
    "UPDATE WorkbenchShiftProfiles SET name=? WHERE profile_id='STAGE-SHIFT'",
), ids=("machine", "operator", "shift"))
def test_process_reads_ignore_machine_operator_and_shift_changes(stage_api, rename):
    # Process reads no machine, operator or shift catalog, so their revisions bind no process snapshot.
    api = stage_api
    api.prepare("source")
    api.execute("INSERT INTO Machines(machine_id,name) VALUES ('STAGE-M','车床')")
    api.execute("INSERT INTO Operators(operator_id,name) VALUES ('STAGE-O','操作工')")
    api.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) VALUES ('STAGE-SHIFT','白班','2026-01-05',7)")
    payload, token = api.source(), api.detail()["meta"]["snapshot_ref"]
    api.execute(rename, ("改名一",))
    reread = success(api.client.get(BASE + "/entities/part/" + api.ref(), query_string={"snapshot_ref": token}))
    assert reread["meta"]["snapshot_ref"] == token
    preview = success(api.post("stage-preview", {"action": "source_confirm", "input": payload, "snapshot_ref": token}))
    api.execute(rename, ("改名二",))
    body = {"request_key": "stage-api-" + uuid.uuid4().hex,
            "write_token": preview["data"]["write_context"]["write_token"], "input": payload}
    assert success(api.post("source_confirm", body))["result"] in ("committed", "unchanged")


def test_single_part_write_context_keeps_hidden_deleted_template_facts(stage_api):
    api = stage_api
    api.prepare()
    api.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_name,source,status,private_stage_note) "
        "VALUES (?,40,'历史工序','internal','deleted','保留的历史资料')",
        (PART,),
    )
    body = api.body("hours_confirm", api.hours())
    api.execute("UPDATE PartOperations SET private_stage_note='历史资料已变更' WHERE part_no=? AND seq=40", (PART,))
    before = api.snapshot()
    rejected(api.post("hours_confirm", body), "stale_write")
    assert api.snapshot() == before


def test_merged_group_ignores_retained_member_days_in_current_diagnostics(stage_api):
    from core.services.workbench.master.overview import MasterOverviewService

    api = stage_api
    api.prepare()
    api.confirm("hours_confirm", api.hours())
    # 合并组成员保留着并组前的逐序周期（表约束内的真实旧值），当前诊断和展示都只认整组周期。
    api.execute("UPDATE PartOperations SET ext_us=820800000000 WHERE part_no=? AND source='external'", (PART,))
    entity = api.detail()["data"]
    assert entity["workflow"]["ready"]
    operation = next(row for row in entity["operations"] if row["source"] == "external")
    assert operation["external_days_source"] == "group" and not operation["issues"]
    assert api.rows("PartOperations", "part_no=? AND source='external'", (PART,))[0]["ext_us"] == 820800000000
    path = "/api/workbench/v1/entities/batch/" + api.ref("batch", "PROC-B")
    template = success(api.client.get(path))["data"]["template"]
    assert template["ready"] and template["diagnostics"] == [] and "complete" not in template
    with api.database() as conn:
        overview = MasterOverviewService(conn)
        scope, _ = overview.read(as_of=datetime.now(), bind_snapshot=lambda _state, _as_of: None)
        route = next(row for row in scope.entities if row["domain"] == "route" and row["business_code"] == PART)
        assert not route["issues"]
        retained = next(row for row in route["fields"] if "保留的逐序周期" in row["label"])
        assert retained["value"] == 9.5 and not retained["checked"]


def _synced_merged_batch(api, request_key):
    api.prepare()
    api.confirm("hours_confirm", api.hours())
    path = BASE + "/entities/batch/" + api.ref("batch", "PROC-B")
    detail = success(api.client.get(path))
    preview = success(
        api.client.post(path + "/sync-preview", json={"input": {}, "snapshot_ref": detail["meta"]["snapshot_ref"]})
    )["data"]
    synced = success(
        api.client.post(
            path + "/sync-confirm",
            json={
                "request_key": request_key,
                "write_token": preview["write_context"]["write_token"],
                "input": {"preview_ref": preview["preview_ref"]},
            },
        )
    )
    assert synced["result"] == "committed"
    return path


def test_batch_detail_ignores_retained_member_days_of_merged_context(unscheduled_stage_api):
    api = unscheduled_stage_api
    path = _synced_merged_batch(api, "merged-retained-member-days")
    api.execute("UPDATE BatchOperations SET ext_us=820800000000 WHERE batch_id='PROC-B' AND source='external'")
    (external,) = [row for row in success(api.client.get(path))["data"]["operations"] if row["source"] == "external"]
    assert external["external_group"]["merge_mode"] == "merged" and external["external_group"]["total_days"] == 6.75
    assert external["external_days"] is None and not external["issues"]


@pytest.mark.parametrize("status_code", ["inactive", "pending_review"])
def test_supplier_status_change_settles_referencing_parts_both_ways_and_surfaces_diagnostics(stage_api, status_code):
    from core.services.workbench.master.overview import MasterOverviewService

    api = stage_api
    _keep_backup_supplier(api)
    api.prepare()
    api.confirm("hours_confirm", api.hours())
    assert api.detail()["data"]["workflow"]["ready"]

    _update_resource_via_api(api, "supplier", "PROC-S", {"fields": {"status": status_code}})

    with api.database() as conn:
        overview = MasterOverviewService(conn)
        scope, _ = overview.read(as_of=datetime.now(), bind_snapshot=lambda _state, _as_of: None)
        route = next(row for row in scope.entities if row["domain"] == "route" and row["business_code"] == PART)
        assert any(row["rule"] == "operation.supplier" for row in route["issues"])
    entity = api.detail()["data"]
    assert not entity["workflow"]["ready"]
    assert entity["workflow"]["source"]["state"] == "unconfirmed"
    assert entity["workflow"]["hours"]["state"] == "locked"
    external = next(row for row in entity["operations"] if row["source"] == "external")
    assert external["confirmation"]["source"]["state"] == "unconfirmed"
    assert external["confirmation"]["hours"]["state"] == "unconfirmed"
    assert any(row["code"] == "supplier_invalid" for row in external["issues"])
    path = "/api/workbench/v1/entities/batch/" + api.ref("batch", "PROC-B")
    template = success(api.client.get(path))["data"]["template"]
    assert not template["ready"] and "complete" not in template
    assert any("供应商" in item["message"] for item in template["diagnostics"])

    # 重新启用后资料又齐了：同一次资源写入当场结算，零件与工序的章自动盖回，不需要人再去保存。
    _update_resource_via_api(api, "supplier", "PROC-S", {"fields": {"status": "active"}})
    entity = api.detail()["data"]
    assert entity["workflow"]["ready"]
    assert all(entity["workflow"][stage]["confirmed_at"] for stage in ("route", "source", "hours"))
    external = next(row for row in entity["operations"] if row["source"] == "external")
    assert external["confirmation"]["source"]["state"] == "confirmed"
    assert external["confirmation"]["hours"]["state"] == "confirmed"
    assert not external["issues"]
    template = success(api.client.get(path))["data"]["template"]
    assert template["ready"] and template["diagnostics"] == []


def test_group_preview_command_and_receipt_roundtrip(unscheduled_stage_api):
    api = unscheduled_stage_api
    _keep_backup_supplier(api)
    with api.database() as conn:
        conn.execute(
            "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('PROC-S2','另一热处理厂',280800000000,'active')"
        )
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('PROC-S2','PROC-EX')")
        conn.execute("UPDATE ExternalGroups SET end_seq=21 WHERE group_id='PROC-G'")
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,"
            "ext_group_id,setup_us,unit_us) VALUES ('PROC-001',21,'PROC-EX','热处理','external','PROC-S',280800000000,'PROC-G',0,0)"
        )
    members = [row["ref"] for row in api.detail()["data"]["operations"] if row["sequence"] in (20, 21)]
    # 走真实归属提交表单尝试把同一合并段两序设为不同供应商，由生产入口按字段级冲突拒绝。
    mismatched_source = api.source()
    s2_ref = api.ref("supplier", "PROC-S2")
    for op in mismatched_source["operations"]:
        if op["ref"] == members[1]:
            op["supplier_ref"] = s2_ref
    before = api.snapshot()
    _field_rejection(api.preview("source_confirm", mismatched_source), "group_supplier_mismatch",
                     ["operations." + ref + ".supplier_ref" for ref in members])
    assert api.snapshot() == before
    api.confirm("source_confirm", api.source())
    path = "/api/workbench/v1/entities/batch/" + api.ref("batch", "PROC-B")
    before = api.snapshot()
    payload = edit(api)
    preview = success(api.preview("groups_confirm", payload))
    assert api.snapshot() == before
    assert preview["data"]["changes"][0]["before"]["total_days"] == 6.75
    assert preview["data"]["changes"][0]["before"]["sequences"] == [20, 21]
    assert preview["data"]["changes"][0]["after"]["total_days"] == 8.125
    assert preview["data"]["changes"][0]["after"]["sequences"] == [20, 21]
    body = api.body("groups_confirm", payload)
    first = success(api.post("groups_confirm", body))
    assert first["data"]["stage"] == "groups"
    assert success(api.post("groups_confirm", body)) == {**first, "replayed": True}
    detail = api.detail()["data"]
    assert detail["external_groups"][0]["total_days"] == 8.125
    assert detail["operations"][1]["external_days_source"] == "group"
    assert detail["workflow"]["source"]["state"] == "confirmed" and detail["workflow"]["ready"]
    assert api.rows("PartOperations", "part_no=? AND seq=20", (PART,))[0]["ext_us"] == 280800000000
    assert api.confirm("hours_confirm", api.hours())["result"] == "unchanged"
    assert api.detail()["data"]["workflow"]["ready"]

    part_row = api.rows("Parts", "part_no=?", (PART,))[0]
    assert all(part_row[col] for col in ("route_confirmed_at", "source_confirmed_at", "hours_confirmed_at"))
    op_rows = api.rows("PartOperations", "part_no=? AND status='active'", (PART,))
    assert all(row["source_confirmed_at"] and row["hours_confirmed_at"] for row in op_rows)

    # 通过正规外协段写入口修改周期后再改回原值 8.125：资料始终齐全，结算保持 ready，无需二次确认。
    api.confirm("groups_confirm", edit(api, days=9.5))
    changed = api.detail()["data"]
    assert changed["workflow"]["ready"]
    assert changed["workflow"]["hours"]["state"] == "confirmed"
    assert all(row["confirmation"]["hours"]["state"] == "confirmed" for row in changed["operations"])
    api.confirm("groups_confirm", edit(api, days=8.125))
    reverted = api.detail()["data"]
    assert reverted["external_groups"][0]["total_days"] == 8.125
    assert reverted["workflow"]["ready"]
    assert reverted["workflow"]["hours"]["state"] == "confirmed"
    assert api.detail()["data"]["workflow"]["ready"]

    detail = success(api.client.get(path))
    assert detail["data"]["template"]["ready"] and detail["data"]["template"]["diagnostics"] == []
    preview = success(
        api.client.post(path + "/sync-preview", json={"input": {}, "snapshot_ref": detail["meta"]["snapshot_ref"]})
    )["data"]
    synced = success(
        api.client.post(
            path + "/sync-confirm",
            json={
                "request_key": "supplier-group-sync-merged",
                "write_token": preview["write_context"]["write_token"],
                "input": {"preview_ref": preview["preview_ref"]},
            },
        )
    )
    assert synced["result"] == "committed"
    operations = success(api.client.get(path))["data"]["operations"]
    external = [row for row in operations if row["source"] == "external"]
    assert len(external) == 2 and {row["resources"]["supplier"]["business_code"] for row in external} == {"PROC-S"}
    # 预检里按模板插入的工序（新增、替换）的 after 行与确认后的批次工序同形：字段是批次工序的子集，分件号、资源与
    # 比较用的 *_ref 逐道一致。
    after = {row["sequence"]: row["after"] for row in preview["changes"] if row["outcome"] in ("replace", "add")}
    inserted = {row["sequence"]: row for row in operations if row["sequence"] in after}
    keys = ("piece_id", "resources", "machine_ref", "operator_ref", "supplier_ref", "op_type_ref")
    assert set(inserted) == set(after) and all(set(after[sequence]) <= set(row) for sequence, row in inserted.items())
    assert {sequence: {key: row[key] for key in keys} for sequence, row in inserted.items()} == {
        sequence: {key: row[key] for key in keys} for sequence, row in after.items()}

    # separate 组保留默认供应商 PROC-S，但成员工序全部指派给 PROC-S2：
    # 停用 PROC-S 绝不误伤本零件确认；停用成员实际使用的 PROC-S2 才精准回退。
    api.execute("UPDATE ExternalGroups SET merge_mode='separate',total_us=NULL WHERE group_id='PROC-G'")
    source = api.source()
    for row in source["operations"]:
        if row["source"] == "external":
            row["supplier_ref"] = api.ref("supplier", "PROC-S2")
    api.confirm("source_confirm", source)
    api.confirm("hours_confirm", api.hours())
    assert api.detail()["data"]["workflow"]["ready"]

    _update_resource_via_api(api, "supplier", "PROC-S", {"fields": {"status": "inactive"}})
    assert api.detail()["data"]["workflow"]["ready"]
    detail = success(api.client.get(path))
    assert detail["data"]["template"]["ready"] and detail["data"]["template"]["diagnostics"] == []
    success(api.client.post(path + "/sync-preview", json={"input": {}, "snapshot_ref": detail["meta"]["snapshot_ref"]}))

    _update_resource_via_api(api, "supplier", "PROC-S2", {"fields": {"status": "inactive"}})
    assert not api.detail()["data"]["workflow"]["ready"]


def test_hours_import_group_total_days_requires_all_group_members_source_confirmed(stage_api):
    from core.services.workbench.process.file_codec import encode_process_file
    from core.services.workbench.process.files import WorkbenchProcessFileService

    api = stage_api
    api.prepare()
    # 新增同组未确认归属的第 21 道外协工序
    api.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id) "
        "VALUES ('PROC-001',21,'PROC-EX','热处理','external','PROC-S',280800000000,'PROC-G')"
    )
    api.execute("UPDATE ExternalGroups SET end_seq=21 WHERE group_id='PROC-G'")
    content = encode_process_file(
        "hours",
        [
            {"business_code": PART, "sequence": 20, "group_total_days": 9.5},
            {"business_code": PART, "sequence": 21},
        ],
        "csv",
    ).content
    with api.database() as conn:
        preview, _ = WorkbenchProcessFileService(conn).preview_import(
            "hours", content, file_format="csv", mode="upsert", target_ref=None
        )
    body = preview.as_dict()
    assert body["summary"]["update"] == 0 and body["summary"]["rejected"] == 2
    assert all(row["result"] == "rejected" for row in body["rows"])
    assert all(any(err["code"] == "stage_not_ready" for err in row["errors"]) for row in body["rows"])
    unchanged_content = encode_process_file(
        "hours",
        [
            {"business_code": PART, "sequence": 20, "group_total_days": 6.75},
            {"business_code": PART, "sequence": 21},
        ],
        "csv",
    ).content
    with api.database() as conn:
        unchanged_preview, _ = WorkbenchProcessFileService(conn).preview_import(
            "hours", unchanged_content, file_format="csv", mode="upsert", target_ref=None
        )
    unchanged_body = unchanged_preview.as_dict()
    assert unchanged_body["summary"]["unchanged"] == 2 and unchanged_body["summary"]["rejected"] == 0
    assert all(row["result"] == "unchanged" and not row["errors"] for row in unchanged_body["rows"])
    # 合并组成员的逐序周期按原值导回不算修改，改成别的值要拒绝，只能改合并周期。
    for days, result in ((3.25, "unchanged"), (7, "rejected")):
        member_content = encode_process_file(
            "hours",
            [{"business_code": PART, "sequence": 21, "external_days": days}],
            "csv",
        ).content
        with api.database() as conn:
            member_preview, _ = WorkbenchProcessFileService(conn).preview_import(
                "hours", member_content, file_format="csv", mode="upsert", target_ref=None
            )
        member_row = member_preview.as_dict()["rows"][0]
        assert member_row["result"] == result
        assert [error["field"] for error in member_row["errors"]] == ([] if result == "unchanged" else ["external_days"])


@pytest.mark.parametrize("value", ["0", "-1", "36500.5", "inf", "nan", "TRUE", "三天"])
def test_hours_import_refuses_group_cycles_outside_the_external_days_range(stage_api, value):
    from core.services.workbench.process.file_codec import encode_process_file
    from core.services.workbench.process.files import WorkbenchProcessFileService

    api = stage_api
    api.prepare()

    def preview(cell):
        # 导出的数值格子带前导撇号写成文本，回导时去掉撇号按原文解析；这里只换最后一格的原文。
        content = encode_process_file("hours", [{"business_code": PART, "sequence": 20, "group_total_days": 1}], "csv").content
        assert content.endswith(b",'1\r\n")
        content = content[:-len(b"1\r\n")] + cell.encode() + b"\r\n"
        with api.database() as conn:
            result, _ = WorkbenchProcessFileService(conn).preview_import(
                "hours", content, file_format="csv", mode="upsert", target_ref=None)
        return result.as_dict()["rows"][0]

    # 工时导入的合并周期与工序确认同一值域：100 年本身收，零、负数、超过 100 年、非数字都整行拒收。
    century = preview("36500")
    assert century["result"] == "update" and century["after"]["group_total_days"] == 36500
    refused = preview(value)
    assert refused["result"] == "rejected" and [error["field"] for error in refused["errors"]] == ["group_total_days"]
    if value in ("0", "-1", "36500.5"):
        assert refused["errors"][0]["message"] == _CYCLE


def _field_rejection(response, code, paths):
    error = rejected(response, code, 422)["error"]
    assert error["fields"] == [{"path": path, "message": error["message"]} for path in paths]
    return error["message"]


_CYCLE = "外协周期必须大于 0 天且不超过 36500 天（100 年）。"


@pytest.mark.parametrize(("sequence", "key", "value", "message"), [
    (10, "setup_hours", "1", "请输入有效的工时，不能留空。"),
    (10, "unit_hours", -1, "单件工时必须在 0 到 250000 小时之间。"),
    (30, "unit_hours", 250001, "单件工时必须在 0 到 250000 小时之间。"),
    (30, "unit_hours", 1e-10, "单件工时不足 1 微秒，请填 0 或更大的数值。"),
])
def test_hours_confirm_rejection_points_at_the_operation_hours_cell(stage_api, sequence, key, value, message):
    api = stage_api
    api.prepare()
    payload = api.hours()
    operation = next(row["ref"] for row in api.detail()["data"]["operations"] if row["sequence"] == sequence)
    next(row for row in payload["operations"] if row["ref"] == operation)[key] = value
    before = api.preserved()
    assert _field_rejection(api.post("hours_confirm", api.body("hours_confirm", payload)), "invalid_input",
                            ["operations." + operation + "." + key]) == message
    assert api.preserved() == before


def test_hours_confirm_stores_a_third_of_an_hour_exactly_and_resubmits_it_unchanged(stage_api):
    """20 分钟录成 1/3 小时精确存成 1_200_000_000 微秒；详情交回的公开小时数原样再提交，判为没有改动。"""
    api = stage_api
    api.prepare()
    payload = api.hours()
    operation = next(row["ref"] for row in api.detail()["data"]["operations"] if row["sequence"] == 10)
    next(row for row in payload["operations"] if row["ref"] == operation)["unit_hours"] = 1 / 3
    assert api.confirm("hours_confirm", payload)["result"] == "committed"
    assert api.rows("PartOperations", "part_no=? AND seq=10", (PART,))[0]["unit_us"] == 1_200_000_000
    shown = next(row for row in api.detail()["data"]["operations"] if row["sequence"] == 10)
    assert shown["unit_hours"] == 0.3333333333333333
    assert api.confirm("hours_confirm", api.hours())["result"] == "unchanged"
    assert api.rows("PartOperations", "part_no=? AND seq=10", (PART,))[0]["unit_us"] == 1_200_000_000


@pytest.mark.parametrize(("sequence", "field", "value", "message"), [
    (10, "setup_hours", -1, "换型工时必须在 0 到 250000 小时之间。"),
    (20, "external_days", 0, _CYCLE),
    (10, "external_days", -1, "这一列不适用于当前归属或现有外协组，请核对列值。"),
])
def test_hours_import_reports_a_bad_hours_cell_once(stage_api, sequence, field, value, message):
    from core.services.workbench.process.file_codec import encode_process_file
    from core.services.workbench.process.files import WorkbenchProcessFileService

    api = stage_api
    api.prepare()
    content = encode_process_file("hours", [{"business_code": PART, "sequence": sequence, field: value}], "csv").content
    with api.database() as conn:
        preview, _ = WorkbenchProcessFileService(conn).preview_import(
            "hours", content, file_format="csv", mode="upsert", target_ref=None)
    # 值域只由写入准入判一次，拒绝与工序确认同一条；不适用的列只报不适用，解码不再另报一条。
    assert preview.as_dict()["rows"][0]["errors"] == [
        {"row": 2, "field": field, "code": "invalid_input", "message": message}]


def test_hours_confirm_rejections_point_at_member_cycles_group_totals_and_zero_hours(stage_api):
    api = stage_api
    api.prepare()
    operations = {row["sequence"]: row["ref"] for row in api.detail()["data"]["operations"]}
    payload = api.hours()
    group_ref = payload["groups"][0]["ref"]
    payload["groups"][0]["total_days"] = 0
    assert _field_rejection(api.post("hours_confirm", api.body("hours_confirm", payload)), "invalid_input",
                            ["groups." + group_ref + ".total_days"]) == _CYCLE

    # 合并组成员的逐序周期只读：改了指回那道工序的周期格。
    payload = api.hours()
    next(row for row in payload["operations"] if row["ref"] == operations[20])["external_days"] = 9
    _field_rejection(api.post("hours_confirm", api.body("hours_confirm", payload)), "group_cycle_only",
                     ["operations." + operations[20] + ".external_days"])

    # 单件工时为 0 直接通过，不再接受多余的 confirm_zero_unit_hours 键。
    extra = {**api.hours(), "confirm_zero_unit_hours": False}
    rejected(api.post("hours_confirm", api.body("hours_confirm", extra)), "invalid_input", 400)
    assert api.confirm("hours_confirm", api.hours())["result"] in ("committed", "unchanged")

    # 外协段改成逐序后，外协工序的周期不能留空。
    api.execute("UPDATE ExternalGroups SET merge_mode='separate' WHERE group_id='PROC-G'")
    payload = api.hours()
    assert payload["groups"] == []
    next(row for row in payload["operations"] if row["ref"] == operations[20])["external_days"] = None
    assert _field_rejection(api.post("hours_confirm", api.body("hours_confirm", payload)), "external_days_required",
                            ["operations." + operations[20] + ".external_days"]) == "不是合并组的外协工序必须填正数周期，不能留空。"


def test_group_preview_cycle_rejection_keeps_the_submitted_row_position(stage_api):
    api = stage_api
    api.prepare()
    entity = api.detail()["data"]
    internal = next(row["ref"] for row in entity["operations"] if row["sequence"] == 10)
    payload = edit(api)
    # 新段没有编号，规范化后会排到已有段前面；拒绝仍指回提交时的第 2 行。
    payload["groups"].append({"ref": None, "operation_refs": [internal],
                              "supplier_ref": payload["groups"][0]["supplier_ref"], "total_days": 0})
    before = api.preserved()
    assert _field_rejection(api.preview("groups_confirm", payload), "invalid_input", ["groups.1.total_days"]) == _CYCLE
    assert api.preserved() == before


def test_source_preview_projects_affected_outsourcing_groups_and_confirms_discard(stage_api):
    api = stage_api
    api.prepare("source")
    api.execute("UPDATE ExternalGroups SET end_seq=21 WHERE group_id='PROC-G'")
    api.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id) "
        "VALUES ('PROC-001',21,'PROC-EX','热处理','external','PROC-S',280800000000,'PROC-G')"
    )
    detail = api.detail()["data"]
    internal_op_type_ref = next(row["op_type_ref"] for row in detail["operations"] if row["sequence"] == 10)
    target_op_ref = next(row["ref"] for row in detail["operations"] if row["sequence"] == 20)
    payload = api.source()
    for row in payload["operations"]:
        if row["ref"] == target_op_ref:
            row.update(source="internal", op_type_ref=internal_op_type_ref, supplier_ref=None)

    preview = success(api.preview("source_confirm", payload))["data"]
    assert len(preview["affected_groups"]) == 1
    affected_group = preview["affected_groups"][0]
    assert affected_group["ref"] == detail["external_groups"][0]["ref"]
    assert affected_group["merge_mode"] == "merged"
    assert affected_group["total_days"] == 6.75
    assert affected_group["supplier_ref"] == api.ref("supplier", "PROC-S")
    assert affected_group["supplier_label"] == "热处理厂"

    confirm_payload = {**payload, "discard_group_refs": [affected_group["ref"]]}
    outcome = success(
        api.post(
            "source_confirm",
            {
                "request_key": "stage-api-source-discard-" + uuid.uuid4().hex,
                "write_token": preview["write_context"]["write_token"],
                "input": confirm_payload,
            },
        )
    )
    assert outcome["result"] == "committed"
    after = api.detail()["data"]
    assert after["external_groups"] == []
    assert next(row["source"] for row in after["operations"] if row["sequence"] == 20) == "internal"
    # 另一成员随段解除脱组，仍是外协，供应商保留合并段段头的供应商。
    other = api.rows("PartOperations", "part_no=? AND seq=21", (PART,))[0]
    assert (other["ext_group_id"], other["source"], other["supplier_id"]) == (None, "external", "PROC-S")


def test_merged_group_reassign_shrink_separate_suppliers_and_part_delete_cascade(unscheduled_stage_api):
    """外协段整段 S1->S2 改派、缩段保留离段成员原供应商、separate 组逐序独立供应商，以及删零件级联删除均成立。"""
    api = unscheduled_stage_api
    api.prepare("source")
    with api.database() as conn:
        conn.execute(
            "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('PROC-S2','热处理二厂',345600000000,'active')"
        )
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('PROC-S2','PROC-EX')")
        conn.execute("UPDATE ExternalGroups SET end_seq=21 WHERE group_id='PROC-G'")
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,"
            "ext_group_id,setup_us,unit_us) VALUES ('PROC-001',21,'PROC-EX','热处理','external','PROC-S',280800000000,'PROC-G',0,0)"
        )
        conn.commit()
    api.confirm("source_confirm", api.source())

    # 1) 外协段页缩段并同步改派段头供应商 S1 -> S2：离段成员 seq=21 必须保留解绑前原供应商 PROC-S，留段成员 seq=20 同步到 PROC-S2。
    det = api.detail()["data"]
    group_ref = det["external_groups"][0]["ref"]
    op20_ref = next(row["ref"] for row in det["operations"] if row["sequence"] == 20)
    s2_ref = api.ref("supplier", "PROC-S2")
    api.confirm(
        "groups_confirm",
        {
            "groups": [
                {
                    "ref": group_ref,
                    "operation_refs": [op20_ref],
                    "supplier_ref": s2_ref,
                    "total_days": 7.5,
                }
            ],
            "discard_group_refs": [],
        },
    )
    rows = {row["seq"]: row for row in api.rows("PartOperations", "part_no=? AND status='active'", (PART,))}
    group = api.rows("ExternalGroups", "group_id='PROC-G'")[0]
    assert (group["supplier_id"], group["total_us"], group["start_seq"], group["end_seq"]) == ("PROC-S2", 648000000000, 20, 20)
    assert (rows[20]["ext_group_id"], rows[20]["supplier_id"]) == ("PROC-G", "PROC-S2")
    assert (rows[21]["ext_group_id"], rows[21]["supplier_id"]) == (None, "PROC-S")

    # 2) 归属页整段改派回 PROC-S：段头与活跃成员同步收口到 PROC-S。
    source = api.source()
    for row in source["operations"]:
        if row["ref"] == op20_ref:
            row["supplier_ref"] = api.ref("supplier", "PROC-S")
    api.confirm("source_confirm", source)
    assert api.rows("ExternalGroups", "group_id='PROC-G'")[0]["supplier_id"] == "PROC-S"
    assert api.rows("PartOperations", "part_no=? AND seq=20", (PART,))[0]["supplier_id"] == "PROC-S"

    # 3) separate 组允许组内逐序独立不同供应商（seq=20 用 PROC-S，seq=21 用 PROC-S2）。
    api.execute("UPDATE ExternalGroups SET merge_mode='separate', total_us=NULL, supplier_id=NULL, end_seq=21 WHERE group_id='PROC-G'")
    api.execute("UPDATE PartOperations SET ext_group_id='PROC-G', supplier_id='PROC-S2' WHERE part_no=? AND seq=21", (PART,))
    api.confirm("source_confirm", api.source())
    rows = {row["seq"]: row for row in api.rows("PartOperations", "part_no=? AND status='active'", (PART,))}
    assert (rows[20]["supplier_id"], rows[21]["supplier_id"]) == ("PROC-S", "PROC-S2")

    # 4) 删除零件时，Parts -> PartOperations / ExternalGroups 级联删除不被任何触发器或约束卡住。
    with api.database() as conn:
        conn.execute("DELETE FROM Batches WHERE part_no=?", (PART,))
        conn.execute("DELETE FROM Parts WHERE part_no=?", (PART,))
        conn.commit()
    assert api.rows("PartOperations", "part_no=?", (PART,)) == []
    assert api.rows("ExternalGroups", "part_no=?", (PART,)) == []
