"""建批即生成工序与批量生成工序：表单新建、文件导入新建时零件工艺已齐就同事务按模板生成工序并写出生血缘，未齐的只建批次
并提醒；复制照来源克隆工序，不再生成；批次列表“批量生成工序”按将生成、已有工序、工艺未齐三组预检，只生成第一组。"""

from datetime import datetime
from io import BytesIO

from core.infrastructure.transaction import TransactionManager
from core.models.part import Part
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.workbench.batch.file_codec import write_batch_file
from data.repositories.part_repo import PartRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository
from tests.workbench.batch_support import BASE, batch_database, body, detail, list_data, post, ref_for

_batch_fixture = batch_database
_FIELDS = {"quantity": 5, "due_date": "2026-10-20", "priority": "normal", "ready_status": "yes",
           "ready_date": None, "remark": None}
_NOT_GENERATED = {"code": "operations_not_generated",
                  "message": "零件工艺还没齐，批次已建好；工艺齐了以后到批次列表点「批量生成工序」。"}


def _settle_p1(conn):
    """零件 P1 的唯一模板工序改成齐全的自制工序，再像工艺页保存那样结算确认章：工时章成立即工艺已齐。"""
    with TransactionManager(conn).transaction(begin_immediate=True):
        conn.execute("UPDATE PartOperations SET source='internal',supplier_id=NULL,ext_group_id=NULL,setup_hours=0,"
                     "unit_hours=1 WHERE part_no='P1'")
        conn.execute("UPDATE Parts SET route_parsed='yes' WHERE part_no='P1'")
        settle_part_workflows(conn, ["P1"], now=datetime(2026, 9, 9))


def _p2(conn):
    with TransactionManager(conn).transaction():
        return PartRepository(conn).create(Part(part_no="P2", part_name="part-two"))


def _create(client, code, key, part_ref=None):
    response = post(client, "create", {"business_code": code, "part_ref": part_ref or ref_for(client, "part", "P1"),
                                       "fields": _FIELDS}, key=key)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _operation_count(conn, code):
    return conn.execute("SELECT COUNT(*) FROM BatchOperations WHERE batch_id=?", (code,)).fetchone()[0]


def _template_21(conn):
    return conn.execute("SELECT ref, revision FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key='21' "
                        "AND active=1").fetchone()


