"""批次资源选择与工序：建批与逐道改工序的资源选项，按留存的技能、授权与供应商绑定判资格，
按模板同步工序的预览排序与确认。"""

import re
from datetime import datetime

from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    confirm,
    detail,
    post,
    ref_for,
)
from tests.workbench.test_batch_read_admission import traced_get
from tests.workbench.trial_support import settle_part_template

_batch_fixture = batch_database


def test_batch_creation_choices_read_only_base_catalogs(batch_client):
    from core.services.workbench.batch.queries import WorkbenchBatchQueryService

    client, conn = batch_client, batch_client.batch_conn
    changes = conn.total_changes
    response, reads = traced_get(client, BASE + "/choices", {})
    assert response.status_code == 200, response.get_json()
    # 建批目录只读零件、设备、人员、供应商、人机授权及其身份，不读工序能力、批次或来源修订。
    tables = {table for sql in reads for table in re.findall(r'\b(?:FROM|JOIN)\s+"?(\w+)"?', sql, re.IGNORECASE)}
    assert tables == {"Parts", "Machines", "Operators", "Suppliers", "OperatorMachine", "WorkbenchEntityRefs"}, reads
    result = response.get_json()
    choices = result["data"]
    assert set(choices) == {"parts", "machines", "operators", "suppliers", "authorizations"}
    assert choices["parts"] == [{"ref": ref_for(client, "part", "P1"), "business_code": "P1", "label": "part"}]
    assert next(row for row in choices["machines"] if row["business_code"] == "M1")["ref"] == ref_for(client, "machine", "M1")
    assert next(row for row in choices["operators"] if row["business_code"] == "O1")["ref"] == ref_for(client, "operator", "O1")
    assert next(row for row in choices["suppliers"] if row["business_code"] == "S1")["ref"] == ref_for(client, "supplier", "S1")
    assert choices["authorizations"] == [{"machine_ref": ref_for(client, "machine", "M1"), "operator_ref": ref_for(client, "operator", "O1")}]
    # 候选资源只供填表，不续读也不据此保存，所以不签读票。
    assert result["meta"]["snapshot_ref"] is None and result["meta"]["as_of"]
    assert conn.total_changes == changes
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    assert reader.choices_catalog() == choices
    assert conn.total_changes == changes


def test_operation_choices_admit_both_refs_and_issue_no_read_ticket(batch_client):
    client = batch_client
    batch_ref = ref_for(client)
    operation_ref = detail(client)["data"]["operations"][0]["ref"]
    # 带了参数就要同时给出合法的批次与工序编号；只给一半或给空串都在读库前拒绝（同一请求连接上零 SELECT）。
    for query in ({"operation_ref": ""}, {"batch_ref": batch_ref}, {"operation_ref": operation_ref},
                  {"batch_ref": batch_ref, "operation_ref": ""}, {"batch_ref": "", "operation_ref": operation_ref},
                  {"batch_ref": batch_ref, "operation_ref": "not-a-ref"}):
        rejected, reads = traced_get(client, BASE + "/choices", query)
        assert_error(rejected, "invalid_input", 400)
        assert reads == [], (query, reads)
    # 正对照：两个编号都合法时，同一探针记下这次请求的读库。
    response, reads = traced_get(client, BASE + "/choices", {"batch_ref": batch_ref, "operation_ref": operation_ref})
    assert response.status_code == 200, response.get_json()
    assert reads
    data = response.get_json()["data"]
    assert set(data) == {"parts", "machines", "operators", "suppliers", "authorizations"}
    assert response.get_json()["meta"]["snapshot_ref"] is None


