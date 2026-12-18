"""路线一次改动只判一次：仅文字更正不拆外协段，段中删序、插序或真正改绑仍要求核对受影响段（表单与文件共用）。"""

import uuid

from tests.workbench.process_file_api_support import file_api_fixture
from tests.workbench.process_stage_api_support import BASE, PART, success

_file_api_fixture = file_api_fixture

_SEGMENTED = "10车削20热处理30检验40热处理50热处理"
# 第 40 道只改成没登记的现场写法：工种绑定不变，仍是原来的热处理。
_RESPELLED = "10车削20热处理30检验40外发热处理50热处理"


def _update_resource(api, kind, code, payload):
    ref = api.ref(kind, code)
    token = success(api.client.get(BASE + "/entities/" + kind + "/" + ref))["data"]["write_context"]["write_token"]
    return success(api.client.post(BASE + "/entities/" + kind + "/" + ref + "/update",
                                   json={"request_key": "res-" + uuid.uuid4().hex, "write_token": token, "input": payload}))


def _route(text):
    return {"route": {"mode": "text", "route_raw": text}, "discard_group_refs": []}


def _route_preview(api, text):
    body = {"mode": "text", "route_raw": text, "snapshot_ref": api.detail()["meta"]["snapshot_ref"]}
    return success(api.post("route-preview", body))["data"]


def _segment_40_50(api):
    """热处理按默认合并、唯一可承接的是热处理厂：路线新增的 40、50 两道合成一个按 3.25 天算一次的外协段。"""
    _update_resource(api, "op_type", "PROC-EX", {"fields": {"default_merge_mode": "merged"}})
    api.confirm("route_confirm", _route(_SEGMENTED))
    [group] = api.rows("ExternalGroups", "part_no=? AND start_seq=40", (PART,))
    assert (group["end_seq"], group["merge_mode"], group["total_us"], group["supplier_id"]) == (50, "merged", 280_800_000_000, "PROC-S")
    return group


def _operation(api, seq):
    [row] = api.rows("PartOperations", "part_no=? AND seq=?", (PART, seq))
    return row


def test_route_form_text_correction_inside_a_merged_segment_keeps_the_segment(file_api):
    group = _segment_40_50(file_api)
    before = _operation(file_api, 40)

    preview = _route_preview(file_api, _RESPELLED)
    assert preview["can_confirm_route"] and preview["affected_groups"] == []
    assert preview["changes"] == {"added": [], "removed": [], "retained": [10, 20, 30, 50], "text_corrected": [40],
                                  "same_sequence_changed": []}
    respelled = next(row for row in preview["operations"] if row["sequence"] == 40)
    assert respelled["external_days"] == 3.25 and "外协段 40 至 50" in respelled["basis"]

    receipt = file_api.confirm("route_confirm", _route(_RESPELLED))
    assert receipt["result"] == "committed"
    assert file_api.rows("ExternalGroups", "group_id=?", (group["group_id"],)) == [group]
    after = _operation(file_api, 40)
    assert after["op_type_name"] == "外发热处理"
    assert {key: after[key] for key in ("op_type_id", "source", "supplier_id", "ext_group_id", "ext_us")} == {
        key: before[key] for key in ("op_type_id", "source", "supplier_id", "ext_group_id", "ext_us")}
    assert after["source_confirmed_at"] == before["source_confirmed_at"]


def test_route_form_removing_a_member_still_asks_to_discard_its_segment(file_api):
    group = _segment_40_50(file_api)
    group_ref = file_api.ref("template_external_group", group["group_id"])
    preview = _route_preview(file_api, "10车削20热处理30检验50热处理")
    assert [row["ref"] for row in preview["affected_groups"]] == [group_ref]
    rebound = _route_preview(file_api, "10车削20热处理30检验40检验50热处理")
    assert [row["ref"] for row in rebound["affected_groups"]] == [group_ref]
    assert rebound["changes"]["same_sequence_changed"] == [40]


