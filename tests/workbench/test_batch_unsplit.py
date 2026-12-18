"""撤销拆批：把分卡或子卡的数量、物料需求与逐日到料归回父批，删掉拆批关系与这张卡。用料按模板工序永久编号配对父子工序，
配不上就拒绝并点名；只有一方核对过的物料行归回后待复核、整批未齐；父子都没有物料时父批齐套标记不动；有下级子卡先撤下级；
卡与父批都要过结构门，卡的详情能力与撤销预检同一结论。数据经公开路由或生产写原语造出；外协登记与排得进计划的工序
（工时、设备、人员）按 ``test_batch_plan_membership`` 的写法直写。"""

from collections import Counter
from datetime import date, timedelta

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.material import Material
from core.services.workbench.batch.facts import BLOCKER_MESSAGES
from data.repositories.material_repo import MaterialRepository
from tests.workbench.batch_split_support import (
    add_external_operation,
    reasons,
    register_outsourcing,
    save_materials,
    split,
    unsplit,
    unsplit_preview,
    update_batch,
)
from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    body,
    delete_batches,
    detail,
    post,
    ref_for,
    state,
    withdraw_batch,
)
from tests.workbench.execution_ledger_support import LedgerCase
from tests.workbench.process_commands_support import route_input
from tests.workbench.trial_support import process_command, settle_part_template

_batch_fixture = batch_database
_TODAY = date.today().isoformat()
_LATER = (date.today() + timedelta(days=5)).isoformat()


def _materials(conn, *rows):
    with TransactionManager(conn).transaction():
        for material_id, name in rows:
            MaterialRepository(conn).create(Material(material_id, name, unit="kg"))


def _requirement(client, material_id, operation_ref=None, **quantities):
    return {"row_key": None, "material_ref": ref_for(client, "material", material_id), "operation_ref": operation_ref, **quantities}


def _rows(entity):
    """详情里每条物料需求的（物料、用料工序、需求量、初始到料、待复核、逐日到料）。"""
    return [(row["business_code"], row["operation_ref"], row["required_quantity"], row["available_quantity"],
             row["review_required"], Counter((item["arrival_date"], item["quantity"]) for item in row["arrivals"]))
            for row in entity["materials"]["requirements"]]


def _rejected(client, ref, message):
    before = state(client)
    assert assert_error(unsplit_preview(client, ref), "constraint_conflict", 409)["error"]["message"] == message
    assert state(client) == before


def _without_context(entity):
    return {key: value for key, value in entity.items() if key != "write_context"}