def test_batch_qualification_uses_captured_skills_authorizations_and_supplier_bindings(batch_client, monkeypatch):
    from data.repositories.operator_qualification_repo import OperatorQualificationRepository

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='OT1'")
    conn.execute("UPDATE BatchOperations SET machine_id='M1',operator_id='O1' WHERE batch_id='FREE-001'")
    conn.commit()

    def reread(*_args, **_kwargs):
        raise AssertionError('Resource qualification facts were already captured.')

    monkeypatch.setattr(OperatorQualificationRepository, 'read_skill_facts', reread)
    entity = detail(client)['data']
    operation_ref = entity['operations'][0]['ref']
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert next(row for row in choices['operators'] if row['business_code'] == 'O1')['eligible']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'unit_hours': 1}}, key='captured-skills-update-001')
    assert response.status_code == 200, response.get_json()
    # An undeclared legacy profile with no explicit skills keeps the original authorization policy.
    conn.execute("DELETE FROM OperatorSkill WHERE operator_id='O1'")
    conn.commit()
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert next(row for row in choices['operators'] if row['business_code'] == 'O1')['eligible']
    conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O1',1)")
    conn.commit()
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert not next(row for row in choices['operators'] if row['business_code'] == 'O1')['eligible']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'unit_hours': 2}}, key='captured-skills-update-002')
    assert response.status_code >= 400 and '资格' in response.get_json()['error']['message']
    conn.execute("DELETE FROM WorkbenchOperatorProfiles WHERE operator_id='O1'")
    conn.execute("DELETE FROM OperatorMachine WHERE operator_id='O1'")
    conn.commit()
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    # 候选资格只看人员自身；人机配对由前端按草稿判断、由提交校验兜住。
    assert next(row for row in choices['operators'] if row['business_code'] == 'O1')['eligible']
    assert {'machine_ref': ref_for(client, 'machine', 'M1'), 'operator_ref': ref_for(client, 'operator', 'O1')} not in choices['authorizations']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'unit_hours': 3}}, key='captured-skills-update-003')
    assert response.status_code >= 400 and '未被配置为可操作设备' in response.get_json()['error']['message']
    conn.execute("UPDATE BatchOperations SET source='external',machine_id=NULL,operator_id=NULL,supplier_id='S1',ext_us=86400000000 WHERE batch_id='FREE-001'")
    free_op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]
    tpl_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key='21' AND active=1").fetchone()[0]
    grp_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_external_group' AND entity_key='EG1' AND active=1").fetchone()[0]
    conn.execute(
        "INSERT OR REPLACE INTO BatchExternalContexts(operation_id,part_no,sequence,template_operation_id,template_status,"
        "group_id,start_sequence,end_sequence,merge_mode,total_us,supplier_id,group_ref,"
        "template_operation_ref,origin,captured_at) "
        "VALUES (?,'P1',1,21,'active','EG1',1,1,'separate',108000000000,'S1',?,?,'template_copy','2026-10-01 00:00:00')",
        (free_op_id, grp_ref, tpl_ref),
    )
    conn.commit()
    # 供应商能力只认 WorkbenchSupplierOpTypes。
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert not next(row for row in choices['suppliers'] if row['business_code'] == 'S1')['eligible']
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','OT1')")
    conn.commit()
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert next(row for row in choices['suppliers'] if row['business_code'] == 'S1')['eligible']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'external_days': 3}}, key='captured-supplier-update-001')
    assert response.status_code == 200, response.get_json()
    # 批次工序的本序周期与工艺、供应商同一值域：(0, 36500] 天，100 年本身收，再多半天、零、负数都拒；是否、文本不是数字。
    cycle_range = '外协周期必须大于 0 天且不超过 36500 天（100 年）。'
    refusals = ((0, cycle_range), (-1, cycle_range), (36500.5, cycle_range),
                (True, '外协周期必须填数字。'), ('3', '外协周期必须填数字。'))
    for index, (value, message) in enumerate(refusals):
        refused = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'external_days': value}},
                       key='captured-supplier-update-cycle-' + str(index))
        assert refused.status_code == 422, refused.get_json()
        assert refused.get_json()['error']['message'] == message
    century = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'external_days': 36500}},
                   key='captured-supplier-update-cycle-century')
    assert century.status_code == 200, century.get_json()
    assert conn.execute("SELECT ext_us FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0] == 36500 * 86_400_000_000
    restored = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'external_days': 3}},
                    key='captured-supplier-update-cycle-restored')
    assert restored.status_code == 200, restored.get_json()
    # 通过合法的合并外协组工艺模板同步，验证合并外协组下等值保存归为 unchanged 且禁止逐道改周期。
    conn.execute("UPDATE Suppliers SET status='active' WHERE supplier_id='S1'")
    conn.execute(
        "UPDATE PartOperations SET source='external', supplier_id='S1', ext_us=NULL, ext_group_id='EG1' "
        "WHERE part_no='P1' AND seq=1"
    )
    conn.execute(
        "UPDATE ExternalGroups SET part_no='P1', start_seq=1, end_seq=1, merge_mode='merged', "
        "total_us=345600000000, supplier_id='S1' WHERE group_id='EG1'"
    )
    settle_part_template(conn)
    conn.commit()
    sync_ctx = detail(client)
    # 这道工序逐道改过、工艺也改了，同步时待人选：选用新工艺，按合并外协组模板替换。
    sync_preview = client.post(
        BASE + '/' + ref_for(client) + '/sync-preview',
        json={'input': {'choices': {operation_ref: 'use_template'}}, 'snapshot_ref': sync_ctx['meta']['snapshot_ref']},
    )
    assert sync_preview.status_code == 200, sync_preview.get_json()
    sync_confirm = confirm(
        client,
        sync_preview.get_json()['data'],
        path='/' + ref_for(client) + '/sync-confirm',
        key='captured-supplier-sync-merged-001',
    )
    assert sync_confirm.status_code == 200, sync_confirm.get_json()
    merged_op_ref = detail(client)['data']['operations'][0]['ref']
    unchanged = post(
        client,
        'operation_update',
        {'operation_ref': merged_op_ref, 'fields': {'supplier_ref': ref_for(client, 'supplier', 'S1')}},
        key='captured-supplier-update-merged-unchanged',
    )
    assert unchanged.status_code == 200 and unchanged.get_json()['result'] == 'unchanged'
    rejected = assert_error(
        post(
            client,
            'operation_update',
            {'operation_ref': merged_op_ref, 'fields': {'external_days': 5}},
            key='captured-supplier-update-merged-days',
        ),
        'constraint_conflict',
    )
    assert '合并外协组不能逐道改周期' in rejected['error']['message']


