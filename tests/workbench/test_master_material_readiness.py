"""The material overview uses the same dated readiness facts as batch maintenance."""

import json
from datetime import date, datetime, timedelta

import pytest
from flask import Blueprint

from tests.workbench.batch_support import create_batch_client, detail, post, ref_for
from web.runtime_host import install_wall_clock

BASE = "/api/workbench/v1/master-overview"
SCOPE = {"domain": "material", "view": "entities"}


@pytest.fixture
def overview_client(schema_conn):
    client = create_batch_client(schema_conn)
    schema_conn.execute("DELETE FROM BatchMaterials")
    schema_conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    schema_conn.commit()
    from web.routes.workbench.master_overview import register_master_overview_routes

    bp = Blueprint("master_readiness", __name__)
    register_master_overview_routes(bp)
    client.application.register_blueprint(bp)
    return client


def _save(client, available, arrivals=()):
    response = post(client, "materials_update", {"rows": [{
        "row_key": None, "material_ref": ref_for(client, "material", "MAT1"),
        "required_quantity": 10, "available_quantity": available,
        "operation_ref": None, "arrivals": list(arrivals)}], "removed_keys": []})
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _overview(client):
    response = client.get(BASE, query_string={"scope": json.dumps(SCOPE)})
    assert response.status_code == 200, response.get_json()
    data = response.get_json()
    entity = next(row for row in data["data"]["rows"] if row["business_code"] == "MAT1")
    return data, entity


def _section(client, result, entity, section):
    query = {"scope": json.dumps(SCOPE), "snapshot_ref": result["meta"]["snapshot_ref"], "section": section}
    path = BASE + "/entities/material/" + entity["ref"]
    response = client.get(path, query_string=query)
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    rows = data["rows"]
    for page in range(2, data["page"]["pages"] + 1):
        response = client.get(path, query_string={**query, "detail_page": page})
        assert response.status_code == 200, response.get_json()
        rows.extend(response.get_json()["data"]["rows"])
    return rows