def test_unsplitting_one_card_returns_its_quantity_materials_and_arrivals_and_leaves_the_other_card(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    _materials(conn, ("STEEL", "钢板"))
    main = ref_for(client)
    op_ref = detail(client, main)["data"]["operations"][0]["ref"]
    save_materials(client, main, [_requirement(client, "STEEL", op_ref, required_quantity=10, available_quantity=2, arrivals=[
        {"arrival_date": _TODAY, "quantity": 3}, {"arrival_date": _LATER, "quantity": 5}])], "unsplit-materials-001")
    _plan, first = split(client, main, "unsplit-split-first-1", as_of_date=_TODAY, quantity=1)
    _plan, second = split(client, main, "unsplit-split-second1", as_of_date=_TODAY, quantity=1)
    card, other = first["child_ref"], second["child_ref"]
    other_before = _without_context(detail(client, other)["data"])

    before = state(client)
    response = unsplit_preview(client, card)
    assert response.status_code == 200, response.get_json()
    plan = response.get_json()["data"]
    assert state(client) == before
    assert {key: plan[key] for key in ("entity_ref", "operation", "child_code", "parent_ref", "parent_code", "returned_quantity",
                                       "parent_quantity_before", "parent_quantity", "parent_ready_status",
                                       "deleted_operation_count", "can_confirm")} == {
        "entity_ref": card, "operation": "batch.unsplit_confirm", "child_code": "FREE-001-1", "parent_ref": main,
        "parent_code": "FREE-001", "returned_quantity": 1, "parent_quantity_before": 3, "parent_quantity": 4,
        "parent_ready_status": "partial", "deleted_operation_count": 1, "can_confirm": True}
    assert plan["materials"] == [{
        "business_code": "STEEL", "label": "钢板", "sequence": 1,
        "parent": {"required_quantity": 6, "available_quantity": 0,
                   "arrivals": [{"arrival_date": _TODAY, "quantity": 1}, {"arrival_date": _LATER, "quantity": 5}]},
        "child": {"required_quantity": 2, "available_quantity": 2, "arrivals": []},
        "after": {"required_quantity": 8, "available_quantity": 2,
                  "arrivals": [{"arrival_date": _TODAY, "quantity": 1}, {"arrival_date": _LATER, "quantity": 5}]},
        "review_required": False}]

    _plan, outcome = unsplit(client, card, "unsplit-confirm-first1")
    assert outcome == {"entity_ref": card, "parent_ref": main, "business_code": "FREE-001", "parent_quantity": 4,
                       "deleted_refs": [card]}
    parent = detail(client, main)["data"]
    assert (parent["fields"]["quantity"], parent["fields"]["ready_status"]) == (4, "partial")
    assert plan["parent_display_ready_status"] == parent["display_ready_status"] == "partial"
    assert _rows(parent) == [("STEEL", op_ref, 8, 2, False, Counter({(_TODAY, 1): 1, (_LATER, 5): 1}))]
    assert_error(client.get(BASE + "/" + card), "entity_not_found", 404)
    assert _without_context(detail(client, other)["data"]) == other_before
    assert [tuple(row) for row in conn.execute("SELECT source_batch_id, child_batch_id FROM BatchQuantitySplits")] == [
        ("FREE-001", "FREE-001-2")]
    assert conn.execute("SELECT SUM(required_qty) FROM BatchMaterials WHERE material_id='STEEL'").fetchone()[0] == 10

    _plan, outcome = unsplit(client, other, "unsplit-confirm-second")
    parent = detail(client, main)["data"]
    assert (outcome["parent_quantity"], parent["fields"]["quantity"], parent["split_lineage"]["children"]) == (5, 5, [])
    assert _rows(parent) == [("STEEL", op_ref, 10, 2, False, Counter({(_TODAY, 1): 1, (_LATER, 5): 1, (_TODAY, 2): 1}))]
    deleted = delete_batches(client, [main], key="unsplit-delete-parent1")
    assert deleted.status_code == 200 and deleted.get_json()["result"] == "committed", deleted.get_json()


def _route_part(client):
    """零件 PU 的工艺：第 10 道车削、第 20 道铣削（自制、工时齐全），已结章；之后经公开建批按模板生成工序。"""
    conn = client.batch_conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PU-CUT','车削','internal'),('PU-MILL','铣削','internal');
        INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) VALUES ('PU','撤销件','10车削20铣削','no');
        INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id,
            setup_us,unit_us) VALUES
            ('PU',10,'PU-CUT','车削','internal',NULL,NULL,NULL,3600000000,7200000000),
            ('PU',20,'PU-MILL','铣削','internal',NULL,NULL,NULL,1800000000,3600000000);
    """)
    settle_part_template(conn, "PU")
    response = post(client, "create", {"business_code": "PU-B", "part_ref": ref_for(client, "part", "PU"), "fields": {
        "quantity": 10, "due_date": "2026-10-20", "priority": "normal", "ready_status": "yes", "ready_date": None,
        "remark": None}}, key="pairing-create-batch-01")
    assert response.get_json()["result"] == "committed", response.get_json()
    return ref_for(client, key="PU-B")


def _sync(client, ref, materials, key):
    """经公开差异同步按零件现用模板更新 ``ref`` 的工序；``materials`` 给随删除工序要改绑的用料去处。"""
    response = client.post(BASE + "/" + ref + "/sync-preview", json={
        "input": {"choices": {}, "materials": materials}, "snapshot_ref": detail(client, ref)["meta"]["snapshot_ref"]})
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    assert data["can_confirm"] is True, data
    confirmed = client.post(BASE + "/" + ref + "/sync-confirm",
                            json=body(data["write_context"], {"preview_ref": data["preview_ref"]}, key))
    assert confirmed.get_json()["result"] == "committed", confirmed.get_json()


def test_a_card_material_on_an_operation_the_parent_dropped_blocks_unsplit_in_the_detail_and_the_preview_alike(batch_client):
    """拆卡后经工艺入口删掉第 20 道，只同步父批，并把父批那道的垫圈改到开工前：卡上的垫圈仍用在第 20 道，父批已没有同一道
    模板工序。卡的详情不发布撤销拆批，原因就是撤销预检点名拒绝的那句；按提示把卡上的垫圈改到开工前，详情与预检一起放行，
    第 10 道的钢板按模板工序归到父批第 10 道。"""
    client, conn = batch_client, batch_client.batch_conn
    _materials(conn, ("STEEL", "钢板"), ("WASHER", "垫圈"))
    parent_ref = _route_part(client)
    ops = {op["sequence"]: op["ref"] for op in detail(client, parent_ref)["data"]["operations"]}
    save_materials(client, parent_ref, [
        _requirement(client, "STEEL", ops[10], required_quantity=10, available_quantity=10),
        _requirement(client, "WASHER", ops[20], required_quantity=10, available_quantity=10)], "pairing-materials-0001")
    _plan, outcome = split(client, parent_ref, "pairing-split-card-001", quantity=4)
    card = outcome["child_ref"]

    process_command(conn, "PU", "route_confirm", route_input(conn, "10车削", "PU"), "pairing-route-drop-twenty")
    washer = next(row["row_key"] for row in detail(client, parent_ref)["data"]["materials"]["requirements"]
                  if row["business_code"] == "WASHER")
    _sync(client, parent_ref, {washer: None}, "pairing-parent-sync-001")
    assert [op["sequence"] for op in detail(client, parent_ref)["data"]["operations"]] == [10]
    assert [op["sequence"] for op in detail(client, card)["data"]["operations"]] == [10, 20]

    message = "子批“PU-B-1”的物料“垫圈”用在第 20 道，原批里已没有对应工序。请先在子批物料需求里把它改到开工前或其他工序，再撤销拆批。"
    assert _unsplit_capability(client, card) == (False, message)
    _rejected(client, card, message)
    card_washer = next(row for row in detail(client, card)["data"]["materials"]["requirements"] if row["business_code"] == "WASHER")
    save_materials(client, card, [{"row_key": card_washer["row_key"], "material_ref": ref_for(client, "material", "WASHER"),
                                   "operation_ref": None, "required_quantity": 4, "available_quantity": 4}], "pairing-card-unbind-01")
    assert _unsplit_capability(client, card) == (True, None)

    plan, _outcome = unsplit(client, card, "pairing-unsplit-000001")
    assert [(row["business_code"], row["sequence"], row["after"]["required_quantity"]) for row in plan["materials"]] == [
        ("STEEL", 10, 10), ("WASHER", None, 10)]
    parent = detail(client, parent_ref)["data"]
    assert parent["fields"]["quantity"] == 10
    assert [(row[0], row[1], row[2], row[3]) for row in _rows(parent)] == [("STEEL", ops[10], 10, 10), ("WASHER", None, 10, 10)]
    assert plan["parent_display_ready_status"] == parent["display_ready_status"]


def test_demand_only_the_parent_has_turns_pending_and_the_whole_batch_unready(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    _materials(conn, ("STEEL", "钢板"), ("PAINT", "油漆"))
    main = ref_for(client)
    save_materials(client, main, [_requirement(client, "STEEL", required_quantity=10, available_quantity=10)], "parent-only-mat-0001")
    _plan, outcome = split(client, main, "parent-only-split-001", quantity=2)
    save_materials(client, main, [_requirement(client, "PAINT", required_quantity=3, available_quantity=3)], "parent-only-mat-0002")
    assert detail(client, main)["data"]["fields"]["ready_status"] == "yes"

    plan, _outcome = unsplit(client, outcome["child_ref"], "parent-only-unsplit01")
    assert [(row["business_code"], row["child"] is None, row["review_required"]) for row in plan["materials"]] == [
        ("STEEL", False, False), ("PAINT", True, True)]
    # 落库的维护标记记为未齐；详情与列表显示的是有效齐套：有一行待复核，算不出，显示“待核对”。预检分别预告这两样。
    assert (plan["parent_ready_status"], plan["parent_display_ready_status"]) == ("no", None)
    parent = detail(client, main)["data"]
    assert (parent["fields"]["ready_status"], parent["display_ready_status"]) == ("no", None)
    assert _rows(parent) == [("STEEL", None, 10, 10, False, Counter()), ("PAINT", None, 3, 3, True, Counter())]


def test_without_materials_on_either_side_the_parent_keeps_its_ready_flag(batch_client):
    client = batch_client
    update_batch(client, "nomat-unsplit-fields1", quantity=6, ready_status="yes", ready_date="2026-10-20")
    main = ref_for(client)
    _plan, outcome = split(client, main, "nomat-unsplit-split01", quantity=2)
    plan, _outcome = unsplit(client, outcome["child_ref"], "nomat-unsplit-confirm")
    assert (plan["materials"], plan["parent_ready_status"]) == ([], "yes")
    fields = detail(client, main)["data"]["fields"]
    assert (fields["quantity"], fields["ready_status"], fields["ready_date"]) == (6, "yes", "2026-10-20")


def test_a_card_with_a_sub_card_unsplits_the_sub_card_first_and_then_every_batch_deletes(batch_client):
    client = batch_client
    update_batch(client, "subfirst-quantity-001", quantity=12)
    main = ref_for(client)
    _plan, card = split(client, main, "subfirst-split-card01", quantity=4)
    _plan, sub_card = split(client, card["child_ref"], "subfirst-split-sub-01", quantity=2)
    _rejected(client, card["child_ref"], BLOCKER_MESSAGES["card_has_sub_card"])
    assert reasons(detail(client, card["child_ref"])["data"])["batch.unsplit_confirm"] == BLOCKER_MESSAGES["card_has_sub_card"]

    _plan, outcome = unsplit(client, sub_card["child_ref"], "subfirst-unsplit-sub1")
    assert (outcome["parent_ref"], outcome["business_code"], outcome["parent_quantity"]) == (card["child_ref"], "FREE-001-1", 4)
    _plan, outcome = unsplit(client, card["child_ref"], "subfirst-unsplit-card")
    assert (outcome["business_code"], outcome["parent_quantity"]) == ("FREE-001", 12)
    _rejected(client, main, BLOCKER_MESSAGES["not_split_card"])
    deleted = delete_batches(client, [main], key="subfirst-delete-main1")
    assert deleted.status_code == 200 and deleted.get_json()["result"] == "committed", deleted.get_json()


def test_the_card_and_its_parent_must_both_be_out_of_the_current_plan(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    update_batch(client, "plan-gate-quantity-01", quantity=6)
    main = ref_for(client)
    # 排进正式计划的自制工序要有工时；卡照抄原批工序。
    response = post(client, "operation_update", {"operation_ref": detail(client, main)["data"]["operations"][0]["ref"],
                                                 "fields": {"setup_hours": 0, "unit_hours": 1}}, key="plan-gate-op-hours-01", ref=main)
    assert response.status_code == 200, response.get_json()
    _plan, first = split(client, main, "plan-gate-split-first", quantity=2)
    _plan, second = split(client, main, "plan-gate-split-secnd", quantity=1)
    ledger = LedgerCase(conn)
    op_of = {code: conn.execute("SELECT id FROM BatchOperations WHERE batch_id=?", (code,)).fetchone()[0]
             for code in ("FREE-001", "FREE-001-2")}

    ledger.plan(8, [op_of["FREE-001"]])
    message = "原批“FREE-001”：" + BLOCKER_MESSAGES["in_plan"]
    assert _unsplit_capability(client, first["child_ref"]) == (False, message)
    _rejected(client, first["child_ref"], message)
    withdraw_batch(conn, "FREE-001")
    assert _unsplit_capability(client, first["child_ref"]) == (True, None)
    unsplit(client, first["child_ref"], "plan-gate-unsplit-01")

    ledger.plan(9, [op_of["FREE-001-2"]])
    card = detail(client, second["child_ref"])["data"]
    assert reasons(card)["batch.unsplit_confirm"] == BLOCKER_MESSAGES["in_plan"]
    _rejected(client, second["child_ref"], BLOCKER_MESSAGES["in_plan"])


def _unsplit_capability(client, ref):
    """详情发布的撤销拆批能力位与阻断原因（None 表示可用）。"""
    entity = detail(client, ref)["data"]
    return entity["write_context"]["capabilities"]["batch.unsplit_confirm"], reasons(entity).get("batch.unsplit_confirm")


def _plannable_card(client):
    """FREE-001 改成 6 件、第 1 道排得进正式计划并能报工、第 2 道由 S1 外协，拆出 2 件的 FREE-001-1；返回（主批 ref、卡 ref、
    主批第 1 道工序 id、主批第 2 道工序的永久编号）。"""
    conn = client.batch_conn
    update_batch(client, "gate-card-quantity-01", quantity=6)
    op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]
    conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000, machine_id='M1', operator_id='O1' WHERE id=?", (op_id,))
    conn.commit()
    external_ref = add_external_operation(conn)
    _plan, card = split(client, ref_for(client), "gate-card-split-0001", quantity=2)
    return ref_for(client), card["child_ref"], op_id, external_ref


@pytest.mark.parametrize("gate", ("reports", "outsourcing"))
def test_the_card_detail_reports_the_parent_structure_gate_word_for_word_like_the_preview(batch_client, gate):
    """父批有效报工（排进计划后报了工）或在外协工序上登记了发出：卡本身干净，详情的撤销拆批能力就不可用，原因与撤销预检
    拒绝的那句逐字相同（父批在计划里一种见上一条）。"""
    client = batch_client
    _main, card, op_id, external_ref = _plannable_card(client)
    assert _unsplit_capability(client, card) == (True, None)
    if gate == "reports":
        ledger = LedgerCase(client.batch_conn)
        ledger.plan(8, [op_id])
        ledger.command("create", ledger.task(8, op_id), ledger.values(1))
    else:
        register_outsourcing(client, "FREE-001", external_ref)
    message = "原批“FREE-001”：" + BLOCKER_MESSAGES[gate]
    assert _unsplit_capability(client, card) == (False, message)
    _rejected(client, card, message)


def _trace_statements(conn, action):
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        result = action()
    finally:
        conn.set_trace_callback(None)
    return result, statements


def _select_count(statements, table):
    return sum(sql.lstrip().upper().startswith("SELECT") and table in sql for sql in statements)


def test_non_leaf_card_short_circuits_lineage_reads_in_detail_and_unsplit_preview(batch_client):
    """分卡还拆出了下级子卡且带工序用料绑定时：详情在父批门之前短路、撤销预检在父子工序映射之前短路，两条路径都不查
    WorkbenchTemplateLineageOrigins，仍分别给出“先撤子卡”禁用原因与 409；合法叶卡绑定用料时两条路径都会查血缘。"""
    client, conn = batch_client, batch_client.batch_conn
    _materials(conn, ("STEEL", "钢板"))
    main = ref_for(client)
    main_op = detail(client, main)["data"]["operations"][0]["ref"]
    save_materials(client, main, [_requirement(client, "STEEL", main_op, required_quantity=5, available_quantity=5)],
                   "non-leaf-lineage-mat-001")
    _plan, card = split(client, main, "non-leaf-lineage-split-1", quantity=3)
    card_ref = card["child_ref"]
    _plan, sub_card = split(client, card_ref, "non-leaf-lineage-split-2", quantity=1)
    sub_ref = sub_card["child_ref"]

    card_detail, card_detail_sql = _trace_statements(conn, lambda: detail(client, card_ref)["data"])
    assert card_detail["write_context"]["capabilities"]["batch.unsplit_confirm"] is False
    assert reasons(card_detail)["batch.unsplit_confirm"] == BLOCKER_MESSAGES["card_has_sub_card"]
    assert _select_count(card_detail_sql, "WorkbenchTemplateLineageOrigins") == 0

    card_snapshot = detail(client, card_ref)["meta"]["snapshot_ref"]
    card_preview_resp, card_preview_sql = _trace_statements(
        conn,
        lambda: client.post(BASE + "/" + card_ref + "/unsplit-preview", json={"input": {}, "snapshot_ref": card_snapshot}),
    )
    assert assert_error(card_preview_resp, "constraint_conflict", 409)["error"]["message"] == BLOCKER_MESSAGES["card_has_sub_card"]
    assert _select_count(card_preview_sql, "WorkbenchTemplateLineageOrigins") == 0

    sub_detail, sub_detail_sql = _trace_statements(conn, lambda: detail(client, sub_ref)["data"])
    assert sub_detail["write_context"]["capabilities"]["batch.unsplit_confirm"] is True
    assert _select_count(sub_detail_sql, "WorkbenchTemplateLineageOrigins") >= 1

    sub_snapshot = detail(client, sub_ref)["meta"]["snapshot_ref"]
    sub_preview_resp, sub_preview_sql = _trace_statements(
        conn,
        lambda: client.post(BASE + "/" + sub_ref + "/unsplit-preview", json={"input": {}, "snapshot_ref": sub_snapshot}),
    )
    assert sub_preview_resp.status_code == 200, sub_preview_resp.get_json()
    assert _select_count(sub_preview_sql, "WorkbenchTemplateLineageOrigins") >= 1


def test_unsplit_preview_skips_lineage_query_when_card_or_parent_is_in_plan(batch_client):
    """拆卡带工序绑定用料，但卡自身或父批在当前正式计划中时，批次详情（single_template）与撤销预检（single_unsplit）
    均先过结构门短路，查询 WorkbenchTemplateLineageOrigins 均为 0 次；撤出计划后两条路径都会查血缘并正常撤销确认。"""
    client, conn = batch_client, batch_client.batch_conn
    _materials(conn, ("STEEL", "钢板"))
    update_batch(client, "plan-lineage-qty-0001", quantity=6)
    main = ref_for(client)
    main_op_ref = detail(client, main)["data"]["operations"][0]["ref"]
    assert post(
        client,
        "operation_update",
        {"operation_ref": main_op_ref, "fields": {"setup_hours": 0, "unit_hours": 1}},
        key="plan-lineage-op-00001",
        ref=main,
    ).status_code == 200
    save_materials(
        client,
        main,
        [_requirement(client, "STEEL", main_op_ref, required_quantity=6, available_quantity=6)],
        "plan-lineage-mat-0001",
    )
    _plan, first = split(client, main, "plan-lineage-split-01", quantity=2)
    _plan, second = split(client, main, "plan-lineage-split-02", quantity=1)
    card_a, card_b = first["child_ref"], second["child_ref"]

    ledger = LedgerCase(conn)
    op_of = {
        code: conn.execute("SELECT id FROM BatchOperations WHERE batch_id=?", (code,)).fetchone()[0]
        for code in ("FREE-001", "FREE-001-2")
    }

    # 1) 父批在当前正式计划中：详情与撤销预检均受父批结构门阻断，查询 WorkbenchTemplateLineageOrigins 均为 0 次。
    parent_msg = "原批“FREE-001”：" + BLOCKER_MESSAGES["in_plan"]
    ledger.plan(8, [op_of["FREE-001"]])
    detail_a_blocked, sql_detail_parent_blocked = _trace_statements(conn, lambda: detail(client, card_a))
    assert detail_a_blocked["data"]["write_context"]["capabilities"]["batch.unsplit_confirm"] is False
    assert reasons(detail_a_blocked["data"])["batch.unsplit_confirm"] == parent_msg
    assert _select_count(sql_detail_parent_blocked, "WorkbenchTemplateLineageOrigins") == 0

    snap_a = detail_a_blocked["meta"]["snapshot_ref"]
    resp_parent_blocked, sql_parent_blocked = _trace_statements(
        conn,
        lambda: client.post(BASE + "/" + card_a + "/unsplit-preview", json={"input": {}, "snapshot_ref": snap_a}),
    )
    assert assert_error(resp_parent_blocked, "constraint_conflict", 409)["error"]["message"] == parent_msg
    assert _select_count(sql_parent_blocked, "WorkbenchTemplateLineageOrigins") == 0

    # 撤出父批后，带工序绑定用料的合法叶卡详情与撤销预检都会查血缘并成功确认。
    withdraw_batch(conn, "FREE-001")
    detail_a_ok, sql_detail_a_ok = _trace_statements(conn, lambda: detail(client, card_a))
    assert detail_a_ok["data"]["write_context"]["capabilities"]["batch.unsplit_confirm"] is True
    assert "batch.unsplit_confirm" not in reasons(detail_a_ok["data"])
    assert _select_count(sql_detail_a_ok, "WorkbenchTemplateLineageOrigins") >= 1

    snap_a_ok = detail_a_ok["meta"]["snapshot_ref"]
    resp_a_ok, sql_a_ok = _trace_statements(
        conn,
        lambda: client.post(BASE + "/" + card_a + "/unsplit-preview", json={"input": {}, "snapshot_ref": snap_a_ok}),
    )
    assert resp_a_ok.status_code == 200, resp_a_ok.get_json()
    assert _select_count(sql_a_ok, "WorkbenchTemplateLineageOrigins") >= 1
    unsplit(client, card_a, "plan-lineage-unsplit1")

    # 2) 拆卡自身在当前正式计划中：详情与撤销预检均受本卡结构门阻断，查询血缘均为 0 次。
    card_msg = BLOCKER_MESSAGES["in_plan"]
    ledger.plan(9, [op_of["FREE-001-2"]])
    detail_b_blocked, sql_detail_card_blocked = _trace_statements(conn, lambda: detail(client, card_b))
    assert detail_b_blocked["data"]["write_context"]["capabilities"]["batch.unsplit_confirm"] is False
    assert reasons(detail_b_blocked["data"])["batch.unsplit_confirm"] == card_msg
    assert _select_count(sql_detail_card_blocked, "WorkbenchTemplateLineageOrigins") == 0

    snap_b = detail_b_blocked["meta"]["snapshot_ref"]
    resp_card_blocked, sql_card_blocked = _trace_statements(
        conn,
        lambda: client.post(BASE + "/" + card_b + "/unsplit-preview", json={"input": {}, "snapshot_ref": snap_b}),
    )
    assert assert_error(resp_card_blocked, "constraint_conflict", 409)["error"]["message"] == card_msg
    assert _select_count(sql_card_blocked, "WorkbenchTemplateLineageOrigins") == 0

    # 撤出拆卡后，合法叶卡详情与撤销预检都会查血缘并成功确认。
    withdraw_batch(conn, "FREE-001-2")
    detail_b_ok, sql_detail_b_ok = _trace_statements(conn, lambda: detail(client, card_b))
    assert detail_b_ok["data"]["write_context"]["capabilities"]["batch.unsplit_confirm"] is True
    assert "batch.unsplit_confirm" not in reasons(detail_b_ok["data"])
    assert _select_count(sql_detail_b_ok, "WorkbenchTemplateLineageOrigins") >= 1

    snap_b_ok = detail_b_ok["meta"]["snapshot_ref"]
    resp_b_ok, sql_b_ok = _trace_statements(
        conn,
        lambda: client.post(BASE + "/" + card_b + "/unsplit-preview", json={"input": {}, "snapshot_ref": snap_b_ok}),
    )
    assert resp_b_ok.status_code == 200, resp_b_ok.get_json()
    assert _select_count(sql_b_ok, "WorkbenchTemplateLineageOrigins") >= 1
    unsplit(client, card_b, "plan-lineage-unsplit2")


def _edit_hours(client, ref, key, **fields):
    operation_ref = detail(client, ref)["data"]["operations"][0]["ref"]
    response = post(client, "operation_update", {"operation_ref": operation_ref, "fields": fields}, ref=ref, key=key)
    assert response.get_json()["result"] == "committed", response.get_json()


def test_unsplit_is_refused_when_the_returned_quantity_overruns_the_parent_operation_work_limit(batch_client):
    """FREE-001（5 件）唯一一道自制工序换型 0、单件 50000 小时；拆出 1 件后父批 4 件把单件改成 60000 小时（共 240000 小时）。
    撤销时卡上 1 件归回父批成 5 件，总工时 300000 小时超出上限，预检按约束冲突拒绝并点名父批、归回后的数量与这道工序。"""
    client = batch_client
    main = ref_for(client)
    _edit_hours(client, main, "unsplit-demand-hours01", setup_hours=0, unit_hours=50000)
    _plan, outcome = split(client, main, "unsplit-demand-split01", quantity=1)
    _edit_hours(client, main, "unsplit-demand-hours02", unit_hours=60000)
    _rejected(client, outcome["child_ref"], "撤销拆批后原批“FREE-001”是 5 件，第 1 道（turning）的总工时（换型工时 + 单件工时 × 数量）"
              "超过 250000 小时，请核对工时或数量。")
