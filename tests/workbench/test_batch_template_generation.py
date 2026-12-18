"""建批即生成工序与批量生成工序：表单新建、文件导入新建时零件工艺已齐就同事务按模板生成工序并写出生血缘，未齐的只建批次
并提醒；复制照来源克隆工序，不再生成；批次列表“批量生成工序”按将生成、已有工序、工艺未齐三组预检，只生成第一组。"""

from datetime import datetime
from io import BytesIO

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.part import Part
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.workbench.batch.file_codec import write_batch_file
from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.part_repo import PartRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository
from tests._support.sqlite_snapshot import stored_state
from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    body,
    detail,
    list_data,
    post,
    ref_for,
    withdraw_batch,
)

_batch_fixture = batch_database
_FIELDS = {"quantity": 5, "due_date": "2026-10-20", "priority": "normal", "ready_status": "yes",
           "ready_date": None, "remark": None}
_NOT_GENERATED = {"code": "operations_not_generated",
                  "message": "零件工艺还没齐，批次已建好；工艺齐了以后到批次列表点「批量生成工序」。"}


def _settle_p1(conn, unit_us=HOUR_US):
    """零件 P1 的唯一模板工序改成齐全的自制工序（换型 0、单件 ``unit_us``），再像工艺页保存那样结算确认章：工时章成立即
    工艺已齐。"""
    with TransactionManager(conn).transaction(begin_immediate=True):
        conn.execute("UPDATE PartOperations SET source='internal',supplier_id=NULL,ext_group_id=NULL,setup_us=0,"
                     "unit_us=? WHERE part_no='P1'", (unit_us,))
        conn.execute("UPDATE Parts SET route_parsed='yes' WHERE part_no='P1'")
        settle_part_workflows(conn, ["P1"], now=datetime(2026, 9, 9))


def _p2(conn):
    with TransactionManager(conn).transaction():
        return PartRepository(conn).create(Part(part_no="P2", part_name="part-two"))


#: 模板单件工时 200000 小时：1 件在总工时上限（250000 小时）以内，2 件超出。
_HUGE_UNIT_US = 200_000 * HOUR_US
_HUGE_TEMPLATE = "零件工艺第 1 道（original-op）的总工时（换型工时 + 单件工时 × 数量）超过 250000 小时，请核对工时或数量。"


def _create(client, code, key, part_ref=None, quantity=5):
    response = post(client, "create", {"business_code": code, "part_ref": part_ref or ref_for(client, "part", "P1"),
                                       "fields": {**_FIELDS, "quantity": quantity}}, key=key)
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


def test_form_create_refuses_a_quantity_over_the_template_work_limit_before_writing_the_batch(batch_client):
    """零件 P1 的模板单件工时 200000 小时：建 2 件的批次时这道工序总工时超出上限，按数量拒收，批次与工序都没写；
    1 件照常建批并按模板生成工序。"""
    client, conn = batch_client, batch_client.batch_conn
    _settle_p1(conn, unit_us=_HUGE_UNIT_US)
    before = stored_state(conn)
    response = post(client, "create", {"business_code": "GEN-HUGE", "part_ref": ref_for(client, "part", "P1"),
                                       "fields": {**_FIELDS, "quantity": 2}}, key="generate-form-huge-01")
    error = assert_error(response, "invalid_input", 422)["error"]
    assert [(item["path"], item["message"]) for item in error["fields"]] == [("fields.quantity", _HUGE_TEMPLATE)]
    assert stored_state(conn) == before
    created = _create(client, "GEN-HUGE", "generate-form-huge-02", quantity=1)
    assert created["data"]["operation_count"] == 1 and _operation_count(conn, "GEN-HUGE") == 1


def _import_preview(client, rows):
    return client.post(BASE + "/import-preview", data={
        "mode": "overwrite", "scope": "{}", "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
        "file": (BytesIO(write_batch_file(rows)), "batches.xlsx")}, content_type="multipart/form-data").get_json()["data"]


