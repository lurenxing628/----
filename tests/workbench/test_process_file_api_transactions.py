"""The upload route alone admits format and mode; duplicate-click replay uses the committed receipt."""

import pytest

from core.services.workbench.process.file_codec import encode_process_file
from tests.workbench.wb_web_api_support import PROCESS_BASE as BASE
from tests.workbench.wb_web_api_support import PROCESS_PART as PART
from tests.workbench.wb_web_api_support import file_api_fixture
from tests.workbench.wb_web_api_support import process_rejected as rejected
from tests.workbench.wb_web_api_support import process_success as success

_fixture = file_api_fixture


@pytest.mark.parametrize("kind", ["route", "hours"])
def test_upload_rejects_unknown_format_without_writes(file_api, kind):
    before = file_api.snapshot()
    body = rejected(
        file_api.upload(kind, encode_process_file(kind, [], "csv").content, fmt="txt"), "invalid_input", 422
    )
    assert [field["path"] for field in body["error"]["fields"]] == ["format"]
    assert file_api.snapshot() == before


@pytest.mark.parametrize("kind", ["route", "hours"])
def test_upload_rejects_non_upsert_mode_without_writes(file_api, kind):
    before = file_api.snapshot()
    body = rejected(
        file_api.upload(kind, encode_process_file(kind, [], "csv").content, mode="replace"), "invalid_input", 400
    )
    assert body["error"]["fields"] == []
    assert file_api.snapshot() == before


_BLANK_CODE = "图号不能留空。请补填后重新导入。"


@pytest.mark.parametrize(
    "kind,content,errors",
    [
        (
            "hours",
            "图号,工序,单件工时（小时）\r\n,10,1\r\nPROC-001,abc,1\r\n",
            [("business_code", _BLANK_CODE), ("sequence", "工序必须填写正整数，不接受小数、科学记数法或单位。")],
        ),
        (
            "route",
            "图号,名称\r\n   ,名称\r\n清除,名称\r\n",
            [("business_code", _BLANK_CODE), ("business_code", "「图号」这一列为必填项，不能填“清除”。")],
        ),
    ],
)
def test_preview_reports_a_bad_key_cell_once(file_api, kind, content, errors):
    body = success(file_api.upload(kind, content.encode("utf-8-sig")))
    assert set(body) == {"ok", "data", "meta"} and set(body["meta"]) == {"as_of"}
    assert body["data"]["notices"] == []
    rows = body["data"]["rows"]
    # 图号、工序号只由解码层报一次；领域层只读已准入的关键值，不再另报一条。
    assert [row["errors"] for row in rows] == [
        [{"row": number, "field": field, "code": "invalid_input", "message": message}]
        for number, (field, message) in enumerate(errors, start=2)
    ]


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


@pytest.mark.parametrize("kind", ["route"])
def test_confirm_commits_new_part_and_rejects_stale_reuse(file_api, kind):
    body = file_api.file_intent(kind)
    first = success(file_api.file_post(kind, "confirm", body))
    assert first["result"] == "committed" and first.get("receipt_ref")
    before = file_api.snapshot()
    rejected(
        file_api.file_post(kind, "confirm", {**body, "request_key": body["request_key"] + "-again"}), "stale_write", 409
    )
    assert file_api.snapshot() == before
    created = next(row for row in file_api.rows("Parts") if row["part_no"] == "FILE-NEW")
    identity = next(
        row
        for row in file_api.rows("WorkbenchEntityRefs")
        if row["kind"] == "part" and row["entity_key"] == "FILE-NEW" and row["active"]
    )
    assert created["route_raw"] == "10车削" and created["route_parsed"] == "yes"
    # 新建 Parts 得 revision=1，写入 10车削 PartOperations 经子表触碰触发器推进为 2。
    assert identity["revision"] == 2


@pytest.mark.parametrize("kind,row_count", [("route", 1), ("hours", 4)])
def test_process_export_single_step_filtered_headers_and_rows(file_api, kind, row_count):
    from core.services.workbench.process.file_codec import decode_process_file
    from tests.workbench.wb_web_api_support import PROCESS_PART as PART

    _, download = file_api.export(kind, scope={"query": PART}, selection="filtered")
    assert download.headers["X-Workbench-Row-Count"] == str(row_count)
    rows, _ = decode_process_file(kind, download.data, "csv")
    assert len(rows) == row_count and all(row["values"]["business_code"] == PART for row in rows)


@pytest.mark.parametrize(
    "rename",
    [
        "UPDATE Machines SET name='改名车床' WHERE machine_id='PROC-M'",
        "UPDATE Operators SET name='改名人员' WHERE operator_id='PROC-O'",
    ],
)
def test_machine_or_operator_rename_keeps_process_list_stamp_and_export_current(file_api, rename):
    # 工艺不读设备和人员：它们改名不推进工艺详情 source_stamp，无状态列表翻页与单步导出均正常。
    file_api.execute("INSERT INTO Machines(machine_id,name) VALUES ('PROC-M','车床')")
    file_api.execute("INSERT INTO Operators(operator_id,name) VALUES ('PROC-O','张三')")
    stamp_before = file_api.detail()["meta"]["source_stamp"]
    _, before_dl = file_api.export("route", selection="all")
    file_api.execute(rename)
    page = file_api.client.get(BASE + "/entities/part", query_string={"page": 2, "size": 2})
    assert page.status_code == 200, page.get_json()
    assert file_api.detail()["meta"]["source_stamp"] == stamp_before
    _, after_dl = file_api.export("route", selection="all")
    assert after_dl.headers["X-Workbench-Row-Count"] == before_dl.headers["X-Workbench-Row-Count"]


@pytest.mark.parametrize("kind,row_count", [("route", 1), ("hours", 4)])
def test_detail_export_reads_target_across_unrelated_template_changes(file_api, kind, row_count):
    from core.services.workbench.process.file_codec import decode_process_file
    from tests.workbench.wb_web_api_support import PROCESS_PART as PART

    target = file_api.ref()
    stamp_before = file_api.detail()["meta"]["source_stamp"]
    file_api.execute("UPDATE Parts SET remark='其他零件已更新' WHERE part_no='PROC-003'")
    file_api.execute("UPDATE PartOperations SET unit_us=32400000000 WHERE part_no='PROC-004'")
    assert file_api.detail()["meta"]["source_stamp"] == stamp_before
    _, download = file_api.export(kind, target=target, selection="explicit", refs=[target])
    assert download.headers["X-Workbench-Row-Count"] == str(row_count)
    rows, _ = decode_process_file(kind, download.data, "csv")
    assert len(rows) == row_count and all(row["values"]["business_code"] == PART for row in rows)