def test_overview_material_readiness_follows_arrival_day_and_quantity_review(overview_client, monkeypatch, record_property):
    from core.services.workbench.master import overview_facts
    from core.services.workbench.master.overview import MasterOverviewReadScope

    client = overview_client
    client.batch_conn.executemany("INSERT INTO Materials(material_id,name,unit,stock_qty) VALUES (?,?,'kg',0)",
                                 [("R18-" + str(index).zfill(2), "test material") for index in range(20)])
    client.batch_conn.commit()
    original, calls = MasterOverviewReadScope.page, []
    pull_tables, captures = overview_facts.WorkbenchMasterQueryRepository.overview_tables, []

    def page(view, scope, number):
        calls.append(number)
        return original(view, scope, number)

    def capture(repo):
        captures.append(repo)
        return pull_tables(repo)

    query = {"scope": json.dumps(SCOPE), "page": 2}
    with monkeypatch.context() as patch:
        patch.setattr(MasterOverviewReadScope, "page", page)
        patch.setattr(overview_facts.WorkbenchMasterQueryRepository, "overview_tables", capture)
        restored = client.get(BASE, query_string=query)
    assert restored.status_code == 200, restored.get_json()
    direct = restored.get_json()
    assert calls == [2] and direct["data"]["page"]["number"] == 2
    assert direct["data"]["rows"]
    assert len(captures) == 1
    assert direct["data"]["selected_detail"] is None
    record_property("direct_page", 2)
    record_property("page_query_calls", len(calls))
    record_property("data_fields", sorted(direct["data"]))
    repeated = client.get(BASE, query_string={**query, "snapshot_ref": direct["meta"]["snapshot_ref"]}).get_json()
    assert repeated["data"] == direct["data"] and repeated["meta"].keys() == direct["meta"].keys()
    assert repeated["meta"]["request_ref"] != direct["meta"]["request_ref"]
    assert all(repeated["meta"][key] == value for key, value in direct["meta"].items() if key != "request_ref")
    target = direct["data"]["rows"][-1]
    located = client.get(BASE + "/locate/material/" + target["ref"], query_string={
        "scope": json.dumps(SCOPE), "snapshot_ref": direct["meta"]["snapshot_ref"]})
    assert located.status_code == 200, located.get_json()
    assert located.get_json()["data"]["selected_detail"]["entity"]["ref"] == target["ref"]
    missing = client.get(BASE + "/export", query_string={"scope": json.dumps(SCOPE)})
    assert missing.status_code == 409 and missing.get_json()["error"]["code"] == "snapshot_stale"
    # Keep the original readiness oracle's single-material first screen after
    # the independent pagination proof has consumed its temporary rows.
    client.batch_conn.execute("DELETE FROM Materials WHERE material_id GLOB 'R18-*'")
    client.batch_conn.commit()
    tomorrow = date.today() + timedelta(days=1)
    arrival = {"arrival_date": tomorrow.isoformat(), "quantity": 8}
    receipt = _save(client, 2, [arrival])
    assert receipt["data"]["ready_status"] == "partial"
    result, entity = _overview(client)
    assert result["data"]["selected_detail"] is None
    issue = _section(client, result, entity, "issues")[0]
    assert issue["rule"] == "batch_material.pending" and "已到料 2" in issue["evidence"]
    fields = {row["label"]: row["value"] for row in _section(client, result, entity, "fields")}
    assert fields["FREE-001 当前到料数量"] == 2

    tomorrow_noon = datetime.combine(tomorrow, datetime.min.time()).replace(hour=12)
    install_wall_clock(client.application, lambda: tomorrow_noon)
    stale_day = client.get(BASE + "/entities/material/" + entity["ref"], query_string={
        "scope": json.dumps(SCOPE), "snapshot_ref": result["meta"]["snapshot_ref"], "section": "issues"})
    assert stale_day.status_code == 409 and stale_day.get_json()["error"]["code"] == "snapshot_stale"
    result, entity = _overview(client)
    assert entity["status"] == "checked" and entity["issue_count"] == 0
    assert _section(client, result, entity, "issues") == []
    current = client.get(BASE, query_string={"scope": json.dumps(SCOPE), "snapshot_ref": result["meta"]["snapshot_ref"]})
    assert current.status_code == 200, current.get_json()
    download = client.get(BASE + "/export", query_string={"scope": json.dumps(SCOPE), "snapshot_ref": result["meta"]["snapshot_ref"]})
    assert download.status_code == 200 and int(download.headers["X-Workbench-Row-Count"]) == current.get_json()["data"]["page"]["total"]
    changed_scope = client.get(BASE, query_string={"scope": json.dumps({**SCOPE, "query": "other"}), "snapshot_ref": result["meta"]["snapshot_ref"]})
    assert changed_scope.status_code == 409 and changed_scope.get_json()["error"]["code"] == "snapshot_stale"
    client.batch_conn.execute("UPDATE Materials SET remark='updated' WHERE material_id='MAT1'")
    client.batch_conn.commit()
    stale_material = client.get(BASE, query_string={"scope": json.dumps(SCOPE), "snapshot_ref": result["meta"]["snapshot_ref"]})
    assert stale_material.status_code == 409 and stale_material.get_json()["error"]["code"] == "snapshot_stale"

    response = post(client, "update", {"fields": {"quantity": 10}}, key="master-quantity-update-0001")
    assert response.status_code == 200, response.get_json()
    assert detail(client)["data"]["display_ready_status"] is None
    result, entity = _overview(client)
    assert entity["status"] == "attention" and entity["issue_count"] == 1
    issue = _section(client, result, entity, "issues")[0]
    assert issue["rule"] == "batch_material.material_review_required"
    assert issue["target"]["view"] == "batches"
    assert issue["target"]["context"]["entity_ref"] == ref_for(client)
    fields = {row["label"]: row["value"] for row in _section(client, result, entity, "fields")}
    assert fields["FREE-001 批次当前有效齐套"] == "待核对"


