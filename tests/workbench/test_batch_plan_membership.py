"""批次在不在当前正式计划只有一个值：最新正式版的批次头减去这一版的撤出登记。删除、改数量、逐道改工序、拆批与从工艺
更新工序共用同一道结构门，能力与命令取同一份原因、同一先后；删批同事务清掉物料需求；计划号在列表、详情与导出里都读得到。"""

from datetime import date, datetime
from io import BytesIO

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.batch import Batch
from core.models.workbench_batch_query import batch_scope
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.workbench.batch.facts import BLOCKER_MESSAGES
from core.services.workbench.batch.file_codec import write_batch_file
from core.services.workbench.batch.queries import WorkbenchBatchQueryService
from data.repositories.batch_repo import BatchRepository
from tests.workbench.batch_split_support import add_external_operation, register_outsourcing, split
from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    body,
    delete_batches,
    detail,
    list_data,
    post,
    ref_for,
    state,
    withdraw_batch,
)
from tests.workbench.execution_ledger_support import LedgerCase
from tests.workbench.plan_catalog_support import ensure_history_head, insert_schedule_row

_batch_fixture = batch_database
_STRUCTURE_ACTIONS = ("batch.delete", "batch.operation_update", "batch.sync_confirm")


def _free_op(conn):
    return conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]


def _schedule(conn, version, op_id):
    """把一道工序排进正式版 ``version``，同时写下这一版的批次头。"""
    conn.execute("UPDATE BatchOperations SET setup_us = 0 WHERE id = ?", (op_id,))
    insert_schedule_row(conn, version, op_id, "2026-09-10T08:00:00", "2026-09-10T09:00:00")
    conn.commit()


def _delete_preview(client, refs):
    return client.post(BASE + "/bulk-preview", json={"scope": {}, "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
                                                     "input": {"action": "delete", "refs": refs, "patch": {}}})


def _reasons(entity):
    return {item["action"]: item["message"] for item in entity["write_context"]["blocked_reasons"]}


def _structure_rejections(client, ref, operation_ref, context):
    """``context`` 是批次进计划前详情签的写票：结构门在核票之前拦下，给出原因而不是“数据已更新”。"""
    snapshot = detail(client, ref)["meta"]["snapshot_ref"]
    responses = [
        _delete_preview(client, [ref]),
        post(client, "update", {"fields": {"quantity": 9}}, key="membership-quantity-0001", ref=ref, context=context),
        post(client, "operation_update", {"operation_ref": operation_ref, "fields": {"unit_hours": 1}},
             key="membership-operation-0001", ref=ref, context=context),
        client.post(BASE + "/" + ref + "/split-preview",
                    json={"input": {"as_of_date": date.today().isoformat()}, "snapshot_ref": snapshot}),
        client.post(BASE + "/" + ref + "/sync-preview", json={"input": {}, "snapshot_ref": snapshot}),
    ]
    return [assert_error(response, "constraint_conflict", 409)["error"]["message"] for response in responses]


def test_structure_writes_follow_membership_in_the_latest_version(batch_client):
    """FREE-001 排进最新正式版 v8：删除、改数量、逐道改工序、拆批预检与从工艺更新工序预检都给同一句“先撤出”，改备注照常；
    之后 v9 只排 B1，FREE-001 只留在旧版里，不在当前计划，改数量与删除都放行。"""
    client, conn = batch_client, batch_client.batch_conn
    ref = ref_for(client)
    before_plan = detail(client, ref)["data"]
    operation_ref = before_plan["operations"][0]["ref"]
    _schedule(conn, 8, _free_op(conn))
    entity = detail(client, ref)["data"]
    assert entity["plan_membership"] == {"state": "in_plan", "version": 8}
    assert {action: _reasons(entity).get(action) for action in _STRUCTURE_ACTIONS} == dict.fromkeys(
        _STRUCTURE_ACTIONS, BLOCKER_MESSAGES["in_plan"])
    assert entity["write_context"]["capabilities"]["batch.withdraw"] is True
    before = state(client)
    assert _structure_rejections(client, ref, operation_ref, before_plan["write_context"]) == [BLOCKER_MESSAGES["in_plan"]] * 5
    assert state(client) == before
    assert post(client, "update", {"fields": {"remark": "plan-kept"}}, key="membership-remark-0001", ref=ref).status_code == 200

    _schedule(conn, 9, 31)
    entity = detail(client, ref)["data"]
    assert entity["plan_membership"] == {"state": "not_in_plan", "version": 9}
    assert entity["write_context"]["capabilities"]["batch.delete"] is True
    assert _reasons(entity)["batch.withdraw"] == BLOCKER_MESSAGES["not_in_plan"]
    assert post(client, "update", {"fields": {"quantity": 9}}, key="membership-quantity-0002", ref=ref).status_code == 200
    assert delete_batches(client, [ref], key="membership-delete-00001").status_code == 200