def test_explicit_list_export_downloads_selected_refs_and_reflects_latest_state(file_api):
    from core.services.workbench.process.file_codec import decode_process_file
    from tests.workbench.wb_web_api_support import PROCESS_PART as PART

    _, download = file_api.export("route", selection="explicit", refs=[file_api.ref()])
    assert download.headers["X-Workbench-Row-Count"] == "1"
    rows, _ = decode_process_file("route", download.data, "csv")
    assert [row["values"]["business_code"] for row in rows] == [PART]
    file_api.execute("UPDATE Parts SET remark='单步导出已见新备注' WHERE part_no=?", (PART,))
    _, updated = file_api.export("route", selection="explicit", refs=[file_api.ref()])
    updated_rows, _ = decode_process_file("route", updated.data, "csv")
    assert updated_rows[0]["values"]["remark"] == "单步导出已见新备注"


def test_detail_export_rejects_nontext_target_before_capture(file_api):
    target = file_api.ref()
    body = file_api.export_body(target=target, selection="explicit", refs=[target])
    body["target_ref"] = {"ref": target}
    rejected(file_api.download("route", body), "invalid_input", 400)
    bad_refs_body = file_api.export_body(selection="explicit", refs=["not-a-part-ref"])
    bad_refs = rejected(file_api.download("route", bad_refs_body), "invalid_input", 422)
    assert bad_refs["error"]["message"] == "请选择有效的零件记录，选择列表不能为空或重复。"
    bad_target = rejected(
        file_api.upload("route", b"bad,header\r\n1,2\r\n", target="not-a-part-ref"), "entity_not_found", 404
    )
    assert bad_target["error"]["message"] == "零件记录不存在，请返回列表重新选择。"


_SHOWN_OPERATION = ("source_suggestion", "supplier_label", "external_days", "basis", "pending", "issues")


def test_route_file_and_form_previews_report_a_retained_operation_missing_its_cycle_alike(file_api):
    # 保留下来的外协工序没填周期：表单预检与文件预检的诊断都报这条缺项，文件预检不能只显示“检查通过”。
    file_api.execute(
        "INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) VALUES ('GAP-01','缺周期件','10车削20热处理','yes')"
    )
    file_api.execute("""INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,
        setup_us,unit_us,status) VALUES ('GAP-01',10,'PROC-IN','车削','internal',NULL,NULL,0,3600000000,'active'),
        ('GAP-01',20,'PROC-EX','热处理','external','PROC-S',NULL,NULL,NULL,'active')""")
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
    # 10 改写成未登记的“抛光”只是文字更正，保留原绑定；20 两道都改绑到别的已登记工种。
    assert [(item["sequence"], item["change"], item["before"], item["after"]) for item in summary["differences"]] == [
        (10, "text_corrected", "车削", "抛光"),
        (20, "changed", "热处理", "车削"),
        (20, "changed", "热处理", "检验"),
        (25, "removed", "热处理", None),
        (30, "removed", "检验", None),
    ]
    shown = [{key: op[key] for key in _SHOWN_OPERATION} for op in form["operations"]]
    assert [item["operation"] for item in summary["differences"]] == shown + [None, None]
    assert form["baseline"]["operation_count"] == 4
    assert form["changes"] == {
        "added": [],
        "removed": [25, 30],
        "retained": [],
        "text_corrected": [10],
        "same_sequence_changed": [20, 20],
    }


_UNBOUND = [("source_unknown", "这道工序尚未明确自制或外协归属。"), ("op_type_unbound", "这道工序缺少明确工种。")]


@pytest.mark.parametrize(
    "name,before,issues,pending",
    [
        ("未登记工种", None, _UNBOUND, "op_type_required"),
        (
            "喷涂",
            "INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PAINT','喷涂','external')",
            [("supplier_missing", "这道工序的供应商未填写。"), ("value_missing", "外协周期未填写。")],
            "no_supplier_available",
        ),
    ],
    ids=["unregistered", "outsourced_without_supplier"],
)
def test_route_previews_report_a_retained_operation_missing_its_binding_alike(file_api, name, before, issues, pending):
    # 先保存只有 10 一道工序的路线，再追加 20 车削：保留下来的 10 沿用原工序的绑定，它的归属诊断与详情同一套，
    # 还在等选的那一项单独给出；表单预检与文件预检的诊断一致，不能只显示“检查通过”。
    if before is not None:
        file_api.execute(before)
    file_api.confirm(
        "route_confirm", {"route": {"mode": "text", "route_raw": "10: " + name}, "discard_group_refs": []}, "PROC-002"
    )
    route = "10: " + name + "\n20: 车削"
    form = success(file_api.post("route-preview", {"mode": "text", "route_raw": route}, "PROC-002"))["data"]
    [row] = file_api.preview_rows("route", [{"business_code": "PROC-002", "route_raw": route}])["data"]["rows"]
    summary = row["route_summary"]
    expected = [{"code": code, "message": message} for code, message in issues]
    retained = next(op for op in form["operations"] if op["sequence"] == 10)
    assert form["changes"]["retained"] == [10] and form["changes"]["added"] == [20]
    assert retained["issues"] == expected and retained["pending"]["code"] == pending
    assert form["diagnostics"] == [{**issue, "severity": "warning", "sequence": 10} for issue in expected]
    assert summary["can_confirm_route"] and summary["diagnostics"] == form["diagnostics"]
    assert (
        summary["counts"]
        == form["counts"]
        == {
            "operations": 2,
            "recognized": 2 - (retained["op_type_ref"] is None),
            "unknown": int(retained["op_type_ref"] is None),
        }
    )