def test_choices_offer_a_new_authorized_pair_that_operation_update_commits(batch_client):
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE BatchOperations SET machine_id='M1',operator_id='O1' WHERE batch_id='FREE-001'")
    insert_row(conn, 'Machines', dict(machine_id='M2', name='second-lathe', status='active'))
    insert_row(conn, 'MachineOpTypes', dict(machine_id='M2', op_type_id='OT1'))
    insert_row(conn, 'Operators', dict(operator_id='O2', name='second-operator', status='active'))
    insert_row(conn, 'OperatorMachine', dict(operator_id='O2', machine_id='M2'))
    insert_row(conn, 'OperatorSkill', dict(operator_id='O2', op_type_id='OT1'))
    conn.commit()
    operation_ref = detail(client)['data']['operations'][0]['ref']
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert next(row for row in choices['machines'] if row['business_code'] == 'M2')['eligible']
    assert next(row for row in choices['operators'] if row['business_code'] == 'O2')['eligible']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {
        'machine_ref': ref_for(client, 'machine', 'M2'), 'operator_ref': ref_for(client, 'operator', 'O2')}}, key='new-authorized-pair-001')
    assert response.status_code == 200 and response.get_json()['result'] == 'committed', response.get_json()
    rejected = post(
        client,
        'operation_update',
        {'operation_ref': operation_ref, 'fields': {'supplier_ref': ref_for(client, 'supplier', 'S1')}},
        key='internal-supplier-rejected-001',
    )
    assert_error(rejected, 'invalid_input', 422)
    assert conn.execute("SELECT supplier_id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0] is None


def test_sync_confirm_applies_templates_without_rebuilding_preview(batch_client, monkeypatch):
    from core.services.workbench.batch import operations

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE PartOperations SET source='internal',supplier_id=NULL,ext_group_id=NULL,setup_us=0,unit_us=3600000000 WHERE part_no='P1'")
    settle_part_template(conn)
    conn.commit()
    context = detail(client)
    response = client.post(BASE + '/' + ref_for(client) + '/sync-preview', json={'input': {}, 'snapshot_ref': context['meta']['snapshot_ref']})
    assert response.status_code == 200, response.get_json()
    document = response.get_json()['data']

    def preview_projection(*_args, **_kwargs):
        raise AssertionError('Confirm must apply the prepared change without producing display rows.')

    monkeypatch.setattr(operations, 'BatchProjection', preview_projection)
    response = confirm(client, document, path='/' + ref_for(client) + '/sync-confirm', key='batch-sync-without-preview-01')
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['data']['operation_count'] == 1


def test_sync_preview_orders_sequences_and_external_groups_by_int_value(batch_client):
    """模板同步预检全程按 int 工序号排序：逐道对照、外协段成员与外协段列表都按数值升序（字典序是
    "10" < "100" < "2" < "20"），确认后批次工序的工序号与预检一致。"""
    client, conn = batch_client, batch_client.batch_conn
    conn.executescript("""
        UPDATE OpTypes SET category='both' WHERE op_type_id='OT1';
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','OT1');
        INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) VALUES ('P-INT','整数工序号','int-route','no');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) VALUES
            ('EG-HI','P-INT',100,100,'separate',NULL,'S1'),('EG-LO','P-INT',20,99,'merged',518400000000,'S1');
        INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id,
            setup_us,unit_us) VALUES
            ('P-INT',100,'OT1','ext-high','external','S1',259200000000,'EG-HI',0,0),
            ('P-INT',28,'OT1','ext-step','external','S1',NULL,'EG-LO',0,0),
            ('P-INT',20,'OT1','ext-step','external','S1',NULL,'EG-LO',0,0),
            ('P-INT',10,'OT1','milling','internal',NULL,NULL,NULL,1800000000,3600000000),
            ('P-INT',2,'OT1','turning','internal',NULL,NULL,NULL,0,3600000000);
    """)
    response = post(client, "create", {"business_code": "INT-001", "part_ref": ref_for(client, "part", "P-INT"), "fields": {
        "quantity": 3, "due_date": "2026-10-20", "priority": "normal", "ready_status": "yes", "ready_date": None,
        "remark": None}}, key="sync-int-order-create-01")
    assert response.get_json()["result"] == "committed", response.get_json()
    settle_part_template(conn, "P-INT")
    batch_ref = ref_for(client, key="INT-001")
    expected_seqs = [2, 10, 20, 28, 100]
    expected_groups = [
        {"start_sequence": 20, "end_sequence": 99, "merge_mode": "merged", "total_days": 6.0, "member_sequences": [20, 28],
         "pending_sequences": []},
        {"start_sequence": 100, "end_sequence": 100, "merge_mode": "separate", "total_days": None,
         "member_sequences": [100], "pending_sequences": []},
    ]

    def sync_preview():
        response = client.post(BASE + "/" + batch_ref + "/sync-preview",
                               json={"input": {}, "snapshot_ref": detail(client, batch_ref)["meta"]["snapshot_ref"]})
        assert response.status_code == 200, response.get_json()
        return response.get_json()["data"]

    added = sync_preview()
    assert [(row["sequence"], row["outcome"]) for row in added["changes"]] == [(seq, "add") for seq in expected_seqs]
    assert all(type(row["sequence"]) is int for row in added["changes"])
    assert [row["sequence"] for row in added["material_targets"]] == expected_seqs
    assert added["external_groups"] == {"before": [], "after": expected_groups}
    confirmed = confirm(client, added, path="/" + batch_ref + "/sync-confirm", key="sync-int-order-confirm-001")
    assert confirmed.status_code == 200, confirmed.get_json()
    assert [op["sequence"] for op in detail(client, batch_ref)["data"]["operations"]] == expected_seqs
    kept = sync_preview()
    assert [(row["sequence"], row["outcome"]) for row in kept["changes"]] == [(seq, "keep") for seq in expected_seqs]
    assert kept["external_groups"] == {"before": expected_groups, "after": expected_groups}


def test_merged_external_group_template_sync_repreview_reports_unchanged(batch_client):
    """合并外协工序模板同步后立即重预检，两道都是保留（不因遗留逐序外协周期误报变更）。"""
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE OpTypes SET category='external' WHERE op_type_id='OT1'")
    conn.execute("UPDATE Suppliers SET status='active' WHERE supplier_id='S1'")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('S1', 'OT1')")
    conn.execute(
        "UPDATE PartOperations SET source='external', supplier_id='S1', ext_us=86400000000, ext_group_id='EG1' "
        "WHERE part_no='P1' AND seq=1"
    )
    insert_row(
        conn,
        "PartOperations",
        dict(
            part_no="P1",
            seq=2,
            op_type_id="OT1",
            op_type_name="turning",
            source="external",
            supplier_id="S1",
            ext_us=86400000000,
            ext_group_id="EG1",
            status="active",
        ),
    )
    conn.execute(
        "UPDATE ExternalGroups SET part_no='P1', start_seq=1, end_seq=2, merge_mode='merged', "
        "total_us=388800000000, supplier_id='S1' WHERE group_id='EG1'"
    )
    settle_part_template(conn)
    conn.commit()

    batch_ref = ref_for(client)
    first_ctx = detail(client)
    first_preview = client.post(
        BASE + "/" + batch_ref + "/sync-preview",
        json={"input": {}, "snapshot_ref": first_ctx["meta"]["snapshot_ref"]},
    )
    assert first_preview.status_code == 200, first_preview.get_json()
    confirmed = confirm(
        client,
        first_preview.get_json()["data"],
        path="/" + batch_ref + "/sync-confirm",
        key="merged-ext-sync-repreview-001",
    )
    assert confirmed.status_code == 200, confirmed.get_json()

    second_ctx = detail(client)
    repreview = client.post(
        BASE + "/" + batch_ref + "/sync-preview",
        json={"input": {}, "snapshot_ref": second_ctx["meta"]["snapshot_ref"]},
    )
    assert repreview.status_code == 200, repreview.get_json()
    data = repreview.get_json()["data"]
    assert data["choice_counts"] == {"total": 0, "pending": 0}, data
    assert data["disposition_counts"] == {"kept": 2, "replaced": 0, "added": 0, "removed": 0}, data
    assert [row["after"]["external_days"] for row in data["changes"]] == [None, None]
    assert [row["after"]["external_group"]["total_days"] for row in data["changes"]] == [4.5, 4.5]