def test_route_file_text_correction_inside_a_manual_merged_group_keeps_its_cycle(file_api):
    """人工设定为 6.75 天的 20 序合并组：文件只把第 20 道改成现场写法，不解除组，也不退回逐序周期。"""
    [group] = file_api.rows("ExternalGroups", "group_id='PROC-G'")
    before = _operation(file_api, 20)
    preview = file_api.preview_rows("route", [{"business_code": PART, "route_raw": "10车削20外发热处理30检验"}])
    data = preview["data"]
    assert data["can_confirm"] and data["affected_groups"] == []
    [row] = data["rows"]
    changes = {item["sequence"]: item["change"] for item in row["route_summary"]["differences"]}
    assert changes == {10: "retained", 20: "text_corrected", 30: "retained"}
    shown = next(item for item in row["route_summary"]["differences"] if item["sequence"] == 20)
    assert shown["operation"]["external_days"] == 6.75

    receipt = success(file_api.file_post("route", "confirm", file_api.file_body(preview)))
    assert receipt["result"] == "committed"
    assert file_api.rows("ExternalGroups", "group_id='PROC-G'") == [group]
    after = _operation(file_api, 20)
    assert (after["op_type_name"], after["op_type_id"], after["ext_group_id"], after["supplier_id"]) == (
        "外发热处理", before["op_type_id"], "PROC-G", before["supplier_id"])


def _segment_40_50_at_seven_days(api):
    """40、50 两道合并外协段，段周期在外协段页改成 7 天；两道各自的逐序周期仍是 3.25 天。"""
    group = _segment_40_50(api)
    detail = api.detail()["data"]
    [segment] = [row for row in detail["external_groups"] if row["start_sequence"] == 40]
    members = [row["ref"] for row in detail["operations"] if row["sequence"] in (40, 50)]
    api.confirm("groups_confirm", {"groups": [{"ref": segment["ref"], "operation_refs": members,
                                               "supplier_ref": api.ref("supplier", "PROC-S"), "total_days": 7}],
                                   "discard_group_refs": []})
    assert [row["ext_us"] for row in api.rows("PartOperations", "part_no=? AND seq IN (40,50)", (PART,))] == [280_800_000_000] * 2
    return group


# 重复第 40 序、漏掉第 50 序：路线不能保存，原外协段一个都不解除。
_REPEATED_40 = "10车削20热处理30检验40热处理40热处理"


def _kept_segment_cycle(operations):
    for row in operations:
        assert row["external_days"] == 7, row
        assert "按外协段 40 至 50 的统一周期计算一次" in row["basis"] and "解除" not in row["basis"], row["basis"]


def test_route_that_cannot_be_saved_discards_no_segment_in_form_or_file(file_api):
    """不能保存的路线不解除任何原外协段：保留的序照原段周期显示，不说“本次会解除原外协段”，表单与文件同一口径。"""
    _segment_40_50_at_seven_days(file_api)

    preview = _route_preview(file_api, _REPEATED_40)
    assert preview["can_confirm_route"] is False and preview["affected_groups"] == []
    _kept_segment_cycle([row for row in preview["operations"] if row["sequence"] == 40])

    data = file_api.preview_rows("route", [{"business_code": PART, "route_raw": _REPEATED_40}])["data"]
    assert data["can_confirm"] is False and data["affected_groups"] == []
    [row] = data["rows"]
    summary = row["route_summary"]
    assert summary["can_confirm_route"] is False
    _kept_segment_cycle([item["operation"] for item in summary["differences"] if item["sequence"] == 40])
    # 本稿没列第 50 序：差异照常交出，供页面写“本稿未列此序”。
    assert [(item["sequence"], item["change"]) for item in summary["differences"] if item["sequence"] == 50] == [(50, "removed")]


def test_route_promises_what_saving_does_only_when_it_can_be_saved(file_api):
    """未登记工种的“工艺路线可以先保存”、改绑的“将清除原工时”只在路线确实能保存时才说。"""
    saved = _route_preview(file_api, "10检验20热处理30检验40现场写法")
    invalid = _route_preview(file_api, "10检验20热处理30检验40现场写法40现场写法")
    assert saved["can_confirm_route"] is True and invalid["can_confirm_route"] is False

    def issues(preview, code):
        return [issue["message"] for row in preview["operations"] for issue in row["issues"] if issue["code"] == code]

    assert issues(saved, "unknown_op_type") and all("工艺路线可以先保存" in message for message in issues(saved, "unknown_op_type"))
    assert len(issues(invalid, "unknown_op_type")) == 2 and not any("先保存" in message for message in issues(invalid, "unknown_op_type"))
    [rebound] = issues(saved, "route_operation_rebound")
    assert "将清除原换型工时 0.5 小时、单件工时 0.125 小时" in rebound
    [unsaved] = issues(invalid, "route_operation_rebound")
    assert "本次不会换绑" in unsaved and "将" not in unsaved, unsaved