def test_route_previews_bind_unbound_operation_when_op_type_registered_later(file_api):
    """先保存未登记工种，再补建同名工种：表单预检、文件预检与批量匹配均原地补绑，且外协默认合并组三入口闭环落库（B05）。"""
    file_api.confirm(
        "route_confirm",
        {"route": {"mode": "text", "route_raw": "10: 未登记工种"}, "discard_group_refs": []},
        "PROC-002",
    )
    file_api.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('NEW-OP','未登记工种','internal')")
    route = "10: 未登记工种\n20: 车削"
    form = success(file_api.post("route-preview", {"mode": "text", "route_raw": route}, "PROC-002"))["data"]
    [row] = file_api.preview_rows("route", [{"business_code": "PROC-002", "route_raw": route}])["data"]["rows"]
    summary = row["route_summary"]
    bound = next(op for op in form["operations"] if op["sequence"] == 10)
    assert form["changes"]["same_sequence_changed"] == [10] and form["changes"]["added"] == [20]
    assert bound["op_type_ref"] is not None and bound["source_suggestion"] == "internal"
    assert bound["issues"] == [] and bound["pending"] is None
    assert "已自动匹配已登记同名工种" in bound["basis"] and "名称已改为另一已登记工种" not in bound["basis"]
    assert summary["can_confirm_route"] and summary["diagnostics"] == []
    assert summary["counts"] == form["counts"] == {"operations": 2, "recognized": 2, "unknown": 0}

    # B05 + A01：四入口（表单/路线文件/显选补绑/全选补绑）共享补绑搭台：
    # 孤立策略改不影响实际合并段 -> 200 无组；真实成组变化 -> 四入口均 409 stale_write；重检后精确落库合并组。
    route_pair, route_iso = "10: 待补外协；20: 待补外协", "10: 待补外协"
    pair_entries = (("form", "B05-FORM"), ("file", "B05-FILE"), ("explicit", "B05-MATCH"), ("scope", "B05-SCOPE"))
    race_entries = (("explicit", "B05-RACE-EXP"), ("scope", "B05-RACE-SCP"))
    iso_entries = (("scope", "ISO-SCOPE"), ("form", "ISO-FORM"), ("file", "ISO-FILE"), ("explicit", "ISO-MATCH"))
    for _, code in pair_entries + race_entries + iso_entries:
        raw = route_pair if code.startswith("B05-") else route_iso
        file_api.execute(
            "INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) VALUES (?, ?, NULL, 'no')", (code, code)
        )
        file_api.confirm("route_confirm", {"route": {"mode": "text", "route_raw": raw}, "discard_group_refs": []}, code)
    file_api.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('B05-EX','待补外协','external')")
    file_api.execute("INSERT INTO WorkbenchOpTypePolicies(op_type_id,default_merge_mode) VALUES ('B05-EX','separate')")
    file_api.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('PROC-S','B05-EX')")

    def _entry_preview(entry, code, raw):
        if entry == "form":
            return success(file_api.post("route-preview", {"mode": "text", "route_raw": raw}, code))["data"]
        if entry == "file":
            return file_api.preview_rows("route", [{"business_code": code, "route_raw": raw}])
        scope = {} if entry == "explicit" else {"query": code}
        body = {
            "refs": [file_api.ref(code=code)] if entry == "explicit" else [],
            "scope": scope,
        }
        return success(file_api.client.post(BASE + "/process/parts/match-op-types-preview", json=body))["data"]

    def _entry_confirm(entry, code, raw, prev, key):
        if entry == "form":
            return file_api.client.post(
                f"{BASE}/process/{file_api.ref(code=code)}/route_confirm",
                json={
                    "request_key": key,
                    "input": {"preview_ref": prev["preview_ref"], "discard_group_refs": []},
                },
            )
        if entry == "file":
            return file_api.file_post("route", "confirm", {**file_api.file_body(prev), "request_key": key})
        return file_api.client.post(
            BASE + "/process/parts/match-op-types-confirm",
            json={
                "request_key": key,
                "input": {"preview_ref": prev["preview_ref"]},
            },
        )

    # 1) 两道连续外协在 separate 下预检后翻转为 merged：四入口原票均须 409 stale_write
    stale_previews = [(e, c, _entry_preview(e, c, route_pair)) for e, c in pair_entries]
    file_api.execute("UPDATE WorkbenchOpTypePolicies SET default_merge_mode='merged' WHERE op_type_id='B05-EX'")
    for e, c, prev in stale_previews:
        rejected(_entry_confirm(e, c, route_pair, prev, f"b05-stale-request-{e}"), "stale_write", 409)

    # 2) 重检后四入口确认均自动建合并外协组，核完整活成员序号与组引用表
    for e, c in pair_entries:
        fresh = _entry_preview(e, c, route_pair)
        assert success(_entry_confirm(e, c, route_pair, fresh, f"b05-commit-request-{e}"))["result"] == "committed"
        detail = file_api.detail(c)["data"]
        assert len(detail["external_groups"]) == 1
        grp = detail["external_groups"][0]
        assert (grp["start_sequence"], grp["end_sequence"], grp["merge_mode"]) == (10, 20, "merged")
        assert [
            (op["sequence"], op["external_group_ref"]) for op in detail["operations"] if op["status"] == "active"
        ] == [(10, grp["ref"]), (20, grp["ref"])]

    # 3) 单道孤立外协在 merged 下预检后策略改为 separate（实际无段变化）：四入口原票均 200 committed 且无组
    iso_previews = [(e, c, _entry_preview(e, c, route_iso)) for e, c in iso_entries]
    file_api.execute("UPDATE WorkbenchOpTypePolicies SET default_merge_mode='separate' WHERE op_type_id='B05-EX'")
    for e, c, prev in iso_previews:
        assert success(_entry_confirm(e, c, route_iso, prev, f"b05-iso-request-{e}"))["result"] == "committed"
        detail = file_api.detail(c)["data"]
        assert detail["external_groups"] == []
        assert [
            (op["sequence"], op["external_group_ref"]) for op in detail["operations"] if op["status"] == "active"
        ] == [(10, None)]

    # 4) W5A：确认读完成之后、拿写锁之前工种默认合并策略从 separate 翻转为 merged，内部域修订必须拦截旧票
    from core.services.workbench.process.op_type_match import WorkbenchProcessOpTypeMatchService

    for entry, code in race_entries:
        file_api.execute("UPDATE WorkbenchOpTypePolicies SET default_merge_mode='separate' WHERE op_type_id='B05-EX'")
        race_prev = _entry_preview(entry, code, route_pair)
        original_check = WorkbenchProcessOpTypeMatchService.check_confirm
        flipped = []

        def _flip_policy_after_read(svc, preview_obj, reads, _orig=original_check, _flipped=flipped):
            if not _flipped:
                _flipped.append(True)
                file_api.execute(
                    "UPDATE WorkbenchOpTypePolicies SET default_merge_mode='merged' WHERE op_type_id='B05-EX'"
                )
            return _orig(svc, preview_obj, reads)

        WorkbenchProcessOpTypeMatchService.check_confirm = _flip_policy_after_read
        try:
            rejected(_entry_confirm(entry, code, route_pair, race_prev, f"b05-race-req-{entry}"), "stale_write", 409)
        finally:
            WorkbenchProcessOpTypeMatchService.check_confirm = original_check
        assert file_api.detail(code)["data"]["external_groups"] == []


