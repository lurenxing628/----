"""按模板工序永久编号的差异同步：批次工序按出生血缘配零件现用的模板工序，没变的原样保留，批次单独改过而模板没变的保留
批次修改，模板改了的按血缘是否干净自动替换或逐道让人选；用料随替换的工序跟过去，所在工序删除时逐条选去处；选择随
预检交来，预检核对最终路线后才签确认票。预检逐道说出确认后的样子（待人选而没选的并列两种选择的结果）、设备人员指定的
去向与更新后的外协段，确认后的回读与它一致。造数全走真实建批、逐道改工序、复制、改数量、物料保存与工艺写入。"""

import pytest

from tests.workbench.batch_support import BASE, assert_error, batch_database, body, detail, list_data, post, ref_for
from tests.workbench.process_commands_support import route_input
from tests.workbench.trial_support import process_command, revise_template_hours, settle_part_template

_batch_fixture = batch_database
PART = "SY-P"
ROUTE = "10车削20铣削30热处理40热处理50热处理"


@pytest.fixture(name="sync_client")
def sync_database(batch_client):
    """零件 SY-P 的工艺：第 10 道车削（换型 1、单件 2 小时）、第 20 道铣削（0.5、1），第 30、40 道热处理是同一供应商的
    合并外协段（整段 2 天），第 50 道热处理单独外协（1.5 天）；路线还没解析，工艺没结章。M1/O1 能做车削与铣削。"""
    batch_client.batch_conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES
            ('SY-CUT','车削','internal'),('SY-MILL','铣削','internal'),('SY-HEAT','热处理','external');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','SY-CUT'),('M1','SY-MILL');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','SY-CUT'),('O1','SY-MILL');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','SY-HEAT');
        UPDATE Materials SET status='active' WHERE material_id='MAT1';
        INSERT INTO Materials(material_id,name,unit,status) VALUES ('MAT2','垫圈','件','active');
        INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) VALUES ('SY-P','同步件','""" + ROUTE + """','no');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) VALUES
            ('G-SY','SY-P',30,40,'merged',172800000000,'S1'),('G-SY50','SY-P',50,50,'separate',NULL,'S1');
        INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id,
            setup_us,unit_us) VALUES
            ('SY-P',10,'SY-CUT','车削','internal',NULL,NULL,NULL,3600000000,7200000000),
            ('SY-P',20,'SY-MILL','铣削','internal',NULL,NULL,NULL,1800000000,3600000000),
            ('SY-P',30,'SY-HEAT','热处理','external','S1',NULL,'G-SY',0,0),
            ('SY-P',40,'SY-HEAT','热处理','external','S1',NULL,'G-SY',0,0),
            ('SY-P',50,'SY-HEAT','热处理','external','S1',129600000000,'G-SY50',0,0);
    """)
    return batch_client


def synced_batches(client, *codes):
    """工艺还没结章时经公开建批（批次还没有工序），结章后经公开同步按模板新建各批的工序；返回各批引用。"""
    for code in codes:
        response = post(client, "create", {"business_code": code, "part_ref": ref_for(client, "part", PART), "fields": {
            "quantity": 3, "due_date": "2026-10-20", "priority": "normal", "ready_status": "yes", "ready_date": None,
            "remark": None}}, key="template-sync-create-" + code)
        assert response.get_json()["result"] == "committed", response.get_json()
    settle_part_template(client.batch_conn, PART)
    refs = [ref_for(client, key=code) for code in codes]
    for code, ref in zip(codes, refs):
        assert outcomes(preview(client, ref)) == {seq: "add" for seq in (10, 20, 30, 40, 50)}
        assert sync(client, ref, "template-sync-born-" + code)["result"] == "committed"
    return refs


def preview(client, ref, choices=None, materials=None):
    response = client.post(BASE + "/" + ref + "/sync-preview", json={
        "input": {"choices": choices or {}, "materials": materials or {}},
        "snapshot_ref": detail(client, ref)["meta"]["snapshot_ref"]})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def confirm(client, ref, data, key):
    return client.post(BASE + "/" + ref + "/sync-confirm",
                       json=body(data["write_context"], {"preview_ref": data["preview_ref"]}, key))


def sync(client, ref, key, **selection):
    response = confirm(client, ref, preview(client, ref, **selection), key)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def operations(client, ref):
    return {row["sequence"]: row for row in detail(client, ref)["data"]["operations"]}


def refs(client, ref):
    return {seq: row["ref"] for seq, row in operations(client, ref).items()}


def outcomes(data):
    return {row["sequence"]: row["outcome"] for row in data["changes"]}


def dispositions(data):
    return {row["sequence"]: row["disposition"] for row in data["changes"]}


def assert_confirmed_as_previewed(client, ref, data):
    """确认后的回读与这份预检的“更新后”逐道一致：删除的工序没了，其余每道回读到的取值与“更新后”给出的各项相同。"""
    after = {row["sequence"]: row["after"] for row in data["changes"] if row["disposition"] != "removed"}
    current = operations(client, ref)
    assert set(current) == set(after)
    assert {seq: {key: current[seq][key] for key in row} for seq, row in after.items()} == after


def problem_codes(data):
    return [problem["code"] for problem in data["problems"]]


def edit_operation(client, ref, sequence, key, **fields):
    response = post(client, "operation_update", {"operation_ref": operations(client, ref)[sequence]["ref"],
                                                 "fields": fields}, key=key, ref=ref)
    assert response.get_json()["result"] == "committed", response.get_json()


def template_ref(client, sequence):
    key, = client.batch_conn.execute("SELECT id FROM PartOperations WHERE part_no=? AND seq=?", (PART, sequence)).fetchone()
    return ref_for(client, "template_operation", str(key))


def revise_hours(conn, key, hours, groups=()):
    revise_template_hours(conn, key, hours, groups, part_no=PART)


def revise_route(conn, key, text, hours):
    """经工艺的路线确认换路线，再经工时确认改工时（路线换了工种的工序工时被清空，要在这里补齐）。"""
    process_command(conn, PART, "route_confirm", route_input(conn, text, PART), key + "-route")
    revise_hours(conn, key + "-hours", hours)


def test_unchanged_template_keeps_every_operation_and_its_permanent_ref(sync_client):
    """模板没变时逐道都是保留、确认回执 unchanged 不写业务表；模板单件工时 2→3 时未动过的工序按模板替换，改回 2 后又与
    批次一致，逐道保留，永久编号与出生时相同。"""
    client, conn = sync_client, sync_client.batch_conn
    batch, = synced_batches(client, "SYA-001")
    born = refs(client, batch)
    data = preview(client, batch)
    assert data["choice_counts"] == {"total": 0, "pending": 0}
    assert data["disposition_counts"] == {"kept": 5, "replaced": 0, "added": 0, "removed": 0}
    assert all(row["after"] == row["before"] for row in data["changes"])
    assert data["problems"] == [] and data["can_confirm"] is True and data["materials"] == []
    assert [row["operation_ref"] for row in data["changes"]] == list(born.values())
    assert sync(client, batch, "template-sync-unchanged-01")["result"] == "unchanged"
    revise_hours(conn, "template-sync-unit-three-01", {10: {"unit_hours": 3}})
    assert outcomes(preview(client, batch))[10] == "replace"
    revise_hours(conn, "template-sync-unit-two-0001", {10: {"unit_hours": 2}})
    assert set(outcomes(preview(client, batch)).values()) == {"keep"}
    assert sync(client, batch, "template-sync-unchanged-02")["result"] == "unchanged"
    assert refs(client, batch) == born


def test_template_change_replaces_clean_operations_and_asks_for_edited_or_requantified_ones(sync_client):
    """A 手改了第 10、20 道的换型工时后被复制成 A2，B 只改过数量，C 没动过；之后工艺把第 10 道单件工时改成 3。A 与 A2
    的第 10 道、B 的第 10 道都待人选，第 20 道模板没变、A 与 A2 保留批次修改不提示；C 的第 10 道自动替换。选用新工艺的
    工序按模板替换，选保留批次现状的原样不动。没选之前待人选的工序并列两种选择的结果，保留批次修改的工序更新后就是批次
    现值；三批各自确认后的回读与预检的“更新后”一致。"""
    client, conn = sync_client, sync_client.batch_conn
    a, b, c = synced_batches(client, "SYA-001", "SYB-001", "SYC-001")
    edit_operation(client, a, 10, "template-sync-edit-a10-01", setup_hours=1.25)
    edit_operation(client, a, 20, "template-sync-edit-a20-01", setup_hours=0.75)
    copied = client.post(BASE + "/bulk-preview", json={"scope": {}, "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
                                                       "input": {"action": "copy", "refs": [a], "patch": {}}}).get_json()["data"]
    response = client.post(BASE + "/bulk-confirm", json=body(copied["write_context"], {"preview_ref": copied["preview_ref"]},
                                                             "template-sync-copy-a-0001"))
    a2 = response.get_json()["data"]["items"][0]["entity_ref"]
    assert post(client, "update", {"fields": {"quantity": 4}}, key="template-sync-quantity-b-01",
                ref=b).get_json()["result"] == "committed"
    revise_hours(conn, "template-sync-unit-three-01", {10: {"unit_hours": 3}})

    waiting = {seq: "keep" for seq in (30, 40, 50)}
    for batch in (a, a2):
        data = preview(client, batch)
        assert outcomes(data) == {10: "choose", 20: "keep_batch", **waiting}
        assert data["can_confirm"] is False and data["write_context"] is None
        assert data["problems"] == [{"code": "choice_missing", "message": data["problems"][0]["message"]}]
        assert data["choice_counts"] == {"total": 1, "pending": 1}
        waiting_row, kept = data["changes"][:2]
        assert (waiting_row["disposition"], waiting_row["after"]) == ("pending", None)
        candidates = waiting_row["candidates"]
        assert [(candidates[choice]["setup_hours"], candidates[choice]["unit_hours"]) for choice in ("keep_batch", "use_template")] == [
            (1.25, 2), (1, 3)]
        assert (kept["disposition"], kept["after"], kept["after"]["setup_hours"]) == ("kept", kept["before"], 0.75)
        assert kept["candidates"] is None
        assert kept["message"] == "批次单独改过这道工序，工艺没变，保留批次的修改。"
    assert outcomes(preview(client, b)) == {10: "choose", 20: "keep", **waiting}
    assert outcomes(preview(client, c)) == {10: "replace", 20: "keep", **waiting}

    before = {batch: refs(client, batch) for batch in (a, b, c)}
    for batch, choices, key, result in (
        (a, {before[a][10]: "use_template"}, "template-sync-choose-a-0001", "committed"),
        (b, {before[b][10]: "keep_batch"}, "template-sync-choose-b-0001", "unchanged"),
        (c, {}, "template-sync-replace-c-001", "committed"),
    ):
        data = preview(client, batch, choices=choices)
        assert confirm(client, batch, data, key).get_json()["result"] == result
        assert_confirmed_as_previewed(client, batch, data)
    after = {batch: refs(client, batch) for batch in (a, b, c)}
    assert after[b] == before[b]
    for batch in (a, c):
        assert after[batch][10] != before[batch][10]
        assert {seq: ref for seq, ref in after[batch].items() if seq != 10} == {
            seq: ref for seq, ref in before[batch].items() if seq != 10}
        assert (operations(client, batch)[10]["setup_hours"], operations(client, batch)[10]["unit_hours"]) == (1, 3)
    assert operations(client, a)[20]["setup_hours"] == 0.75
    assert operations(client, b)[10]["unit_hours"] == 2


def test_preview_tells_the_confirmed_result_of_pending_choices_assignments_and_segments(sync_client):
    """A、B 两批同样手改：第 10 道换型 1.25 并指定 M1/O1，第 20 道只指定 M1/O1，第 50 道（单独外协段）本序周期 2.5 天；
    之后工艺删掉第 20 道，第 10 道从车削改成铣削（换型 0.5、单件 1），第 50 道周期改成 2 天：第 10、50 道待人选，第 20 道删除。
    没选之前第 10、50 道不给单一的“更新后”，并列两种选择的结果；第 10 道的指定待选后确定（选保留批次现状才留得住），第 20 道
    的指定随工序删除列为清除；两种选择都把第 50 道留在原外协段，更新后外协段照常列出它；计数分清人工选择几道、还剩几道没选
    与最终各种处置。A 两道都选保留批次现状、B 两道都选用新工艺，各自确认后的回读与预检的“更新后”逐道一致。"""
    client, conn = sync_client, sync_client.batch_conn
    a, b = synced_batches(client, "SYA-001", "SYB-001")
    assigned = {"machine_ref": ref_for(client, "machine", "M1"), "operator_ref": ref_for(client, "operator", "O1")}
    for batch, code in ((a, "a"), (b, "b")):
        edit_operation(client, batch, 10, "template-sync-pending-" + code + "10", setup_hours=1.25, **assigned)
        edit_operation(client, batch, 20, "template-sync-pending-" + code + "20", **assigned)
        edit_operation(client, batch, 50, "template-sync-pending-" + code + "50", external_days=2.5)
    revise_route(conn, "template-sync-pending-route", "10铣削30热处理40热处理50热处理",
                 {10: {"setup_hours": 0.5, "unit_hours": 1}, 50: {"external_days": 2}})

    data = preview(client, a)
    assert outcomes(data) == {10: "choose", 20: "remove", 30: "keep", 40: "keep", 50: "choose"}
    assert dispositions(data) == {10: "pending", 20: "removed", 30: "kept", 40: "kept", 50: "pending"}
    assert (data["choice_counts"], data["disposition_counts"]) == (
        {"total": 2, "pending": 2}, {"kept": 2, "replaced": 0, "added": 0, "removed": 1})
    ten, twenty, _thirty, _forty, fifty = data["changes"]
    assert (ten["after"], twenty["after"], fifty["after"]) == (None, None, None)
    assert [(row["label"], row["setup_hours"], row["unit_hours"], row["machine_ref"]) for row in (
        ten["candidates"]["keep_batch"], ten["candidates"]["use_template"])] == [
        ("车削", 1.25, 2, assigned["machine_ref"]), ("铣削", 0.5, 1, None)]
    assert [fifty["candidates"][choice]["external_days"] for choice in ("keep_batch", "use_template")] == [2.5, 2]
    assert (ten["assignment"]["handling"], twenty["assignment"]["handling"], fifty["assignment"]) == ("pending", "clear", None)
    assert ten["assignment"]["message"] == ("选“保留批次现状”时原来的设备、人员指定照旧；选“用新工艺”时不再适用："
                                            "这道工序的归属或工种变了。选用新工艺后请重新指定。")
    assert twenty["assignment"]["message"] == "这道工序更新后删除，原来的设备、人员指定随之去掉。"
    assert [(row["start_sequence"], row["member_sequences"], row["pending_sequences"])
            for row in data["external_groups"]["after"]] == [(30, [30, 40], []), (50, [50], [])]

    ops = refs(client, a)
    kept = preview(client, a, choices={ops[10]: "keep_batch", ops[50]: "keep_batch"})
    assert dispositions(kept) == {10: "kept", 20: "removed", 30: "kept", 40: "kept", 50: "kept"}
    assert all(row["candidates"] is None for row in kept["changes"])
    assert {row["sequence"]: row["choice"] for row in kept["changes"] if row["outcome"] == "choose"} == {
        10: "keep_batch", 50: "keep_batch"}
    assert (kept["choice_counts"], kept["disposition_counts"]) == (
        {"total": 2, "pending": 0}, {"kept": 4, "replaced": 0, "added": 0, "removed": 1})
    assert [row["assignment"] and row["assignment"]["handling"] for row in kept["changes"]] == [
        "keep", "clear", None, None, None]
    assert confirm(client, a, kept, "template-sync-pending-keep-a").get_json()["result"] == "committed"
    assert_confirmed_as_previewed(client, a, kept)

    ops = refs(client, b)
    used = preview(client, b, choices={ops[10]: "use_template", ops[50]: "use_template"})
    assert dispositions(used) == {10: "replaced", 20: "removed", 30: "kept", 40: "kept", 50: "replaced"}
    assert all(row["candidates"] is None for row in used["changes"])
    assert {row["sequence"]: row["choice"] for row in used["changes"] if row["outcome"] == "choose"} == {
        10: "use_template", 50: "use_template"}
    assert (used["choice_counts"], used["disposition_counts"]) == (
        {"total": 2, "pending": 0}, {"kept": 2, "replaced": 2, "added": 0, "removed": 1})
    assert [row["assignment"] and row["assignment"]["handling"] for row in used["changes"]] == [
        "clear", "clear", None, None, None]
    assert confirm(client, b, used, "template-sync-pending-use-b").get_json()["result"] == "committed"
    assert_confirmed_as_previewed(client, b, used)


def test_choices_cover_exactly_the_waiting_operations_and_bind_the_confirm_ticket(sync_client):
    """待人选的工序没选、交来不需要选的工序都列为问题、不签确认票，选择值不在两种之内直接拒收；选择随预检票绑定：同一
    请求键换了选择是另一次操作，被拒；同一选择重放返回原回执。同步写入后，同步前读到的批次写票过期。"""
    client, conn = sync_client, sync_client.batch_conn
    batch, = synced_batches(client, "SYA-001")
    edit_operation(client, batch, 10, "template-sync-edit-a10-01", setup_hours=1.25)
    revise_hours(conn, "template-sync-unit-three-01", {10: {"unit_hours": 3}})
    first, second = refs(client, batch)[10], refs(client, batch)[20]
    assert problem_codes(preview(client, batch)) == ["choice_missing"]
    extra = preview(client, batch, choices={first: "use_template", second: "keep_batch"})
    assert problem_codes(extra) == ["choice_unexpected"] and extra["write_context"] is None
    refused = client.post(BASE + "/" + batch + "/sync-preview", json={
        "input": {"choices": {first: "both"}}, "snapshot_ref": detail(client, batch)["meta"]["snapshot_ref"]})
    assert_error(refused, "invalid_input", 400)

    stale = detail(client, batch)["data"]["write_context"]
    use, keep = preview(client, batch, choices={first: "use_template"}), preview(client, batch, choices={first: "keep_batch"})
    assert use["can_confirm"] and keep["can_confirm"] and use["preview_ref"] != keep["preview_ref"]
    committed = confirm(client, batch, use, "template-sync-choice-key-01")
    assert committed.get_json()["result"] == "committed", committed.get_json()
    assert_error(confirm(client, batch, keep, "template-sync-choice-key-01"), "request_key_conflict")
    replayed = confirm(client, batch, use, "template-sync-choice-key-01").get_json()
    assert replayed["replayed"] is True and replayed["data"] == committed.get_json()["data"]
    assert operations(client, batch)[10]["unit_hours"] == 3
    assert_error(post(client, "update", {"fields": {"remark": "同步后"}}, key="template-sync-stale-update-1",
                      ref=batch, context=stale), "stale_write")


def test_merged_segment_days_change_replaces_the_whole_segment(sync_client):
    """合并外协段的整段周期 2→3 天只改外协段：段内第 30、40 道一起按模板替换，替换后两道带同一段、同一整段周期。"""
    client, conn = sync_client, sync_client.batch_conn
    batch, = synced_batches(client, "SYA-001")
    before = refs(client, batch)
    revise_hours(conn, "template-sync-group-days-01", {}, {"G-SY": 3})
    data = preview(client, batch)
    assert outcomes(data) == {10: "keep", 20: "keep", 30: "replace", 40: "replace", 50: "keep"}
    merged = [row for row in data["external_groups"]["before"] if row["merge_mode"] == "merged"]
    assert [(row["member_sequences"], row["total_days"]) for row in merged] == [([30, 40], 2)]
    merged = [row for row in data["external_groups"]["after"] if row["merge_mode"] == "merged"]
    assert [(row["member_sequences"], row["total_days"]) for row in merged] == [([30, 40], 3)]
    assert sync(client, batch, "template-sync-group-days-02")["result"] == "committed"
    after = operations(client, batch)
    assert {seq for seq in before if before[seq] != after[seq]["ref"]} == {30, 40}
    assert [after[seq]["external_group"]["total_days"] for seq in (30, 40)] == [3, 3]
    assert after[30]["external_group"]["ref"] == after[40]["external_group"]["ref"]


def test_replaced_internal_operation_keeps_a_valid_assignment_and_clears_a_changed_one(sync_client):
    """第 10、20 道指定了 M1/O1。工艺只改第 10 道工时：同工种、指定仍可用，替换后照样带上。之后路线把第 10、20 道的工种
    互换：两道一起按模板替换（同号先删后插一次成功），工种变了的指定在预检逐道说明、确认后清除。"""
    client, conn = sync_client, sync_client.batch_conn
    batch, = synced_batches(client, "SYA-001")
    assigned = {"machine_ref": ref_for(client, "machine", "M1"), "operator_ref": ref_for(client, "operator", "O1")}
    for seq in (10, 20):
        edit_operation(client, batch, seq, "template-sync-assign-" + str(seq) + "-01", **assigned)
    revise_hours(conn, "template-sync-unit-three-01", {10: {"unit_hours": 3}})
    change = preview(client, batch)["changes"][0]
    assert (change["outcome"], change["assignment"]["handling"], change["assignment"]["message"]) == ("replace", "keep", None)
    assert (change["after"]["machine_ref"], change["after"]["operator_ref"]) == tuple(assigned.values())
    assert sync(client, batch, "template-sync-keep-assign-1")["result"] == "committed"
    kept = operations(client, batch)[10]
    assert (kept["unit_hours"], kept["machine_ref"], kept["operator_ref"]) == (3, *assigned.values())

    before = refs(client, batch)
    revise_route(conn, "template-sync-swap-route", "10铣削20车削30热处理40热处理50热处理",
                 {10: {"setup_hours": 0.5, "unit_hours": 1}, 20: {"setup_hours": 1, "unit_hours": 2}})
    data = preview(client, batch)
    assert outcomes(data) == {10: "replace", 20: "replace", 30: "keep", 40: "keep", 50: "keep"}
    for change in data["changes"][:2]:
        assert change["assignment"]["handling"] == "clear" and change["after"]["machine_ref"] is None
        assert change["assignment"]["message"] == "原来指定的设备、人员不再适用：这道工序的归属或工种变了。按新工艺替换后不带指定，更新后请重新指定。"
    assert sync(client, batch, "template-sync-swap-confirm")["result"] == "committed"
    after = operations(client, batch)
    assert [(after[seq]["label"], after[seq]["machine_ref"], after[seq]["ref"] != before[seq]) for seq in (10, 20)] == [
        ("铣削", None, True), ("车削", None, True)]


def test_bound_materials_follow_replaced_operations_and_removed_ones_need_a_destination(sync_client):
    """用料登记在第 10 道（钢材）、第 20 道、第 50 道与开工前（垫圈）。路线删掉第 20 道、第 10 道改了工时：第 10 道的
    钢材跟到替换它的新工序；第 20 道的垫圈要选去处，没选、选了更新后没有的工序、交来不需要改的需求都不能确认，选到已有
    垫圈的第 50 道或开工前与那条需求撞位置也不能确认；选第 30 道后一次写入，旧绑定先解除再删工序，不再被外键拦成 500。"""
    client, conn = sync_client, sync_client.batch_conn
    batch, = synced_batches(client, "SYA-001")
    ops = refs(client, batch)
    rows = (("MAT1", ops[10]), ("MAT2", ops[20]), ("MAT2", ops[50]), ("MAT2", None))
    response = post(client, "materials_update", {"removed_keys": [], "rows": [
        {"row_key": None, "material_ref": ref_for(client, "material", material), "operation_ref": operation,
         "required_quantity": 2, "available_quantity": 2} for material, operation in rows]},
        key="template-sync-materials-0001", ref=batch)
    assert response.get_json()["result"] == "committed", response.get_json()
    steel, washer, beside, upfront = [row["row_key"] for row in detail(client, batch)["data"]["materials"]["requirements"]]
    revise_route(conn, "template-sync-drop-twenty", "10车削30热处理40热处理50热处理", {10: {"unit_hours": 3}})

    data = preview(client, batch)
    assert outcomes(data) == {10: "replace", 20: "remove", 30: "keep", 40: "keep", 50: "keep"}
    assert [(row["row_key"], row["handling"], row["target_key"], row["chosen"]) for row in data["materials"]] == [
        (steel, "follow", template_ref(client, 10), True), (washer, "choose", None, False)]
    assert [row["sequence"] for row in data["material_targets"]] == [10, 30, 40, 50]
    assert data["problems"] == [{"code": "material_choice_missing", "message": data["problems"][0]["message"]}]
    assert problem_codes(preview(client, batch, materials={washer: "不在候选里"})) == ["material_target_invalid"]
    unexpected = preview(client, batch, materials={washer: template_ref(client, 30), steel: None})
    assert problem_codes(unexpected) == ["material_choice_unexpected"]
    for target, where in ((template_ref(client, 50), "批次现有的第 50 道（热处理）"), (None, "开工前")):
        clashed = preview(client, batch, materials={washer: target})
        assert [(problem["code"], problem["message"]) for problem in clashed["problems"]] == [
            ("material_position_conflict", "物料“垫圈”更新后有多条需求都用在" + where + "，同一物料在同一处只能有一条需求。"
             "请改选其中一条的去处。")]
        assert clashed["write_context"] is None

    assert sync(client, batch, "template-sync-materials-move",
                materials={washer: template_ref(client, 30)})["result"] == "committed"
    after = refs(client, batch)
    assert sorted(after) == [10, 30, 40, 50] and after[10] != ops[10]
    assert [row["operation_ref"] for row in detail(client, batch)["data"]["materials"]["requirements"]] == [
        after[10], after[30], ops[50], None]


def test_keeping_a_batch_edit_that_splits_a_merged_segment_is_named(sync_client):
    """第 50 道单独外协、批次把它的本序周期改成 2.5 天；之后工艺把合并外协段扩到第 30～50 道：第 30、40 道随段按模板替换，
    第 50 道待人选。选保留批次现状会带着旧外协段留在新段范围里，预检点名它、不能确认；选用新工艺才能确认。"""
    client, conn = sync_client, sync_client.batch_conn
    batch, = synced_batches(client, "SYA-001")
    edit_operation(client, batch, 50, "template-sync-edit-a50-01", external_days=2.5)
    process_command(conn, PART, "groups_confirm", {
        "groups": [{"ref": ref_for(client, "template_external_group", "G-SY"),
                    "operation_refs": [template_ref(client, seq) for seq in (30, 40, 50)],
                    "supplier_ref": ref_for(client, "supplier", "S1"), "total_days": 3}],
        "discard_group_refs": [ref_for(client, "template_external_group", "G-SY50")]}, "template-sync-widen-group")
    last = refs(client, batch)[50]
    pending = preview(client, batch)
    # 没选之前第 50 道两种选择所在的段不同：两段都列出，第 50 道标为待选择，不从更新后外协段里消失。
    assert [(row["start_sequence"], row["end_sequence"], row["member_sequences"], row["pending_sequences"])
            for row in pending["external_groups"]["after"]] == [(30, 50, [30, 40], [50]), (50, 50, [], [50])]
    data = preview(client, batch, choices={last: "keep_batch"})
    assert outcomes(data) == {10: "keep", 20: "keep", 30: "replace", 40: "replace", 50: "choose"}
    split, = data["problems"]
    assert split["code"] == "merged_segment_split"
    assert split["message"].startswith("第 30～50 道是一个合并外协段，批次现有的第 50 道（热处理）不在这一段里")
    assert sync(client, batch, "template-sync-widen-confirm", choices={last: "use_template"})["result"] == "committed"
    after = operations(client, batch)
    assert [after[seq]["external_group"]["end_sequence"] for seq in (30, 40, 50)] == [50, 50, 50]


def test_sync_skips_template_and_carry_work_for_decided_kept_and_delete_only_steps(sync_client, monkeypatch):
    """已选保留批次现状的工序与纯删除确认不再多算：第 10 道（有指定）与第 50 道选保留、第 20 道删除时，预检零模板投影、
    零携带核对、不输出候选且不含死字段 editable，确认提交不构造 BatchResourceFacts；当第 10 道改选新工艺、第 50 道仍选
    保留时，预检与确认只为第 10 道做一次模板投影与携带核对。"""
    from core.services.workbench.batch import operations as batch_operations
    from core.services.workbench.batch import template_preview as preview_mod

    client, conn = sync_client, sync_client.batch_conn
    a, b, c = synced_batches(client, "SYA-001", "SYB-001", "SYC-001")
    assigned = {"machine_ref": ref_for(client, "machine", "M1"), "operator_ref": ref_for(client, "operator", "O1")}
    for batch, code in ((a, "a"), (b, "b"), (c, "c")):
        edit_operation(client, batch, 10, "template-sync-skip-" + code + "10", setup_hours=1.25, **assigned)
        edit_operation(client, batch, 20, "template-sync-skip-" + code + "20", **assigned)
        edit_operation(client, batch, 50, "template-sync-skip-" + code + "50", external_days=2.5)
    revise_route(conn, "template-sync-skip-route", "10铣削30热处理40热处理50热处理",
                 {10: {"setup_hours": 0.5, "unit_hours": 1}, 50: {"external_days": 2}})

    template_calls, carry_calls, resource_facts_builds = [], [], []
    orig_template_op = preview_mod.template_operation
    orig_carry = batch_operations._carry_problem
    orig_resource_facts = batch_operations.BatchResourceFacts

    def track_template_op(prepared, projection, machine, operator):
        template_calls.append(prepared.row["seq"])
        return orig_template_op(prepared, projection, machine, operator)

    def track_carry(resources, step):
        carry_calls.append(step.sequence)
        return orig_carry(resources, step)

    def track_resource_facts(facts):
        resource_facts_builds.append(1)
        return orig_resource_facts(facts)

    monkeypatch.setattr(preview_mod, "template_operation", track_template_op)
    monkeypatch.setattr(batch_operations, "_carry_problem", track_carry)
    monkeypatch.setattr(batch_operations, "BatchResourceFacts", track_resource_facts)

    # 1) 全选保留 + 删除（纯删除确认）：预检零模板投影、零携带核对，确认零 BatchResourceFacts。
    ops_a = refs(client, a)
    kept = preview(client, a, choices={ops_a[10]: "keep_batch", ops_a[50]: "keep_batch"})
    assert template_calls == []
    assert carry_calls == []
    assert all(row["candidates"] is None for row in kept["changes"])
    assert all(
        "editable" not in side
        for row in kept["changes"]
        for side in (row["before"], row["after"])
        if side is not None
    )
    resource_facts_builds.clear()
    assert confirm(client, a, kept, "template-sync-skip-keep-a").get_json()["result"] == "committed"
    assert resource_facts_builds == []
    assert carry_calls == []
    assert_confirmed_as_previewed(client, a, kept)

    # 2) 无原指定的第 50 道替换、有指定的第 10 道保留：预检只投影第 50 道且零携带核对，确认有插入但无原指定仍零 BatchResourceFacts。
    ops_b = refs(client, b)
    template_calls.clear()
    carry_calls.clear()
    unassigned_replace = preview(client, b, choices={ops_b[10]: "keep_batch", ops_b[50]: "use_template"})
    assert template_calls == [50]
    assert carry_calls == []
    assert all(row["candidates"] is None for row in unassigned_replace["changes"])
    resource_facts_builds.clear()
    assert confirm(client, b, unassigned_replace, "template-sync-skip-unassigned-b").get_json()["result"] == "committed"
    assert resource_facts_builds == []
    assert carry_calls == []
    assert_confirmed_as_previewed(client, b, unassigned_replace)

    # 3) 有指定的第 10 道替换、第 50 道保留：预检与确认均只对第 10 道做一次模板投影与携带核对。
    ops_c = refs(client, c)
    template_calls.clear()
    carry_calls.clear()
    mixed = preview(client, c, choices={ops_c[10]: "use_template", ops_c[50]: "keep_batch"})
    assert template_calls == [10]
    assert carry_calls == [10]
    assert all(row["candidates"] is None for row in mixed["changes"])
    assert {row["sequence"]: row["choice"] for row in mixed["changes"] if row["outcome"] == "choose"} == {
        10: "use_template", 50: "keep_batch"}
    carry_calls.clear()
    resource_facts_builds.clear()
    assert confirm(client, c, mixed, "template-sync-skip-mixed-c").get_json()["result"] == "committed"
    assert resource_facts_builds == [1]
    assert carry_calls == [10]
    assert_confirmed_as_previewed(client, c, mixed)


def test_template_operations_inserted_by_sync_are_bounded_by_the_batch_quantity_work_limit(sync_client):
    """A 没动过、B 手改过第 10 道的换型工时，两批都是 3 件；之后工艺把第 10 道单件工时改成 100000 小时（换型 1 + 100000 × 3
    超过 250000 小时）。A 的第 10 道按模板替换，预检列出总工时超限、不签确认票；B 的第 10 道待人选，还没选或选保留批次现状
    时现有工序不变、不报超限，选用新工艺才按模板新插入、报超限。"""
    client, conn = sync_client, sync_client.batch_conn
    a, b = synced_batches(client, "SYA-001", "SYB-001")
    edit_operation(client, b, 10, "template-sync-demand-edit01", setup_hours=1.25)
    revise_hours(conn, "template-sync-demand-unit01", {10: {"unit_hours": 100000}})
    over = {"code": "hours_exceeded", "message": "零件工艺第 10 道（车削）的总工时（换型工时 + 单件工时 × 数量）超过 250000 小时，"
            "请核对工时或数量。"}

    data = preview(client, a)
    assert outcomes(data)[10] == "replace"
    assert (data["problems"], data["can_confirm"], data["write_context"]) == ([over], False, None)

    waiting = refs(client, b)[10]
    assert problem_codes(preview(client, b)) == ["choice_missing"]
    assert preview(client, b, choices={waiting: "keep_batch"})["problems"] == []
    data = preview(client, b, choices={waiting: "use_template"})
    assert (data["problems"], data["can_confirm"]) == ([over], False)