@pytest.mark.parametrize("stored_status,reviewed", [("no", False), ("partial", True)])
def test_bad_requirement_does_not_own_other_materials_pending_diagnosis(overview_client, stored_status, reviewed):
    client = overview_client
    conn = client.batch_conn
    conn.execute("INSERT INTO Materials(material_id,name,spec,unit) VALUES ('MAT2','second material','second spec','kg')")
    conn.execute("UPDATE Batches SET ready_status=? WHERE batch_id='FREE-001'", (stored_status,))
    conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('FREE-001','MAT1',5,1,?,5,0)",
        (stored_status,),
    )
    conn.execute(
        "INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) "
        "SELECT id,'2026-02-30',4 FROM BatchMaterials WHERE material_id='MAT1'"
    )
    conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('FREE-001','MAT2',10,2,?,?,0)",
        (stored_status, 5 if reviewed else None),
    )
    conn.commit()

    current = detail(client)["data"]
    assert current["fields"]["ready_status"] == stored_status
    assert current["display_ready_status"] is None and current["materials"]["display_status"] is None
    assert {row["ready_status"] for row in current["materials"]["requirements"]} == {stored_status}

    result, invalid = _overview(client)
    pending = next(row for row in result["data"]["rows"] if row["business_code"] == "MAT2")
    invalid_issues = _section(client, result, invalid, "issues")
    assert [row["rule"] for row in invalid_issues] == ["batch_material.arrivals"]
    invalid_fields = {row["label"]: row for row in _section(client, result, invalid, "fields")}
    assert [invalid_fields["FREE-001 " + label]["state"] for label in ("需求数量", "已有到料数量")] == ["known", "known"]
    pending_issues = _section(client, result, pending, "issues")
    assert [row["rule"] for row in pending_issues] == ["batch_material.pending"]
    assert "已到料 2" in pending_issues[0]["evidence"]
    for material in (invalid, pending):
        fields = {row["label"]: row["value"] for row in _section(client, result, material, "fields")}
        assert fields["FREE-001 批次当前有效齐套"] == "待核对"
    assert invalid_issues[0]["target"] == pending_issues[0]["target"] == {
        "view": "batches", "context": {"entity_ref": ref_for(client)}}

    conn.execute("UPDATE BatchMaterials SET available_qty=10,ready_status='yes' WHERE material_id='MAT2'")
    conn.commit()
    result, _ = _overview(client)
    valid = next(row for row in result["data"]["rows"] if row["business_code"] == "MAT2")
    assert valid["issue_count"] == 0


def test_bad_arrival_date_is_an_arrival_problem_not_corrupt_stock(overview_client):
    # 到料日期列只有 NOT NULL，日期写法由读取侧齐套诊断判断；坏日期只算到料问题，需求量和已有库存仍是已知值。
    conn = overview_client.batch_conn
    conn.execute("INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
                 "reviewed_batch_quantity,quantity_review_required) VALUES ('FREE-001','MAT1',10,2,'partial',5,0)")
    conn.execute("INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) SELECT id,'2026-02-30',3 FROM BatchMaterials")
    conn.commit()

    result, entity = _overview(overview_client)
    fields = {row["label"]: row for row in _section(overview_client, result, entity, "fields")}
    assert [fields["FREE-001 " + label]["state"] for label in ("需求数量", "已有到料数量")] == ["known", "known"]
    assert fields["FREE-001 当前到料数量"]["value"] is None
    assert fields["FREE-001 批次当前有效齐套"]["value"] == "待核对"
    assert [row["rule"] for row in _section(overview_client, result, entity, "issues")] == ["batch_material.arrivals"]


def test_material_display_diagnosis_does_not_make_later_stage_release_eager():
    from core.services.material.stage_availability import MaterialReadiness, MaterialRelease

    batch = {"batch_id": "B1", "quantity": 5, "ready_status": "no"}
    readiness = MaterialReadiness(
        requirements=[{
            "id": 1, "batch_id": "B1", "required_qty": 5, "available_qty": 0, "ready_status": "no",
            "reviewed_batch_quantity": 5, "quantity_review_required": 0,
        }],
        arrivals=[{"requirement_id": 1, "arrival_date": "bad-day", "quantity": 5}],
    )
    release = MaterialRelease(readiness, stages=[{"requirement_id": 1, "operation_id": 2}],
                              operations=[{"id": 2, "batch_id": "B1", "seq": 2, "piece_id": None}], contexts=())
    status, problems = readiness.readiness_state(batch, date.today().isoformat())
    assert status is None and [problem["code"] for problem in problems] == ["material_unknown"]
    assert release.operation_release(batch, {"id": 1, "seq": 1, "piece_id": None}, "stage") == "1900-01-01"


def _overview_entity(client, domain, code):
    scope = json.dumps({"domain": domain, "view": "entities"})
    response = client.get(BASE, query_string={"scope": scope})
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    entity = next(row for row in result["data"]["rows"] if row["business_code"] == code)
    sections = {}
    for section in ("fields", "issues"):
        detail = client.get(BASE + "/entities/" + domain + "/" + entity["ref"], query_string={
            "scope": scope, "snapshot_ref": result["meta"]["snapshot_ref"], "section": section})
        assert detail.status_code == 200, detail.get_json()
        sections[section] = detail.get_json()["data"]["rows"]
    fields = {row["label"]: row["value"] for row in sections["fields"]}
    return entity["status"], fields, [row["rule"] for row in sections["issues"]]