def test_whole_batch_deferred_in_the_latest_version_is_in_plan_until_withdrawn(batch_client):
    """最新正式版只把 FREE-001 记作整批待料（有批次头、没有排程行）：它仍在当前计划里，删除先撤出；撤出后删除放行。"""
    client, conn = batch_client, batch_client.batch_conn
    ref = ref_for(client)
    conn.execute("UPDATE BatchOperations SET setup_us = 0 WHERE batch_id = 'FREE-001'")
    ensure_history_head(conn, 8, schedule_time="2026-09-10T08:00:00", deferred_op_ids=[_free_op(conn)])
    conn.commit()
    assert detail(client, ref)["data"]["plan_membership"] == {"state": "in_plan", "version": 8}
    assert assert_error(_delete_preview(client, [ref]), "constraint_conflict", 409)["error"]["message"] == BLOCKER_MESSAGES["in_plan"]
    withdraw_batch(conn, "FREE-001")
    entity = detail(client, ref)["data"]
    assert entity["plan_membership"] == {"state": "withdrawn", "version": 8}
    assert entity["write_context"]["capabilities"]["batch.delete"] is True
    assert delete_batches(client, [ref], key="deferred-delete-000001").status_code == 200


_LAYERS = ("split_source", "in_plan", "reports", "outsourcing")
# 叠到这一层时（删除原因, 结构原因, 撤出原因）；None 表示放行。
_EXPECTED = {
    "split_source": ("split_source", None, "not_in_plan"),
    "in_plan": ("in_plan", "in_plan", None),
    "reports": ("reports", "reports", "withdraw_reports"),
    "outsourcing": ("outsourcing", "outsourcing", "withdraw_outsourcing"),
}


def _add_layer(client, ref, ledger, op_id, external_ref, layer):
    conn = client.batch_conn
    if layer == "split_source":
        split(client, ref, "order-split-source-0001", quantity=1)
        return
    if layer == "in_plan":
        ledger.plan(8, [op_id])
    elif layer == "reports":
        ledger.command("create", ledger.task(8, op_id), ledger.values(1))
    else:
        register_outsourcing(client, "FREE-001", external_ref)
    conn.commit()


@pytest.mark.parametrize("top", _LAYERS)
def test_blocker_order_is_shared_by_commands_and_capabilities(batch_client, top):
    """自下而上逐层叠加拆批来源、在当前计划、有效报工、外协登记：上层原因压过下层；删除先看结构门再看拆批关系，撤出只看
    外协、报工与成员状态。详情能力、批量删除预检、逐道改工序与撤出命令给出同一句原因；命令拿的是动作还能用时签的写票，
    门禁在核票之前拦下。"""
    client, conn = batch_client, batch_client.batch_conn
    ref = ref_for(client)
    op_id = _free_op(conn)
    conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000, machine_id='M1', operator_id='O1' WHERE id=?", (op_id,))
    conn.commit()
    # 第 2 道由 S1 外协：外协登记那一层登记在它上面。
    external_ref = add_external_operation(conn)
    early = detail(client, ref)["data"]
    operation_ref = early["operations"][0]["ref"]
    ledger, planned = LedgerCase(conn), None
    for layer in _LAYERS[: _LAYERS.index(top) + 1]:
        _add_layer(client, ref, ledger, op_id, external_ref, layer)
        if layer == "in_plan":
            planned = detail(client, ref)["data"]["write_context"]
    removal, structure, withdrawal = _EXPECTED[top]

    reasons = _reasons(detail(client, ref)["data"])
    assert {action: reasons.get(action) for action in ("batch.delete", "batch.operation_update", "batch.withdraw")} == {
        "batch.delete": BLOCKER_MESSAGES[removal],
        "batch.operation_update": structure and BLOCKER_MESSAGES[structure],
        "batch.withdraw": withdrawal and BLOCKER_MESSAGES[withdrawal],
    }
    assert assert_error(_delete_preview(client, [ref]), "constraint_conflict", 409)["error"]["message"] == BLOCKER_MESSAGES[removal]
    if structure is not None:
        response = post(client, "operation_update", {"operation_ref": operation_ref, "fields": {"unit_hours": 2}},
                        key="order-operation-update-01", ref=ref, context=early["write_context"])
        assert assert_error(response, "constraint_conflict", 409)["error"]["message"] == BLOCKER_MESSAGES[structure]
    if withdrawal is not None and planned is not None:
        response = post(client, "withdraw", {"declared_operator": "调度员", "reason": "改期"}, key="order-withdraw-000001",
                        ref=ref, context=planned)
        assert assert_error(response, "constraint_conflict", 409)["error"]["message"] == BLOCKER_MESSAGES[withdrawal]