def test_form_create_generates_template_operations_with_birth_lineage_when_the_part_is_ready(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    _settle_p1(conn)
    created = _create(client, "GEN-READY", "generate-form-ready-01")
    assert created["data"]["operation_count"] == 1 and created["warnings"] == []
    [operation] = detail(client, created["data"]["entity_ref"])["data"]["operations"]
    assert (operation["sequence"], operation["setup_hours"], operation["unit_hours"]) == (1, 0, 1)
    [origin] = WorkbenchTemplateLineageRepository(conn).origin_rows([operation["ref"]])
    template_ref, template_revision = _template_21(conn)
    assert (origin["template_operation_ref"], origin["template_revision"]) == (template_ref, template_revision)
    assert origin["source_eligible"] == 1 and origin["instance_modified"] == 0


def test_form_create_with_an_unready_part_creates_the_batch_alone_and_says_so(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    created = _create(client, "GEN-LATER", "generate-form-later-01")
    assert created["data"]["operation_count"] == 0 and created["warnings"] == [_NOT_GENERATED]
    assert _operation_count(conn, "GEN-LATER") == 0


def test_import_generates_operations_only_for_new_batches_of_ready_parts(batch_client):
    """一份文件里两个零件：工艺已齐的 P1 两批都生成，未齐的 P2 只建批次；预检逐行说清会不会自动生成工序。"""
    client, conn = batch_client, batch_client.batch_conn
    _settle_p1(conn)
    _p2(conn)
    content = write_batch_file([[code, None, part, 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"]
                                for code, part in (("IMP-A", "P1"), ("IMP-B", "P2"), ("IMP-C", "P1"))]
                               + [["FREE-001", None, "P1", 5, "", "", "", "", "改备注", "未开工", "齐套"]])
    preview = client.post(BASE + "/import-preview", data={
        "mode": "overwrite", "scope": "{}", "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
        "file": (BytesIO(content), "batches.xlsx")}, content_type="multipart/form-data").get_json()["data"]
    assert [(row["action"], row["will_generate_operations"]) for row in preview["rows"]] == [
        ("create", True), ("create", False), ("create", True), ("update", False)]
    confirmed = client.post(BASE + "/import-confirm", json=body(
        preview["write_context"], {"preview_ref": preview["preview_ref"]}, "generate-import-confirm1")).get_json()
    assert confirmed["ok"] is True, confirmed
    items = {item["business_code"]: item for item in confirmed["data"]["items"]}
    assert {code: items[code]["operation_count"] for code in ("IMP-A", "IMP-B", "IMP-C")} == {"IMP-A": 1, "IMP-B": 0, "IMP-C": 1}
    assert "operation_count" not in items["FREE-001"]
    assert [warning for warning in confirmed["warnings"] if warning["code"] == "operations_not_generated"] == [_NOT_GENERATED]
    assert [_operation_count(conn, code) for code in ("IMP-A", "IMP-B", "IMP-C", "FREE-001")] == [1, 0, 1, 1]


def test_copy_clones_the_source_operations_without_generating_more(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    _settle_p1(conn)
    source = _create(client, "GEN-SRC", "generate-copy-source1")["data"]["entity_ref"]
    preview = client.post(BASE + "/bulk-preview", json={"scope": {}, "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
                                                       "input": {"action": "copy", "refs": [source], "patch": {}}}).get_json()["data"]
    confirmed = client.post(BASE + "/bulk-confirm", json=body(preview["write_context"], {"preview_ref": preview["preview_ref"]},
                                                              "generate-copy-confirm1"))
    assert confirmed.status_code == 200, confirmed.get_json()
    assert _operation_count(conn, "GEN-SRC") == 1 and _operation_count(conn, confirmed.get_json()["data"]["items"][0]["business_code"]) == 1


def _generate_preview(client, refs, snapshot_ref=None):
    return client.post(BASE + "/bulk-preview", json={
        "scope": {}, "snapshot_ref": list_data(client)["meta"]["snapshot_ref"] if snapshot_ref is None else snapshot_ref,
        "input": {"action": "generate_operations", "refs": refs}})


def test_bulk_generate_operations_groups_the_selection_and_generates_only_the_first_group(batch_client):
    """五批：两批工艺已齐还没工序、两批已有工序、一批零件工艺未齐。预检分三组写明原因，确认只给第一组生成并回三组计数；
    再选同样五批时没有可生成的，预检照常给原因但不签确认票。"""
    client, conn = batch_client, batch_client.batch_conn
    p2_ref = _p2(conn)
    waiting = [_create(client, code, "generate-bulk-" + code.lower())["data"]["entity_ref"] for code in ("GEN-A", "GEN-B")]
    unready = _create(client, "GEN-D", "generate-bulk-gen-d", part_ref=p2_ref)["data"]["entity_ref"]
    _settle_p1(conn)
    with_operations = [ref_for(client), _create(client, "GEN-C", "generate-bulk-gen-c")["data"]["entity_ref"]]
    refs = waiting + with_operations + [unready]

    response = _generate_preview(client, refs)
    assert response.status_code == 200, response.get_json()
    preview = response.get_json()["data"]
    assert preview["can_confirm"] is True and preview["groups"] == {"generate": 2, "has_operations": 2, "template_incomplete": 1}
    rows = {row["business_code"]: row for row in preview["rows"]}
    assert {code: rows[code]["group"] for code in rows} == {
        "GEN-A": "generate", "GEN-B": "generate", "FREE-001": "has_operations", "GEN-C": "has_operations",
        "GEN-D": "template_incomplete"}
    assert rows["GEN-A"]["reason"] is None
    assert rows["GEN-C"]["reason"] == "这个批次已经有工序，没有重复生成；要按新工艺更新，请到批次详情更新工序。"
    assert rows["GEN-D"]["reason"] == "零件工艺的工艺路线还没齐，请先到工艺详情查看具体缺项，补齐并保存。"

    confirmed = client.post(BASE + "/bulk-confirm", json=body(preview["write_context"], {"preview_ref": preview["preview_ref"]},
                                                              "generate-bulk-confirm01"))
    assert confirmed.status_code == 200, confirmed.get_json()
    receipt = confirmed.get_json()["data"]
    assert receipt["groups"] == {"generate": 2, "has_operations": 2, "template_incomplete": 1}
    assert sorted((item["business_code"], item["operation_count"]) for item in receipt["items"]) == [("GEN-A", 1), ("GEN-B", 1)]
    assert [_operation_count(conn, code) for code in ("GEN-A", "GEN-B", "FREE-001", "GEN-C", "GEN-D")] == [1, 1, 1, 1, 0]

    again = _generate_preview(client, refs).get_json()["data"]
    # 不能确认的预检照常给明细，但不登记执行资格：没有预检编号、有效期与写票。
    assert (again["can_confirm"], again["preview_ref"], again["expires_at"], again["write_context"]) == (False, None, None, None)
    assert again["groups"] == {"generate": 0, "has_operations": 4, "template_incomplete": 1}


def test_bulk_generate_retry_hint_names_its_own_button(batch_client):
    response = _generate_preview(batch_client, [ref_for(batch_client)], snapshot_ref="")
    assert response.status_code == 400
    assert "重新点「批量生成工序」" in response.get_json()["error"]["message"]