def test_replace_import_checks_and_generates_from_active_templates_skipping_a_soft_deleted_one_with_blank_hours(batch_client):
    """零件 P1 工艺已齐后，在路线里加过一道工时未填的自制工序又删掉（软删行留在模板表）。清除重导一份文件新建 P1 一批：
    预检读的整表快照里有这一行，核对总工时只看现用模板工序，照常可确认；确认按现用模板生成 1 道。"""
    client, conn = batch_client, batch_client.batch_conn
    _settle_p1(conn)
    with TransactionManager(conn).transaction(begin_immediate=True):
        repo = PartOperationRepository(conn)
        repo.mark_deleted_by_id(repo.insert_route_operation(
            part_no="P1", seq=2, op_type_name="deburr", source="internal", op_type_id="OT1", supplier_id=None, ext_us=None))
        settle_part_workflows(conn, ["P1"], now=datetime(2026, 9, 10))
    assert [tuple(row) for row in conn.execute("SELECT seq, status, setup_us, unit_us FROM PartOperations WHERE part_no='P1' "
                                               "ORDER BY seq")] == [(1, "active", 0, HOUR_US), (2, "deleted", None, None)]
    # B1 在当前正式计划里，先撤出才能被清除重导。
    withdraw_batch(conn, "B1")
    response = client.post(BASE + "/import-preview", data={
        "mode": "replace", "scope": "{}", "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
        "file": (BytesIO(write_batch_file([["REP-A", None, "P1", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"]])),
                 "batches.xlsx")}, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    preview = response.get_json()["data"]
    assert [(row["action"], row["will_generate_operations"], row["errors"]) for row in preview["rows"]] == [("create", True, [])]
    assert preview["can_confirm"] is True
    confirmed = client.post(BASE + "/import-confirm", json=body(
        preview["write_context"], {"preview_ref": preview["preview_ref"]}, "generate-replace-confirm1")).get_json()
    assert confirmed["ok"] is True, confirmed
    assert [(item["business_code"], item["operation_count"]) for item in confirmed["data"]["items"]] == [("REP-A", 1)]
    assert [tuple(row) for row in conn.execute("SELECT batch_id, seq FROM BatchOperations")] == [("REP-A", 1)]


def test_import_preview_refuses_a_new_row_whose_quantity_puts_the_template_work_over_the_limit(batch_client):
    """文件新建两行同一零件（模板单件工时 200000 小时）：2 件那行拒收，行错误点名批次号、数量与超限的模板工序，整份不签
    确认票；1 件那行照常新建并生成工序。"""
    client, conn = batch_client, batch_client.batch_conn
    _settle_p1(conn, unit_us=_HUGE_UNIT_US)
    preview = _import_preview(client, [[code, None, "P1", quantity, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"]
                                       for code, quantity in (("IMP-HUGE", 2), ("IMP-ONE", 1))])
    assert [(row["business_code"], row["action"], row["errors"]) for row in preview["rows"]] == [
        ("IMP-HUGE", "rejected", ["批次“IMP-HUGE”的数量 2 件：" + _HUGE_TEMPLATE]),
        ("IMP-ONE", "create", []),
    ]
    assert preview["can_confirm"] is False and preview["write_context"] is None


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


def test_bulk_generate_preview_refuses_every_batch_when_one_quantity_puts_the_template_work_over_the_limit(batch_client):
    """工艺未齐时先建 2 件与 1 件两批，工艺齐了且模板单件工时 200000 小时后批量生成：两批都在“将生成工序”一组，预检就按
    同一读快照里的模板核对总工时，2 件那批的说明写明超出的工序，不签确认票，两批都没有生成工序。"""
    client, conn = batch_client, batch_client.batch_conn
    huge = _create(client, "GEN-TWO", "generate-bulk-huge-two", quantity=2)["data"]["entity_ref"]
    one = _create(client, "GEN-ONE", "generate-bulk-huge-one", quantity=1)["data"]["entity_ref"]
    _settle_p1(conn, unit_us=_HUGE_UNIT_US)
    before = stored_state(conn)
    response = _generate_preview(client, [huge, one])
    assert response.status_code == 200, response.get_json()
    preview = response.get_json()["data"]
    assert preview["groups"] == {"generate": 2, "has_operations": 0, "template_incomplete": 0}
    assert {row["business_code"]: (row["group"], row["reason"]) for row in preview["rows"]} == {
        "GEN-TWO": ("generate", _HUGE_TEMPLATE), "GEN-ONE": ("generate", None)}
    assert (preview["can_confirm"], preview["preview_ref"], preview["write_context"]) == (False, None, None)
    assert stored_state(conn) == before
    assert [_operation_count(conn, code) for code in ("GEN-TWO", "GEN-ONE")] == [0, 0]