def test_overview_resource_states_use_the_shared_status_words_and_rule(overview_client):
    # 资料总览与资源页同一套叫法；停用原因按同一条判定：只有请假、待复核单独成为状态，其余都算停用。
    conn = overview_client.batch_conn
    conn.executemany("INSERT INTO Operators(operator_id,name,status) VALUES (?,?,'inactive')",
                     [("O-LEAVE", "on leave"), ("O-OFF", "left")])
    conn.executemany("INSERT INTO WorkbenchOperatorProfiles(operator_id,inactive_reason) VALUES (?,?)",
                     [("O-LEAVE", "leave"), ("O-OFF", "disabled")])
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('OT-BOTH','both kinds','both')")
    conn.commit()

    status, fields, _ = _overview_entity(overview_client, "personnel", "O1")
    assert fields["状态"] == "在岗" and "停用原因" not in fields and status != "inactive"
    status, fields, rules = _overview_entity(overview_client, "personnel", "O-LEAVE")
    assert (fields["状态"], fields["停用原因"], status) == ("停用", "请假", "attention") and "status.leave" in rules
    status, fields, rules = _overview_entity(overview_client, "personnel", "O-OFF")
    assert (fields["状态"], fields["停用原因"], status) == ("停用", "停用", "inactive")
    assert not any(rule.startswith("status.") for rule in rules)
    assert _overview_entity(overview_client, "equipment", "M1")[1]["状态"] == "可用"
    assert _overview_entity(overview_client, "supplier", "S1")[1]["状态"] == "启用"
    assert _overview_entity(overview_client, "material", "MAT1")[1]["状态"] == "启用"
    assert _overview_entity(overview_client, "opType", "OT-BOTH")[1]["工种归属"] == "自制和外协都可"

    # 工号是纯数字时，清单 CSV 的“编号”按文本加一撇（打开不丢前导零）；已填项、检查项等计数仍按数写，不加撇。
    import csv
    import io

    conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('0012','数字工号','active')")
    conn.commit()
    scope = json.dumps({"domain": "personnel", "view": "entities"})
    listed = overview_client.get(BASE, query_string={"scope": scope}).get_json()
    entity = next(row for row in listed["data"]["rows"] if row["business_code"] == "0012")
    download = overview_client.get(BASE + "/export", query_string={"scope": scope, "snapshot_ref": listed["meta"]["snapshot_ref"]})
    assert download.status_code == 200, download.get_json()
    exported = {row["编号"]: row for row in csv.DictReader(io.StringIO(download.data.decode("utf-8-sig")))}
    assert (exported["'0012"]["资料类别"], exported["'0012"]["名称"], exported["'0012"]["已填项"], exported["'0012"]["检查项"]) == (
        "人员", "数字工号", str(entity["filled_fields"]), str(entity["checked_fields"]))


@pytest.mark.parametrize("change,status", [
    # 总览不读个人日历：改备注不让读票过期。
    ("UPDATE OperatorCalendar SET remark='改过的备注' WHERE operator_id='O1'", 200),
    ("UPDATE Operators SET remark='改过的备注' WHERE operator_id='O1'", 409),
])
def test_overview_snapshot_binds_only_the_tables_it_reads(overview_client, change, status):
    conn = overview_client.batch_conn
    conn.execute("INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,remark,"
                 "periods_json) VALUES ('O1','2026-12-01','workday',10000,'yes','yes','原备注','[]')")
    conn.commit()
    listed, _ = _overview(overview_client)
    conn.execute(change)
    conn.commit()
    reread = overview_client.get(BASE, query_string={"scope": json.dumps(SCOPE), "snapshot_ref": listed["meta"]["snapshot_ref"]})
    assert reread.status_code == status, reread.get_json()
    if status == 409:
        assert reread.get_json()["error"]["code"] == "snapshot_stale"


_OVERVIEW_FORMAT = "资料总览的查询条件格式不对，请刷新页面后重试。"


