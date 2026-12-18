"""拆批与撤销拆批测试共用的公开路由操作：按详情读票预检、凭预检签的写票确认，以及读详情能力与原因；另有按零件模板
给批次生成工序、补一道外协工序，以及在外协工序上登记发出。"""

from datetime import datetime

from core.infrastructure.transaction import TransactionManager
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.outsourcing.commands import WorkbenchOutsourcingCommandService
from data.repositories.batch_repo import BatchRepository
from data.repositories.workbench_batch_entry_repo import WorkbenchBatchEntryRepository
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
from tests.workbench.batch_support import BASE, body, detail, post, ref_for
from web.routes.workbench.write_context import admit_write_context, issue_write_context


def split_preview(client, ref, payload):
    return client.post(BASE + "/" + ref + "/split-preview",
                       json={"input": payload, "snapshot_ref": detail(client, ref)["meta"]["snapshot_ref"]})


def split(client, ref, key, **payload):
    """按 ``payload`` 预检并确认一次拆批，返回 (预检, 回执)。"""
    response = split_preview(client, ref, payload)
    assert response.status_code == 200, response.get_json()
    plan = response.get_json()["data"]
    confirmed = client.post(BASE + "/" + ref + "/split-confirm",
                            json=body(plan["write_context"], {"preview_ref": plan["preview_ref"]}, key))
    assert confirmed.status_code == 200, confirmed.get_json()
    return plan, confirmed.get_json()["data"]


def unsplit_preview(client, ref):
    return client.post(BASE + "/" + ref + "/unsplit-preview",
                       json={"input": {}, "snapshot_ref": detail(client, ref)["meta"]["snapshot_ref"]})


def unsplit(client, ref, key):
    """预检并确认撤销 ``ref`` 这张卡的拆批，返回 (预检, 回执)。"""
    response = unsplit_preview(client, ref)
    assert response.status_code == 200, response.get_json()
    plan = response.get_json()["data"]
    confirmed = client.post(BASE + "/" + ref + "/unsplit-confirm",
                            json=body(plan["write_context"], {"preview_ref": plan["preview_ref"]}, key))
    assert confirmed.status_code == 200, confirmed.get_json()
    return plan, confirmed.get_json()["data"]


def reasons(entity):
    return {item["action"]: item["message"] for item in entity["write_context"]["blocked_reasons"]}


def update_batch(client, key, ref=None, **fields):
    response = post(client, "update", {"fields": fields}, key=key, ref=ref or ref_for(client))
    assert response.status_code == 200, response.get_json()


def save_materials(client, ref, rows, key):
    response = post(client, "materials_update", {"removed_keys": [], "rows": rows}, key=key, ref=ref)
    assert response.status_code == 200, response.get_json()


def copy_template_operations(conn, batch_id, part_no):
    """在调用方事务里按零件现用模板给 ``batch_id`` 生成工序（建批生成工序与差异同步用的同一模板复制原语）。"""
    template = WorkbenchBatchEntryRepository(conn).template_tables([part_no])
    writer = TemplateLineageWriter(conn)
    groups = {row["group_id"]: row for row in template["ExternalGroups"]}
    prepared = writer.prepare_templates(template["PartOperations"], facts=template, groups=groups)
    writer.copy_prepared_templates([TemplateCopyTarget(batch_id, prepared)])


def create_with_template_operations(conn, batch, part_no):
    """新建批次并按零件现用模板生成工序。"""
    with TransactionManager(conn).transaction():
        BatchRepository(conn).create(batch)
        copy_template_operations(conn, batch.batch_id, part_no)


def add_external_operation(conn):
    """给夹具批次 FREE-001 补第 2 道由供应商 S1 单独承接的外协工序：零件 P1 先有这一道现用模板工序，再经建批与差异同步
    用的同一模板复制原语复制进批次（冻结外协上下文与出生血缘一并写下）。返回这道批次工序的永久编号。"""
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
                     "VALUES ('EG2','P1',2,2,'separate',NULL,'S1')")
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id,"
                     "status) VALUES ('P1',2,'OT1','outsourced-op','external','S1',86400000000,'EG2','active')")
        template = WorkbenchBatchEntryRepository(conn).template_tables(["P1"])
        row = next(row for row in template["PartOperations"] if row["seq"] == 2)
        writer = TemplateLineageWriter(conn)
        prepared = writer.prepare_templates([row], facts=template,
                                            groups={group["group_id"]: group for group in template["ExternalGroups"]})
        op_id, = writer.copy_prepared_templates([TemplateCopyTarget("FREE-001", prepared)])["FREE-001"].values()
    return WorkbenchPlanIdentityRepository(conn).operation_refs_by_ids([op_id])[op_id]


def register_outsourcing(client, batch_id, operation_ref, key="batch-outsourcing-reg-01"):
    """经外协登记的预览与确认，在 ``batch_id`` 的这道外协工序上登记一次发出（供应商 S1）。"""
    now = datetime(2026, 10, 1, 12)
    with client.application.app_context():
        writer = WorkbenchOutsourcingCommandService(client.batch_conn, clock=lambda: now, actor_provider=lambda: "tester",
                                                    context_factory=issue_write_context)
        preview = writer.preview({
            "target": {"kind": "single", "batch_ref": ref_for(client, key=batch_id),
                       "supplier_ref": ref_for(client, "supplier", "S1"), "operation_refs": [operation_ref]},
            "sent": "2026-09-30T09:00:00", "planned": "2026-10-03T12:00:00",
            "confirmedState": "in_transit", "declared_operator": "发货员", "reason": "核对发货单"}, now=now)
        token = preview["write_context"]["write_token"]
        outcome = writer.execute(preview["input"], request_key=key,
                                 admit_context=lambda subject, action: admit_write_context(token, subject, action))
    assert outcome["result"] == "committed", outcome