def test_sync_confirm_needs_the_structure_gate_and_a_settled_template(batch_client):
    """从工艺更新工序：零件工艺没盖齐确认章时报缺项；盖齐后可用；批次排进当前计划后，结构门“先撤出”压过工艺状态。"""
    client, conn = batch_client, batch_client.batch_conn
    ref = ref_for(client)
    entity = detail(client, ref)["data"]
    assert entity["write_context"]["capabilities"]["batch.sync_confirm"] is False
    assert _reasons(entity)["batch.sync_confirm"] == "工艺资料还有缺项，请先补齐下列内容。"
    conn.execute("UPDATE PartOperations SET source='internal',supplier_id=NULL,ext_group_id=NULL,setup_us=0,unit_us=3600000000 "
                 "WHERE part_no='P1'")
    with TransactionManager(conn).transaction(begin_immediate=True):
        conn.execute("UPDATE Parts SET route_parsed='yes' WHERE part_no='P1'")
        settle_part_workflows(conn, ["P1"], now=datetime(2026, 9, 9))
    entity = detail(client, ref)["data"]
    assert entity["write_context"]["capabilities"]["batch.sync_confirm"] is True
    _schedule(conn, 8, _free_op(conn))
    assert _reasons(detail(client, ref)["data"])["batch.sync_confirm"] == BLOCKER_MESSAGES["in_plan"]