def test_hours_file_import_writes_operation_hours_and_merged_group_cycle(file_api):
    """工时导入写入工序与组周期；目标工种改名 409、未入文件独立工种改名 200（A01/M05），零件改名同步活批次（M08）。"""
    file_api.prepare()
    # A01+M05：先对第 10 序预检，再改名 PROC-IN -> 原票 409 stale_write；导出/预检/核对均认绑定生效名。
    pre_rename_hours = file_api.preview_rows("hours", [{"business_code": PART, "sequence": 10, "unit_hours": 1.25}])
    file_api.execute("UPDATE OpTypes SET name='数控精车' WHERE op_type_id='PROC-IN'")
    rejected(file_api.file_post("hours", "confirm", file_api.file_body(pre_rename_hours)), "stale_write", 409)

    _, exp_dl = file_api.export("hours", selection="explicit", refs=[file_api.ref(), file_api.ref(code="PROC-003")])
    from core.services.workbench.process.file_codec import decode_process_file

    exported_rows, _ = decode_process_file("hours", exp_dl.data, "csv")
    by_key = {(r["values"]["business_code"], r["values"]["sequence"]): r["values"] for r in exported_rows}
    assert by_key[(PART, 10)]["op_type_name"] == "数控精车"
    assert "op_type_name" not in by_key[("PROC-003", 10)]

    stale_name_prev = file_api.preview_rows(
        "hours", [{"business_code": PART, "sequence": 10, "op_type_name": "车削", "unit_hours": 1.25}]
    )["data"]
    assert not stale_name_prev["can_confirm"]
    assert stale_name_prev["rows"][0]["before"]["op_type_name"] == "数控精车"

    # A01：只含第 10、20 序的文件预检后改名未入文件的独立工种 PROC-Q，原票直接 200 committed。
    preview_10_20 = file_api.preview_rows(
        "hours",
        [
            {
                "business_code": PART,
                "sequence": 10,
                "op_type_name": "数控精车",
                "setup_hours": 0.75,
                "unit_hours": 1.25,
            },
            {"business_code": PART, "sequence": 20, "group_total_days": 8.5},
        ],
    )
    assert preview_10_20["data"]["can_confirm"], preview_10_20
    file_api.execute("UPDATE OpTypes SET name='终检' WHERE op_type_id='PROC-Q'")
    receipt = success(file_api.file_post("hours", "confirm", file_api.file_body(preview_10_20)))
    assert receipt["result"] == "committed"
    assert [row["result"] for row in receipt["data"]["rows"]] == ["committed", "committed"]
    preview_30 = file_api.preview_rows(
        "hours", [{"business_code": PART, "sequence": 30, "setup_hours": 0.25, "unit_hours": 0.75}]
    )
    assert success(file_api.file_post("hours", "confirm", file_api.file_body(preview_30)))["result"] == "committed"
    with file_api.database() as conn:
        saved = {
            row[0]: (row[1], row[2], row[3])
            for row in conn.execute(
                "SELECT seq, setup_us, unit_us, ext_us FROM PartOperations WHERE part_no=? ORDER BY seq",
                (PART,),
            ).fetchall()
        }
        group_us = conn.execute("SELECT total_us FROM ExternalGroups WHERE group_id='PROC-G'").fetchone()[0]
        part_hours_stamp = conn.execute("SELECT hours_confirmed_at FROM Parts WHERE part_no=?", (PART,)).fetchone()[0]
    assert saved == {
        10: (2_700_000_000, 4_500_000_000, None),
        20: (None, None, 280_800_000_000),
        25: (None, None, 280_800_000_000),
        30: (900_000_000, 2_700_000_000, None),
    }
    assert group_us == 734_400_000_000
    assert part_hours_stamp is not None

    # M08：路线文件改零件名称同事务同步关联活批次 Batches.part_name。
    rename_prev = file_api.preview_rows("route", [{"business_code": PART, "label": "新轴套名称"}])
    assert rename_prev["data"]["can_confirm"], rename_prev
    assert success(file_api.file_post("route", "confirm", file_api.file_body(rename_prev)))["result"] == "committed"
    with file_api.database() as conn:
        assert conn.execute("SELECT part_name FROM Batches WHERE batch_id='PROC-B'").fetchone()[0] == "新轴套名称"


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
    assert row["has_batch_reference"] is False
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
    """零单件工时复核退场后，工时文件不再返回 zero_review_required，写入 unit_hours=0 直接通过并结算。"""
    file_api.prepare()
    file_api.execute("UPDATE PartOperations SET setup_us=0, unit_us=0 WHERE part_no=? AND seq=10", (PART,))
    preview = file_api.preview_rows(
        "hours",
        [
            {"business_code": PART, "sequence": 10, "setup_hours": 0, "unit_hours": 0},
            {"business_code": PART, "sequence": 30, "setup_hours": 0.25, "unit_hours": 0},
        ],
    )
    data = preview["data"]
    assert data["can_confirm"] is True, data
    assert "zero_review_required" not in data, data
    by_seq = {row["sequence"]: row for row in data["rows"]}
    assert by_seq[10]["result"] == "unchanged" and by_seq[10]["requires_confirmation"] is False
    assert by_seq[30]["result"] == "update" and by_seq[30]["requires_confirmation"] is False

    receipt = success(file_api.file_post("hours", "confirm", file_api.file_body(preview)))
    assert receipt["result"] == "committed"
    with file_api.database() as conn:
        saved = conn.execute(
            "SELECT setup_us, unit_us, hours_confirmed_at FROM PartOperations WHERE part_no=? AND seq=30",
            (PART,),
        ).fetchone()
    assert (saved[0], saved[1]) == (900_000_000, 0) and saved[2] is not None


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

    # M04 + A05：紧凑路线 7+2 精确诊断表（全路线末片判定、非法/中间/重复裸序号），同时保逐行 A1-2 与两合法格式。
    bad_compact_cases = (
        (
            "0-20车削",
            [
                ("missing_operation_name", "工序0缺少工种名称。", None),
                ("invalid_sequence", "工序号必须是正整数，而且不能超出可用范围。", None),
            ],
        ),
        (
            "１０→20车削",
            [
                ("missing_operation_name", "工序１０缺少工种名称。", None),
                ("invalid_sequence", "工序号必须是正整数，而且不能超出可用范围。", None),
            ],
        ),
        ("10车削→20→30检验", [("missing_operation_name", "工序20缺少工种名称。", 20)]),
        (
            "10车削;0;30检验",
            [
                ("missing_operation_name", "工序0缺少工种名称。", None),
                ("invalid_sequence", "工序号必须是正整数，而且不能超出可用范围。", None),
            ],
        ),
        (
            "10车削→0",
            [
                ("missing_operation_name", "工艺路线尾部工序号 0 缺少工种名", None),
                ("invalid_sequence", "最后一道工序号必须是正整数，而且不能超出可用范围。", None),
            ],
        ),
        ("10车削→20", [("missing_operation_name", "工艺路线尾部工序号 20 缺少工种名", 20)]),
        (
            "10车削→10→30检验",
            [
                ("missing_operation_name", "工序10缺少工种名称。", 10),
                ("duplicate_sequence", "工序号10重复出现，未自动合并或丢弃。", 10),
            ],
        ),
    )
    for bad_compact, expected_diags in bad_compact_cases:
        bad_res = success(file_api.post("route-preview", {"mode": "text", "route_raw": bad_compact}, "PROC-002"))[
            "data"
        ]
        assert bad_res["can_confirm_route"] is False
        assert [(d["code"], d["message"], d.get("sequence")) for d in bad_res["diagnostics"]] == expected_diags
    assert success(file_api.post("route-preview", {"mode": "rows", "rows": [{"seq": 10, "op_type_name": "A1-2"}]}))[
        "data"
    ]["can_confirm_route"]
    for raw_ok, expected_ops in (
        ("10-车削 20检验", [(10, "车削"), (20, "检验")]),
        ("10: A-10;20: 5轴", [(10, "A-10"), (20, "5轴")]),
    ):
        ok_res = success(file_api.post("route-preview", {"mode": "text", "route_raw": raw_ok}))["data"]
        assert (
            ok_res["can_confirm_route"]
            and [(op["sequence"], op["op_type_name"]) for op in ok_res["operations"]] == expected_ops
        )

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
    assert (
        success(file_api.file_post("route", "confirm", file_api.file_body(ok_route_preview)))["result"] == "committed"
    )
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
            bad_bytes = f"图号,工序,单件工时（小时）\r\nSEQ-MAX-PART,{beyond},1.5\r\n".encode("utf-8-sig")
            nonpos_bytes = "图号,工序,单件工时（小时）\r\nSEQ-MAX-PART,0,1.5\r\nSEQ-MAX-PART,-5,1.5\r\n".encode(
                "utf-8-sig"
            )
        else:
            wb = openpyxl.Workbook()
            ws = wb.worksheets[0]
            ws.append(["图号", "工序", "单件工时（小时）"])
            ws.append(["SEQ-MAX-PART", str(beyond), 1.5])
            buf = BytesIO()
            wb.save(buf)
            bad_bytes = buf.getvalue()

            wb_nonpos = openpyxl.Workbook()
            ws_nonpos = wb_nonpos.worksheets[0]
            ws_nonpos.append(["图号", "工序", "单件工时（小时）"])
            ws_nonpos.append(["SEQ-MAX-PART", 0, 1.5])
            ws_nonpos.append(["SEQ-MAX-PART", -5, 1.5])
            buf_nonpos = BytesIO()
            wb_nonpos.save(buf_nonpos)
            nonpos_bytes = buf_nonpos.getvalue()
        bad_hours = success(file_api.upload("hours", bad_bytes, fmt=fmt))["data"]
        assert bad_hours["can_confirm"] is False
        assert bad_hours["rows"][0]["errors"] == [
            {
                "row": 2,
                "field": "sequence",
                "code": "invalid_input",
                "message": "工序超出了允许的最大整数范围，请填小一些的正整数。",
            }
        ]
        nonpos_hours = success(file_api.upload("hours", nonpos_bytes, fmt=fmt))["data"]
        assert nonpos_hours["can_confirm"] is False
        assert nonpos_hours["rows"][0]["errors"] == [
            {
                "row": 2,
                "field": "sequence",
                "code": "invalid_input",
                "message": "工序必须填写大于等于 1 的正整数。",
            }
        ]
        expected_neg_msg = (
            "工序必须填写正整数，不接受小数、科学记数法或单位。"
            if fmt == "csv"
            else "工序必须填写大于等于 1 的正整数。"
        )
        assert nonpos_hours["rows"][1]["errors"] == [
            {
                "row": 3,
                "field": "sequence",
                "code": "invalid_input",
                "message": expected_neg_msg,
            }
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
    _, download = file_api.export("route", selection="explicit", refs=[part_ref])
    assert download.headers["X-Workbench-Row-Count"] == "1"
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
    _, near_download = file_api.export("route", selection="explicit", refs=[near_ref])
    assert near_download.headers["X-Workbench-Row-Count"] == "1"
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
    assert export_route_text(ultra_compact_ops, {"route_parsed": "yes", "route_raw": ultra_raw}) == ultra_raw


def test_single_part_hours_file_rejects_a_foreign_code_and_xlsx_keeps_carriage_returns(file_api):
    """R2-OD-11/R3-OD-5：单零件工时拒绝异图号；工艺 XLSX 往返回读保真回车。"""
    # R2-OD-11：单零件工时导入遇到异图号报“这一行不属于当前零件”。
    target_ref = file_api.ref()
    foreign_hours = encode_process_file(
        "hours", [{"business_code": "OTHER-PART", "sequence": 10, "unit_hours": 1.0}], "csv"
    ).content
    foreign_preview = success(file_api.upload("hours", foreign_hours, fmt="csv", target=target_ref))["data"]
    assert foreign_preview["can_confirm"] is False
    assert foreign_preview["rows"][0]["errors"] == [
        {
            "row": 2,
            "field": "business_code",
            "code": "invalid_input",
            "message": "这一行不属于当前零件。请只导入当前零件的工序。",
        }
    ]

    # R3-OD-5：端到端验证工艺 XLSX 往返回读保真 \r 与 \r\n（兼容有/无 lxml）。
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


def test_route_file_rejects_whitespace_only_text_on_create_and_keeps_verbatim_roundtrip(file_api):
    """X04：新建与更新统一拒收纯空格备注/名称，已有零件原样回导仍判 unchanged。"""
    preview = file_api.preview_rows(
        "route",
        [
            {"business_code": "WS-NEW-01", "label": "新零件", "remark": "   "},
            {"business_code": "WS-NEW-02", "label": "   ", "remark": ""},
            {
                "business_code": PART,
                "label": "轴套",
                "route_raw": "10车削20热处理25热处理30检验",
                "remark": "旧备注必须保留",
            },
        ],
    )["data"]
    assert preview["can_confirm"] is False
    by_code = {row["business_code"]: row for row in preview["rows"]}
    assert by_code["WS-NEW-01"]["result"] == "rejected"
    assert by_code["WS-NEW-01"]["errors"][0]["field"] == "remark"
    assert "留空格不算清除" in by_code["WS-NEW-01"]["errors"][0]["message"]
    assert by_code["WS-NEW-02"]["result"] == "rejected"
    assert by_code["WS-NEW-02"]["errors"][0]["field"] == "label"
    assert by_code[PART]["result"] == "unchanged"


def test_hours_file_permissive_merged_group_and_source_ready_checks(file_api):
    """X06 + K14：合并外协组多行填同值放行、填异值拒收；归属未齐改单道/改组各报一次 stage_not_ready，原样回导判 unchanged。"""
    # 1. 同组 20/25 填相同 group_total_days=6 放行落库。
    same_prev = file_api.preview_rows(
        "hours",
        [
            {"business_code": PART, "sequence": 20, "group_total_days": 6},
            {"business_code": PART, "sequence": 25, "group_total_days": 6},
        ],
    )
    assert same_prev["data"]["can_confirm"] is True, same_prev
    assert same_prev["data"]["rows"][0]["route_summary"] is None
    assert success(file_api.file_post("hours", "confirm", file_api.file_body(same_prev)))["result"] == "committed"
    with file_api.database() as conn:
        assert (
            conn.execute("SELECT total_us FROM ExternalGroups WHERE group_id='PROC-G'").fetchone()[0] == 518_400_000_000
        )

    # 2. 同组 20/25 填异值 5 与 6 整组拒收 group_value_conflict。
    conflict_prev = file_api.preview_rows(
        "hours",
        [
            {"business_code": PART, "sequence": 20, "group_total_days": 5},
            {"business_code": PART, "sequence": 25, "group_total_days": 6},
        ],
    )["data"]
    assert conflict_prev["can_confirm"] is False
    assert [row["sequence"] for row in conflict_prev["rows"]] == [20, 25]
    assert all(row["errors"][0]["code"] == "group_value_conflict" for row in conflict_prev["rows"])

    # 3. 通过正规业务入口构造双外协工种混合组，撤去喷涂能力形成真实半就绪合并组（10/25 序清章、20 序保留章）：
    # 改单道或单独改 20/25 序合并组周期均报一次 stage_not_ready，25 序原值 6 天回导 unchanged，恢复能力后导入放行。
    paint_ref = success(
        file_api.client.post(
            BASE + "/entities/op_type/create",
            json={
                "request_key": "mix-group-create-paint-op",
                "input": {"business_code": "PROC-PAINT", "label": "喷涂", "fields": {"category": "external"}},
            },
        )
    )["data"]["entity_ref"]
    heat_ref = file_api.ref("op_type", "PROC-EX")

    dual_ref = success(
        file_api.client.post(
            BASE + "/entities/supplier/create",
            json={
                "request_key": "mix-group-create-dual-supplier",
                "input": {
                    "business_code": "PROC-DUAL",
                    "label": "双工种外协厂",
                    "fields": {"default_days": 3, "status": "active"},
                    "relationships": {"op_type_refs": [heat_ref, paint_ref]},
                },
            },
        )
    )["data"]["entity_ref"]

    mix_part = "MIX-GROUP-01"
    create_prev = file_api.preview_rows(
        "route",
        [{"business_code": mix_part, "label": "混合外协件", "route_raw": "10喷涂20热处理25喷涂"}],
    )
    assert create_prev["data"]["can_confirm"] is True, create_prev
    assert success(file_api.file_post("route", "confirm", file_api.file_body(create_prev)))["result"] == "committed"

    op_by_seq = {
        op["sequence"]: op for op in file_api.detail(mix_part)["data"]["operations"] if op["status"] == "active"
    }
    file_api.confirm(
        "source_confirm",
        {
            "operations": [
                {
                    "ref": op_by_seq[seq]["ref"],
                    "source": "external",
                    "op_type_ref": op_by_seq[seq]["op_type_ref"],
                    "supplier_ref": dual_ref,
                }
                for seq in (10, 20, 25)
            ],
            "discard_group_refs": [],
        },
        mix_part,
    )
    file_api.confirm(
        "groups_confirm",
        {
            "groups": [
                {
                    "ref": None,
                    "operation_refs": [op_by_seq[20]["ref"], op_by_seq[25]["ref"]],
                    "supplier_ref": dual_ref,
                    "total_days": 6,
                }
            ],
            "discard_group_refs": [],
        },
        mix_part,
    )
    seed_hours_prev = file_api.preview_rows("hours", [{"business_code": mix_part, "sequence": 10, "external_days": 3}])
    assert seed_hours_prev["data"]["can_confirm"] is True, seed_hours_prev
    assert success(file_api.file_post("hours", "confirm", file_api.file_body(seed_hours_prev)))["result"] in (
        "committed",
        "unchanged",
    )

    def _op_stamps():
        with file_api.database() as conn:
            return {
                row["seq"]: (row["source_confirmed_at"] is not None, row["hours_confirmed_at"] is not None)
                for row in conn.execute(
                    "SELECT seq, source_confirmed_at, hours_confirmed_at FROM PartOperations "
                    "WHERE part_no=? AND status='active' ORDER BY seq",
                    (mix_part,),
                )
            }

    assert _op_stamps() == {10: (True, True), 20: (True, True), 25: (True, True)}

    # 撤去双工种供应商的喷涂能力：真实结算令 10、25 序清章而 20 序（热处理）保留确认章。
    dual_rev = success(file_api.client.get(BASE + "/entities/supplier/" + dual_ref))["data"]["revision"]
    assert (
        success(
            file_api.client.post(
                BASE + "/entities/supplier/" + dual_ref + "/update",
                json={
                    "request_key": "mix-group-withdraw-paint",
                    "input": {"expected_revision": dual_rev, "relationships": {"op_type_refs": [heat_ref]}},
                },
            )
        )["result"]
        == "committed"
    )
    assert _op_stamps() == {10: (False, False), 20: (True, True), 25: (False, False)}

    unready_prev = file_api.preview_rows(
        "hours",
        [
            {"business_code": mix_part, "sequence": 10, "external_days": 4},
            {"business_code": mix_part, "sequence": 20, "group_total_days": 7},
        ],
    )["data"]
    assert unready_prev["can_confirm"] is False
    by_seq = {row["sequence"]: row for row in unready_prev["rows"]}
    assert [e["code"] for e in by_seq[10]["errors"]] == ["stage_not_ready"]
    assert [e["code"] for e in by_seq[20]["errors"]] == ["stage_not_ready"]

    only_20_prev = file_api.preview_rows("hours", [{"business_code": mix_part, "sequence": 20, "group_total_days": 7}])[
        "data"
    ]
    assert only_20_prev["can_confirm"] is False
    assert [e["code"] for e in only_20_prev["rows"][0]["errors"]] == ["stage_not_ready"]

    only_25_prev = file_api.preview_rows("hours", [{"business_code": mix_part, "sequence": 25, "group_total_days": 7}])[
        "data"
    ]
    assert only_25_prev["can_confirm"] is False
    assert [e["code"] for e in only_25_prev["rows"][0]["errors"]] == ["stage_not_ready"]

    unchanged_prev = file_api.preview_rows(
        "hours", [{"business_code": mix_part, "sequence": 25, "group_total_days": 6}]
    )["data"]
    assert unchanged_prev["can_confirm"] is True
    assert unchanged_prev["rows"][0]["result"] == "unchanged"

    # 恢复供应商喷涂能力并确认归属后，单道工时与合并组周期导入正常通过落库。
    restore_rev = success(file_api.client.get(BASE + "/entities/supplier/" + dual_ref))["data"]["revision"]
    assert (
        success(
            file_api.client.post(
                BASE + "/entities/supplier/" + dual_ref + "/update",
                json={
                    "request_key": "mix-group-restore-paint",
                    "input": {
                        "expected_revision": restore_rev,
                        "relationships": {"op_type_refs": [heat_ref, paint_ref]},
                    },
                },
            )
        )["result"]
        == "committed"
    )
    assert file_api.confirm("source_confirm", file_api.source(mix_part), mix_part)["result"] in (
        "committed",
        "unchanged",
    )
    assert _op_stamps() == {10: (True, True), 20: (True, True), 25: (True, True)}

    ready_prev = file_api.preview_rows(
        "hours",
        [
            {"business_code": mix_part, "sequence": 10, "external_days": 4},
            {"business_code": mix_part, "sequence": 20, "group_total_days": 7},
        ],
    )
    assert ready_prev["data"]["can_confirm"] is True, ready_prev
    assert success(file_api.file_post("hours", "confirm", file_api.file_body(ready_prev)))["result"] == "committed"
    with file_api.database() as conn:
        assert (
            conn.execute("SELECT ext_us FROM PartOperations WHERE part_no=? AND seq=10", (mix_part,)).fetchone()[0]
            == 345_600_000_000
        )
        assert (
            conn.execute("SELECT total_us FROM ExternalGroups WHERE part_no=?", (mix_part,)).fetchone()[0]
            == 604_800_000_000
        )


def test_route_file_display_summary_skips_confirm_and_keeps_unbound_supplier_rename_current(file_api, monkeypatch):
    """K08：route_summary 仅在预检展示组装，改未绑定供应商名不使写票过期，确认 0 次构造 summary，且问题清单仍可下载。"""
    from core.services.workbench.process import files as process_files_mod

    # 1. 同义路线（不保存新路线，仅改备注）预检有 route_summary，但确认阶段 0 次构造 route_summary，改供应商名不使写票过期。
    prev = file_api.preview_rows(
        "route",
        [
            {
                "business_code": PART,
                "route_raw": "10车削20热处理25热处理30检验",
                "remark": "仅改备注不改路线",
            }
        ],
    )
    assert prev["data"]["can_confirm"] is True
    assert prev["data"]["rows"][0]["route_summary"] is not None
    file_api.execute("UPDATE Suppliers SET name='热处理厂改名' WHERE supplier_id='PROC-S'")

    calls = []
    orig_summary = process_files_mod.route_summary

    def _spy_summary(plan):
        calls.append(plan)
        return orig_summary(plan)

    monkeypatch.setattr(process_files_mod, "route_summary", _spy_summary)
    receipt = success(file_api.file_post("route", "confirm", file_api.file_body(prev)))
    assert receipt["result"] == "committed"
    assert calls == []

    # 2. 无效路线行保留预检仍包含 route_summary.diagnostics，问题清单 CSV 可正常导出逐条诊断。
    monkeypatch.setattr(process_files_mod, "route_summary", orig_summary)
    bad = file_api.preview_rows("route", [{"business_code": PART, "route_raw": "10车削10检验"}])["data"]
    assert bad["can_confirm"] is False and bad["rows"][0]["route_summary"] is not None
    issues_resp = file_api.client.get(
        BASE + "/process-files/route/import-errors", query_string={"preview_ref": bad["preview_ref"]}
    )
    assert issues_resp.status_code == 200
    assert "重复" in issues_resp.data.decode("utf-8-sig")


def test_process_stage_unchanged_saves_short_circuit_without_resettling(file_api, monkeypatch):
    """K07/B03：route/groups/source/hours 四阶段原样提交均直接返回 unchanged 且跳过 settle_part_workflows。"""
    from core.services.workbench.process import mutations as mutations_mod
    from tests.workbench.wb_web_api_support import process_hours_input

    detail = file_api.detail(PART)["data"]
    grp = detail["external_groups"][0]
    groups_payload = {
        "groups": [
            {
                "ref": grp["ref"],
                "operation_refs": [op["ref"] for op in detail["operations"] if op["external_group_ref"] == grp["ref"]],
                "supplier_ref": grp["supplier_ref"],
                "total_days": grp["total_days"],
            }
        ],
        "discard_group_refs": [],
    }
    with file_api.database() as conn:
        hours_payload = process_hours_input(conn, PART)

    settled_calls = []
    orig_settle = mutations_mod.settle_part_workflows

    def _spy_settle(conn, part_nos, *, now):
        settled_calls.append(list(part_nos))
        return orig_settle(conn, part_nos, now=now)

    monkeypatch.setattr(mutations_mod, "settle_part_workflows", _spy_settle)
    assert (
        file_api.confirm("route_confirm", {"route": file_api.route(PART), "discard_group_refs": []}, PART)["result"]
        == "unchanged"
    )
    assert file_api.confirm("groups_confirm", groups_payload, PART)["result"] == "unchanged"
    assert file_api.confirm("source_confirm", file_api.source(PART), PART)["result"] == "unchanged"
    assert file_api.confirm("hours_confirm", hours_payload, PART)["result"] == "unchanged"
    assert settled_calls == []


def test_route_file_mixed_create_and_text_update_skips_redundant_settlement(file_api, monkeypatch):
    """X07：新建无路线零件与纯改名称备注不结算工作流章，批量新建取 ref 正常，空 batch_counts 早返。"""
    from core.services.workbench.process import file_route as file_route_mod
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

    settled_batches = []
    orig_settle = file_route_mod.settle_part_workflows

    def _spy_settle(conn, part_nos, *, now):
        settled_batches.append(set(part_nos))
        return orig_settle(conn, part_nos, now=now)

    monkeypatch.setattr(file_route_mod, "settle_part_workflows", _spy_settle)

    mixed = file_api.preview_rows(
        "route",
        [
            {"business_code": "X07-NOROUTE", "label": "无路线新件", "remark": "仅建档"},
            {"business_code": "PROC-002", "label": "空路线改名", "remark": "纯改备注"},
            {"business_code": "X07-WITHROUTE", "label": "带路线新件", "route_raw": "10车削"},
        ],
    )
    assert mixed["data"]["can_confirm"] is True
    receipt = success(file_api.file_post("route", "confirm", file_api.file_body(mixed)))
    assert receipt["result"] == "committed"
    assert settled_batches == [{"X07-WITHROUTE"}]
    by_code = {row["business_code"]: row for row in receipt["data"]["rows"]}
    assert by_code["X07-NOROUTE"]["entity_ref"] == file_api.ref(code="X07-NOROUTE")
    assert by_code["X07-WITHROUTE"]["entity_ref"] == file_api.ref(code="X07-WITHROUTE")

    # 纯新建无路线零件 + 纯改备注：0 次 settle_part_workflows。
    settled_batches.clear()
    no_route_prev = file_api.preview_rows(
        "route",
        [
            {"business_code": "X07-NOROUTE-2", "label": "无路线新件二"},
            {"business_code": "X07-NOROUTE", "remark": "再改备注"},
        ],
    )
    assert success(file_api.file_post("route", "confirm", file_api.file_body(no_route_prev)))["result"] == "committed"
    assert settled_batches == []
    with file_api.database() as conn:
        assert WorkbenchProcessQueryRepository(conn).batch_counts([]) == {}
        stamp = conn.execute("SELECT route_confirmed_at FROM Parts WHERE part_no='X07-NOROUTE-2'").fetchone()[0]
        assert stamp is None


def test_process_detail_supplier_candidates_and_export_templates_carry_header_notes(file_api):
    """K13 + X11：工艺详情 supplier_candidates 复用 ref 映射；三类真实导出在数据文件无批注、模板文件含表头批注与填写说明页。"""
    from io import BytesIO

    import openpyxl

    from core.services.workbench.facts import file_writer as facts_writer
    from core.services.workbench.material import file_codec as material_codec
    from core.services.workbench.process import file_writer as process_writer

    # K13
    detail = file_api.detail(PART)["data"]
    assert detail["supplier_candidates"] == {file_api.ref("op_type", "PROC-EX"): [file_api.ref("supplier", "PROC-S")]}

    # X11：三类真实 CSV/XLSX 数据导出与模板导出行为（数据导出不带模板批注，模板导出带表头批注与填写说明页）。
    for csv_dl, first_header in (
        (process_writer.write_csv("route", []), "图号"),
        (facts_writer.write_resource_file("op_type", [], "csv", template=False), "编号"),
        (material_codec.write_material_file([], "csv", template=False), "物料编号"),
    ):
        assert csv_dl.content.decode("utf-8-sig").startswith(first_header)

    for data_dl in (
        process_writer.write_xlsx("route", [], template=False),
        facts_writer.write_resource_file("op_type", [], "xlsx", template=False),
        material_codec.write_material_file([], "xlsx", template=False),
    ):
        wb = openpyxl.load_workbook(BytesIO(data_dl.content))
        try:
            assert "填写说明" in wb.sheetnames
            assert wb.worksheets[0]["A1"].comment is None
        finally:
            wb.close()

    for tpl_dl in (
        process_writer.write_xlsx("route", [], template=True),
        facts_writer.write_resource_file("op_type", [], "xlsx", template=True),
        material_codec.write_material_file([], "xlsx", template=True),
    ):
        wb = openpyxl.load_workbook(BytesIO(tpl_dl.content))
        try:
            assert "填写说明" in wb.sheetnames
            assert wb.worksheets[0]["A1"].comment is not None
        finally:
            wb.close()