@pytest.mark.parametrize("scope,message", [
    ('{"domain": "material", "domain": "part", "view": "entities"}', _OVERVIEW_FORMAT),
    *[('{"domain": "material", "view": "entities", "size": ' + literal + "}", _OVERVIEW_FORMAT)
      for literal in ("NaN", "Infinity", "-Infinity", "1e999")],
    ('{"domain": "material", "view": "entities"', _OVERVIEW_FORMAT),
    # 65536 is counted in UTF-8 bytes: 30000 Chinese characters stay under the old character count.
    pytest.param(json.dumps({"view": "entities", "query": "料" * 30000}, ensure_ascii=False),
                 "主数据筛选范围过长。", id="oversized-utf8"),
])
def test_overview_scope_rejects_duplicate_keys_nonfinite_numbers_and_oversized_utf8(overview_client, scope, message):
    response = overview_client.get(BASE, query_string={"scope": scope})
    body = response.get_json()
    assert response.status_code == 400 and body["ok"] is False and body["error"]["code"] == "invalid_input", body
    assert body["error"]["message"] == message


def test_batch_pending_review_only_flags_unreviewed_rows_while_reviewed_shortfall_keeps_pending_issue(overview_client):
    """BM-11：同批存在未复核行与已复核缺料行时，待复核只挂未复核行，已复核行照常发出 batch_material.pending。"""
    conn = overview_client.batch_conn
    conn.execute("INSERT INTO Materials(material_id,name,spec,unit) VALUES ('MAT2','second material','second spec','kg')")
    # MAT1 未复核 (NULL, 1)，MAT2 已复核 (5, 0) 但需求 10 仅到料 2。
    conn.executemany(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('FREE-001',?,?,?,?,?,?)",
        [
            ("MAT1", 10, 10, "no", None, 1),
            ("MAT2", 10, 2, "no", 5, 0),
        ],
    )
    conn.commit()

    result, mat1 = _overview(overview_client)
    mat2 = next(row for row in result["data"]["rows"] if row["business_code"] == "MAT2")
    mat1_issues = _section(overview_client, result, mat1, "issues")
    mat2_issues = _section(overview_client, result, mat2, "issues")
    assert [row["rule"] for row in mat1_issues] == ["batch_material.material_review_required"]
    assert [row["rule"] for row in mat2_issues] == ["batch_material.pending"]
    assert "已到料 2" in mat2_issues[0]["evidence"]


def test_overview_op_type_default_maintain_category_uses_full_matched_set(overview_client):
    """工种总览默认维护类别按分页前完整匹配集判定：仅非空且全为纯外协时为 external，空集/含自制或双用/第2页含非纯外协均为 internal。"""
    conn = overview_client.batch_conn
    conn.executemany(
        "INSERT INTO OpTypes(op_type_id,name,category) VALUES (?,?,?)",
        [
            *[("EXT-" + str(i).zfill(2), "纯外协工种" + str(i).zfill(2), "external") for i in range(20)],
            ("Z-BOTH", "双用工种", "both"),
            ("Z-INT", "自制工种", "internal"),
        ],
    )
    conn.commit()

    def query_page(scope_patch, page=1):
        scope = {"view": "entities", "domain": "opType", "sort": "business_code", "direction": "asc", "size": 20, **scope_patch}
        resp = overview_client.get(BASE, query_string={"scope": json.dumps(scope), "page": page})
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]

    # 1) 搜索纯外协工种：匹配集非空且全部为 external -> external
    pure_ext = query_page({"query": "EXT-"})
    assert len(pure_ext["rows"]) == 20 and all(row["target"]["context"]["category"] == "external" for row in pure_ext["rows"])
    assert pure_ext["default_op_type_category"] == "external"

    # 2) 按编号升序第 1 页全为 EXT-00..EXT-19（纯外协），但第 2 页含双用/自制工种 -> 分页前全集非纯外协 -> internal
    page1 = query_page({})
    assert page1["page"]["pages"] >= 2
    assert len(page1["rows"]) == 20 and all(row["target"]["context"]["category"] == "external" for row in page1["rows"])
    assert page1["default_op_type_category"] == "internal"

    # 3) 搜索双用工种：target.context.category 为 internal -> internal
    both_only = query_page({"query": "Z-BOTH"})
    assert len(both_only["rows"]) == 1 and both_only["rows"][0]["target"]["context"]["category"] == "internal"
    assert both_only["default_op_type_category"] == "internal"

    # 4) 空匹配集 -> internal
    empty = query_page({"query": "NO-SUCH-OP-TYPE"})
    assert empty["rows"] == [] and empty["default_op_type_category"] == "internal"

    # 5) 待维护项视图下搜索纯外协（均未设周期算法，命中 policy.missing）-> external
    ext_issues = query_page({"view": "issues", "query": "EXT-"})
    assert ext_issues["rows"] and all(row["target"]["context"]["category"] == "external" for row in ext_issues["rows"])
    assert ext_issues["default_op_type_category"] == "external"