def test_deleting_a_batch_purges_its_materials_arrivals_and_stage_bindings(batch_client):
    """FREE-001 有一条绑在本批工序上的物料需求和一次到料：批量删除预检提醒物料会一起删除，确认后三张物料表不留残行。"""
    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    ref = ref_for(client)
    operation_ref = detail(client, ref)["data"]["operations"][0]["ref"]
    saved = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": ref_for(client, "material", "MAT1"), "operation_ref": operation_ref,
        "required_quantity": 5, "available_quantity": 0, "arrivals": [{"arrival_date": "2026-10-08", "quantity": 2}]}]},
        key="purge-materials-000001", ref=ref)
    assert saved.status_code == 200, saved.get_json()
    requirement_id, = (row[0] for row in conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='FREE-001'"))

    def linked_rows():
        return [conn.execute("SELECT COUNT(*) FROM " + table + " WHERE requirement_id=?", (requirement_id,)).fetchone()[0]
                for table in ("BatchMaterialArrivals", "BatchMaterialStages")]

    assert linked_rows() == [1, 1]
    preview = _delete_preview(client, [ref])
    assert preview.status_code == 200, preview.get_json()
    data = preview.get_json()["data"]
    assert data["can_confirm"] is True and data["warnings"] == [{
        "code": "deleted_materials_purged", "message": "要删除的批次里有物料需求，物料需求和到料登记会随批次一起删除，删除后不能恢复。"}]
    confirmed = client.post(BASE + "/bulk-confirm", json=body(data["write_context"], {"preview_ref": data["preview_ref"]},
                                                              "purge-delete-confirm-01"))
    assert confirmed.status_code == 200, confirmed.get_json()
    assert conn.execute("SELECT COUNT(*) FROM BatchMaterials WHERE batch_id='FREE-001'").fetchone()[0] == 0
    assert linked_rows() == [0, 0]


def _replace_preview(client):
    content = write_batch_file([["FREE-001", None, "P1", 5, "2026-10-20", "普通", "齐套", "", "replace-kept", "未开工", "齐套"]])
    response = client.post(BASE + "/import-preview", data={
        "mode": "replace", "scope": "{}", "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
        "file": (BytesIO(content), "batches.xlsx")}, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def _version_archive(conn, version):
    return {table: [tuple(row) for row in conn.execute("SELECT * FROM " + table + " WHERE version=? ORDER BY rowid", (version,))]
            for table in ("ScheduleHistory", "Schedule", "ScheduleVersionBatches")}


def test_replace_import_keeps_a_batch_in_the_current_plan_until_it_is_withdrawn(batch_client):
    """清除重导要删掉文件里没有的 B1：B1 在当前正式版 v7 里，删除项报“先撤出”、整单不能确认；撤出后同一份文件可以确认，
    B1 删掉，v7 的头行、排程行与批次头原样可回看。"""
    client, conn = batch_client, batch_client.batch_conn
    b1_ref = ref_for(client, key="B1")
    blocked = _replace_preview(client)
    assert blocked["can_confirm"] is False and blocked["write_context"] is None
    deleted = {item["entity_ref"]: item for item in blocked["deleted"]}
    assert deleted[b1_ref]["errors"] == [BLOCKER_MESSAGES["in_plan"]]
    assert deleted[b1_ref]["before"]["material_requirement_count"] == conn.execute(
        "SELECT COUNT(*) FROM BatchMaterials WHERE batch_id='B1'").fetchone()[0]

    archive = _version_archive(conn, 7)
    assert all(archive.values())
    withdraw_batch(conn, "B1")
    allowed = _replace_preview(client)
    assert allowed["can_confirm"] is True and {item["entity_ref"] for item in allowed["deleted"]} == {b1_ref, ref_for(client)}
    assert all(item["errors"] == [] for item in allowed["deleted"])
    confirmed = client.post(BASE + "/import-confirm", json=body(allowed["write_context"], {"preview_ref": allowed["preview_ref"]},
                                                                "replace-confirm-000001"))
    assert confirmed.status_code == 200, confirmed.get_json()
    assert conn.execute("SELECT COUNT(*) FROM Batches WHERE batch_id='B1'").fetchone()[0] == 0
    assert _version_archive(conn, 7) == archive


def test_plan_code_is_sorted_filtered_searched_detailed_and_exported(batch_client):
    """计划号是批次头的一列：列表排序（库内排序与读齐套后的内存排序同序，空值在后）、可空列筛选、关键字搜索、列筛选候选值、
    详情与批次清单导出都带它。"""
    client, conn = batch_client, batch_client.batch_conn
    with TransactionManager(conn).transaction():
        repo = BatchRepository(conn)
        for code, plan_code in (("PC-A", "JH-02"), ("PC-B", "jh-01"), ("PC-C", None)):
            repo.create(Batch(batch_id=code, part_no="P1", quantity=1, ready_status="no", plan_code=plan_code))
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())

    def listed(**scope):
        entities = reader.read_page(batch_scope({"query": "PC-", "size": 10, **scope}))[0]["entities"]
        return [(row["business_code"], row["plan_code"]) for row in entities]

    ordered = [("PC-A", "JH-02"), ("PC-B", "jh-01"), ("PC-C", None)]
    assert listed(sort="plan_code") == listed(sort="plan_code", focus="unready") == ordered
    assert listed(sort="plan_code", direction="desc") == listed(sort="plan_code", direction="desc", focus="unready") == ordered[::-1]
    assert listed(column_filters={"plan_code": ["jh-01", None]}) == ordered[1:]
    assert [row["business_code"] for row in reader.read_page(batch_scope({"query": "jh-0", "size": 10}))[0]["entities"]] == ["PC-A", "PC-B"]
    assert reader.read_facets(batch_scope({"query": "PC-"}), "plan_code")[0]["values"] == ["JH-02", "jh-01", None]
    assert reader.read_facets(batch_scope({"query": "PC-", "focus": "unready"}), "plan_code")[0]["values"] == ["JH-02", "jh-01", None]

    refs = [ref_for(client, key=code) for code, _ in ordered]
    assert detail(client, refs[0])["data"]["plan_code"] == "JH-02"
    with reader.facts.detached_read_snapshot(bind=lambda _fingerprint: None, mode="batch_export", target_refs=tuple(refs)) as snap:
        exported = reader.export_entities(snap, refs)
    assert [(row["business_code"], row["plan_code"]) for row in exported] == ordered
