"""批次复制与按数量拆批：拆批预检的拒绝字段与带料拆批回执，复制预览与提交一致，复制与拆批对来源字段的拒绝、
冻结的外部上下文保留，以及生产列类型下原始日期端到端不变。"""

import logging
from datetime import date

from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    confirm,
    detail,
    list_data,
    post,
    preview,
    ref_for,
    state,
)
from tests.workbench.trial_support import settle_part_template

_batch_fixture = batch_database


def test_quantity_split_preview_rejection_points_at_the_split_field(batch_client):
    client = batch_client
    before = state(client)
    for value, path, message in (({"as_of_date": date.today().isoformat(), "quantity": 1.5}, "quantity", "请输入有效的正整数。"),
                                 ({"as_of_date": "2026-10-1"}, "as_of_date", "排产日期范围必须填完整日期。")):
        response = client.post(BASE + "/" + ref_for(client) + "/split-preview",
                               json={"input": value, "snapshot_ref": detail(client)["meta"]["snapshot_ref"]})
        error = assert_error(response, "invalid_input", 422)["error"]
        assert error["message"] == message and error["fields"] == [{"path": path, "message": message}]
    assert state(client) == before


def test_quantity_split_with_bound_material_returns_the_created_batch_reference(batch_client):
    from datetime import date

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    operation_ref = detail(client)['data']['operations'][0]['ref']
    response = post(client, 'materials_update', {'removed_keys': [], 'rows': [{
        'row_key': None, 'material_ref': ref_for(client, 'material', 'MAT1'), 'operation_ref': operation_ref,
        'required_quantity': 10, 'available_quantity': 4}]}, key='batch-split-bound-material-01')
    assert response.status_code == 200, response.get_json()
    context = detail(client)
    response = client.post(BASE + '/' + ref_for(client) + '/split-preview', json={
        'input': {'as_of_date': date.today().isoformat()}, 'snapshot_ref': context['meta']['snapshot_ref']})
    assert response.status_code == 200, response.get_json()
    preview = response.get_json()['data']
    assert preview['quantity'] == 2 and len(preview['materials']) == 1
    response = confirm(client, preview, path='/' + ref_for(client) + '/split-confirm', key='batch-split-bound-confirm-01')
    assert response.status_code == 200, response.get_json()
    outcome = response.get_json()['data']
    child_ref = outcome['child_ref']
    assert child_ref == ref_for(client, key='FREE-001-1')
    assert outcome['quantity'] == 2 and outcome['remaining_quantity'] == 3
    replayed = confirm(client, preview, path='/' + ref_for(client) + '/split-confirm', key='batch-split-bound-confirm-01')
    replayed_json = replayed.get_json()
    assert replayed.status_code == 200
    assert replayed_json["replayed"] is True
    assert replayed_json["data"] == outcome
    child, source = detail(client, child_ref)['data'], detail(client)['data']
    assert child['fields']['quantity'] == 2 and source['fields']['quantity'] == 3
    requirement = child['materials']['requirements'][0]
    assert (requirement['required_quantity'], requirement['available_quantity']) == (4, 4)
    assert requirement['operation_ref'] == child['operations'][0]['ref'] != operation_ref
    source_requirement = source['materials']['requirements'][0]
    assert (source_requirement['required_quantity'], source_requirement['available_quantity']) == (6, 0)


_COPY_BATCH_KEYS = ("business_code", "plan_code", "label", "status", "fields", "display_ready_status",
                    "relationships", "all_operations_complete", "issues", "plan_membership", "pinned", "pin_action")


def _comparable_operation(operation):
    """新工序在预览里还没有引用；其余字段连同执行情况都应与提交后的详情一致。"""
    execution = {key: value for key, value in operation["execution"].items() if key != "operation_ref"}
    return {**{key: value for key, value in operation.items() if key not in ("ref", "operation_ref")}, "execution": execution}


def _assert_copy_preview_matches_commit(after, committed):
    assert after["ref"] is None and set(after) - {"ref", "write_context", "operations"} == set(_COPY_BATCH_KEYS)
    assert {key: after[key] for key in _COPY_BATCH_KEYS} == {key: committed[key] for key in _COPY_BATCH_KEYS}
    assert all(op["ref"] is None and op["execution"]["operation_ref"] is None for op in after["operations"])
    assert all(op["execution"]["operation_ref"] == op["ref"] for op in committed["operations"])
    assert [_comparable_operation(op) for op in after["operations"]] == [
        _comparable_operation(op) for op in committed["operations"]
    ]


def test_copy_preview_after_matches_committed_detail_and_leaves_source_unchanged(batch_client):
    from datetime import date

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    source_ref = ref_for(client)
    operation_ref = detail(client, source_ref)["data"]["operations"][0]["ref"]
    mat_resp = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": ref_for(client, "material", "MAT1"), "operation_ref": operation_ref,
        "required_quantity": 10, "available_quantity": 4}]}, key="copy-parity-mat-01", ref=source_ref)
    assert mat_resp.status_code == 200, mat_resp.get_json()

    split_prev = client.post(BASE + "/" + source_ref + "/split-preview", json={
        "input": {"as_of_date": date.today().isoformat()},
        "snapshot_ref": detail(client, source_ref)["meta"]["snapshot_ref"],
    }).get_json()["data"]
    assert confirm(client, split_prev, path="/" + source_ref + "/split-confirm", key="copy-parity-split-01").status_code == 200

    source_row_key = detail(client, source_ref)["data"]["materials"]["requirements"][0]["row_key"]
    ready_resp = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": source_row_key, "material_ref": ref_for(client, "material", "MAT1"), "operation_ref": operation_ref,
        "required_quantity": 6, "available_quantity": 6}]}, key="copy-parity-mat-02", ref=source_ref)
    assert ready_resp.status_code == 200, ready_resp.get_json()
    assert post(client, "update", {"fields": {"due_date": "2026-10-15", "ready_date": "2026-10-05"}},
                key="copy-parity-upd-01", ref=source_ref).status_code == 200

    source_before = detail(client, source_ref)["data"]
    assert source_before["display_ready_status"] == "yes"
    assert [card["business_code"] for card in source_before["split_lineage"]["children"]] == ["FREE-001-1"]

    copy_prev = preview(client, "copy", [source_ref])
    after = copy_prev["rows"][0]["after"]
    assert after["display_ready_status"] == "no"
    assert after["relationships"]["material_requirement_count"] == 1

    confirmed = confirm(client, copy_prev, key="copy-parity-confirm-01")
    assert confirmed.status_code == 200, confirmed.get_json()
    created_ref = confirmed.get_json()["data"]["items"][0]["entity_ref"]
    committed = detail(client, created_ref)["data"]
    source_after = detail(client, source_ref)["data"]

    assert {k: v for k, v in source_after.items() if k != "write_context"} == {
        k: v for k, v in source_before.items() if k != "write_context"
    }
    _assert_copy_preview_matches_commit(after, committed)
    # 复制不带拆批关系：新批是没有分卡的主批。
    assert committed["split_lineage"] == {"tier": "main", "parent": None, "children": []}
    assert committed["operations"][0]["execution"]["target_quantity"] == committed["fields"]["quantity"] == 3


def test_copy_preview_projects_fresh_execution_for_external_piece_and_completed_operations(batch_client):
    from tests.workbench.batch_support import record_template_birth
    from tests.workbench.execution_ledger_support import LedgerCase
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    source_ref = ref_for(client)
    conn.execute("UPDATE BatchOperations SET source='external', machine_id=NULL, operator_id=NULL, supplier_id='S1', "
                 "ext_us=172800000000 WHERE batch_id='FREE-001'")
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
    conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='FREE-001'")
    for piece in ("1", "2"):
        insert_row(conn, "BatchOperations", dict(op_code="FREE-001_02_" + piece, batch_id="FREE-001", piece_id=piece, seq=2,
                                                 op_type_id="OT1", op_type_name="inspect", source="internal", machine_id="M1",
                                                 operator_id="O1", setup_us=0, unit_us=3600000000))
        record_template_birth(conn, "FREE-001_02_" + piece)
    conn.commit()
    # 第 1 件按正式计划报工完工：原批次这道工序在台账上真实完工，整批进入加工中。
    ledger = LedgerCase(conn)
    finished = conn.execute("SELECT id FROM BatchOperations WHERE op_code='FREE-001_02_1'").fetchone()[0]
    ledger.plan(8, [finished])
    ledger.command("create", ledger.task(8, finished), ledger.values(1))
    source_before = detail(client, source_ref)["data"]
    assert source_before["operations"][0]["external_group"]["business_code"] == "EG1"
    assert source_before["status"] == "processing"
    assert [(op["business_code"], op["execution_state"], op["completed"]) for op in source_before["operations"]] == [
        ("FREE-001_01", "unreported", False), ("FREE-001_02_1", "complete", True), ("FREE-001_02_2", "unreported", False)]

    copy_prev = preview(client, "copy", [source_ref])
    after = copy_prev["rows"][0]["after"]
    assert after["status"] == "pending"
    assert [(op["business_code"], op["execution_state"], op["completed"]) for op in after["operations"]] == [
        ("FREE-002_01", "unreported", False), ("FREE-002_02_1", "unreported", False),
        ("FREE-002_02_2", "unreported", False)]
    assert [(op["execution"]["target_basis"], op["execution"]["target_quantity"], op["execution"]["remaining_quantity"])
            for op in after["operations"]] == [("batch", 2, 2), ("piece", 1, 1), ("piece", 1, 1)]

    confirmed = confirm(client, copy_prev, key="copy-multi-op-confirm-01")
    assert confirmed.status_code == 200, confirmed.get_json()
    committed = detail(client, confirmed.get_json()["data"]["items"][0]["entity_ref"])["data"]
    _assert_copy_preview_matches_commit(after, committed)
    assert {k: v for k, v in detail(client, source_ref)["data"].items() if k != "write_context"} == {
        k: v for k, v in source_before.items() if k != "write_context"
    }


def test_copy_and_split_previews_reject_invalid_source_batch_fields(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    source_ref = ref_for(client)
    mat_resp = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": ref_for(client, "material", "MAT1"),
        "required_quantity": 10, "available_quantity": 4, "operation_ref": None}]}, key="preview-guard-mat-01", ref=source_ref)
    assert mat_resp.status_code == 200, mat_resp.get_json()

    baseline = dict(conn.execute(
        "SELECT due_date, part_name, ready_date FROM Batches WHERE batch_id='FREE-001'"
    ).fetchone())
    fix = "请先打开这个批次，把{label}核对改好后再{verb}。"
    for column, invalid_value, field, label, remedy in (
        ("due_date", "2026/10/01", "fields.due_date", "交期", fix),
        ("part_name", "", "part_name", "零件名称", "零件名称在批次里改不了，请联系维护人员核对这个批次的资料。"),
    ):
        conn.execute(
            "UPDATE Batches SET due_date=?, part_name=?, ready_date=? WHERE batch_id='FREE-001'",
            (baseline["due_date"], baseline["part_name"], baseline["ready_date"]),
        )
        conn.execute(f"UPDATE Batches SET {column}=? WHERE batch_id='FREE-001'", (invalid_value,))
        conn.commit()
        before = state(client)
        conflicts = [{"entity_ref": source_ref, "business_code": "FREE-001", "field": field}]

        # 同时复制一个资料正常的批次：报错只点名库里有坏值的那一个原批次。
        bulk_resp = client.post(BASE + "/bulk-preview", json={
            "scope": {},
            "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
            "input": {"action": "copy", "refs": [ref_for(client, key="B1"), source_ref], "patch": {}},
        })
        bulk_err = assert_error(bulk_resp, "constraint_conflict", 409)["error"]
        assert bulk_err["message"] == ("原批次“FREE-001”在系统里存的" + label + "不对，这次没有复制。"
                                       + remedy.format(label=label, verb="复制"))
        assert bulk_err["conflicts"] == conflicts and bulk_err["fields"] == []

        split_resp = client.post(BASE + "/" + source_ref + "/split-preview", json={
            "input": {"as_of_date": "2026-10-08"},
            "snapshot_ref": detail(client, source_ref)["meta"]["snapshot_ref"],
        })
        split_err = assert_error(split_resp, "constraint_conflict", 409)["error"]
        assert split_err["message"] == ("原批次“FREE-001”在系统里存的" + label + "不对，这次没有拆分。"
                                        + remedy.format(label=label, verb="拆分"))
        assert split_err["conflicts"] == conflicts
        assert state(client) == before

    conn.execute(
        "UPDATE Batches SET due_date=?, part_name=?, ready_date='2026-10-01 08:00:00' WHERE batch_id='FREE-001'",
        (baseline["due_date"], baseline["part_name"]),
    )
    conn.commit()
    before = state(client)
    split_resp = client.post(BASE + "/" + source_ref + "/split-preview", json={
        "input": {"as_of_date": "2026-10-08"},
        "snapshot_ref": detail(client, source_ref)["meta"]["snapshot_ref"],
    })
    split_err = assert_error(split_resp, "constraint_conflict", 409)["error"]
    assert split_err["message"] == "原批次“FREE-001”在系统里存的齐套日期不对，这次没有拆分。请先打开这个批次，把齐套日期核对改好后再拆分。"
    assert split_err["conflicts"] == [{"entity_ref": source_ref, "business_code": "FREE-001", "field": "fields.ready_date"}]
    assert state(client) == before


def test_copy_and_split_preserve_frozen_external_contexts(batch_client):
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.operations import WorkbenchBatchOperationService
    from core.services.workbench.batch.scope import BatchFactScope

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    # 含合并段（seq=1,2）与逐序外协（seq=3）的批次经复制与拆批后完整保留冻结外协上下文。
    conn.executescript(
        """
        INSERT INTO OpTypes(op_type_id, name, category) VALUES ('OT_EXT_CP', '热处理外协', 'external');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('S1', 'OT_EXT_CP');
        INSERT INTO Parts(part_no, part_name, route_parsed) VALUES ('P_EXT_CP', '外协复制件', 'yes');
        INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id)
        VALUES ('EG_CP', 'P_EXT_CP', 1, 2, 'merged', 302400000000, 'S1');
        INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, ext_group_id)
        VALUES
            ('P_EXT_CP', 1, 'OT_EXT_CP', '热处理外协', 'external', 'S1', 86400000000, 'EG_CP'),
            ('P_EXT_CP', 2, 'OT_EXT_CP', '热处理外协', 'external', 'S1', 86400000000, 'EG_CP'),
            ('P_EXT_CP', 3, 'OT_EXT_CP', '热处理外协', 'external', 'S1', 129600000000, NULL);
        INSERT INTO Batches(batch_id, part_no, part_name, quantity, ready_status)
        VALUES ('EXT-SRC', 'P_EXT_CP', '外协复制件', 10, 'no');
        """
    )
    settle_part_template(conn, "P_EXT_CP")
    conn.commit()
    ext_ref = ref_for(client, "batch", "EXT-SRC")
    grp_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_external_group' AND entity_key='EG_CP' AND active=1"
    ).fetchone()[0]
    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(
            BatchFacts(conn, material_day="2026-10-08"),
            command=True,
            mode="single_sync",
            target_ref=ext_ref,
        )
        WorkbenchBatchOperationService(conn).sync_normalized(scope, ext_ref, WorkbenchBatchOperationService.normalize_sync({}))

    ext_mat_resp = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": None,
                    "material_ref": ref_for(client, "material", "MAT1"),
                    "required_quantity": 10,
                    "available_quantity": 4,
                    "operation_ref": None,
                }
            ],
        },
        key="ext-copy-split-mat-001",
        ref=ext_ref,
    )
    assert ext_mat_resp.status_code == 200, ext_mat_resp.get_json()

    # 1) 批量复制保留冻结外协上下文（合并段 + 逐序段）。
    copy_prev_resp = client.post(
        BASE + "/bulk-preview",
        json={
            "scope": {},
            "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
            "input": {"action": "copy", "refs": [ext_ref], "patch": {}},
        },
    )
    assert copy_prev_resp.status_code == 200, copy_prev_resp.get_json()
    copy_prev = copy_prev_resp.get_json()["data"]
    copy_confirm = confirm(client, copy_prev, path="/bulk-confirm", key="ext-copy-confirm-001")
    assert copy_confirm.status_code == 200, copy_confirm.get_json()
    copied_code = copy_prev["rows"][0]["after"]["business_code"]

    # 2) 按可开工数量拆批同样保留冻结外协上下文。
    split_prev_resp = client.post(
        BASE + "/" + ext_ref + "/split-preview",
        json={
            "input": {"as_of_date": "2026-10-08"},
            "snapshot_ref": detail(client, ext_ref)["meta"]["snapshot_ref"],
        },
    )
    assert split_prev_resp.status_code == 200, split_prev_resp.get_json()
    split_prev = split_prev_resp.get_json()["data"]
    split_confirm = confirm(client, split_prev, path="/" + ext_ref + "/split-confirm", key="ext-split-confirm-001")
    assert split_confirm.status_code == 200, split_confirm.get_json()
    split_child_ref = split_confirm.get_json()["data"]["child_ref"]
    split_code = detail(client, split_child_ref)["data"]["business_code"]

    for derived_code in (copied_code, split_code):
        rows = conn.execute(
            "SELECT o.seq, c.group_id, c.group_ref, c.merge_mode, c.total_us, c.supplier_id, c.origin "
            "FROM BatchOperations o JOIN BatchExternalContexts c ON c.operation_id=o.id "
            "WHERE o.batch_id=? ORDER BY o.seq",
            (derived_code,),
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            (1, "EG_CP", grp_ref, "merged", 302_400_000_000, "S1", "instance_copy"),
            (2, "EG_CP", grp_ref, "merged", 302_400_000_000, "S1", "instance_copy"),
            (3, None, None, None, None, None, "instance_copy"),
        ]


def test_production_connection_keeps_batch_dates_as_stored_text_end_to_end(tmp_path):
    from core.infrastructure.database import ensure_schema, get_connection
    from tests.workbench.batch_support import create_batch_client

    db_path = str(tmp_path / "production_stored_text_batches.sqlite")
    ensure_schema(db_path, logging.getLogger(__name__))
    conn = get_connection(db_path)
    try:
        client = create_batch_client(conn)
        source_ref = ref_for(client)
        initial = post(
            client,
            "update",
            {"fields": {"due_date": "2026-10-15", "ready_date": "2026-10-05"}},
            key="prod-storedtext-init-0001",
            ref=source_ref,
        )
        assert initial.status_code == 200 and initial.get_json()["result"] == "committed", initial.get_json()
        stored = conn.execute("SELECT due_date, ready_date FROM Batches WHERE batch_id='FREE-001'").fetchone()
        assert (stored["due_date"], stored["ready_date"]) == ("2026-10-15", "2026-10-05")

        unchanged = post(
            client,
            "update",
            {"fields": {"due_date": "2026-10-15", "ready_date": "2026-10-05"}},
            key="prod-storedtext-noop-0001",
            ref=source_ref,
        )
        assert unchanged.status_code == 200 and unchanged.get_json()["result"] == "unchanged", unchanged.get_json()

        copy_prev = preview(client, "copy", [source_ref])
        assert copy_prev["rows"][0]["after"]["fields"]["due_date"] == "2026-10-15"
        copy_resp = confirm(client, copy_prev, key="prod-storedtext-copy-0001")
        assert copy_resp.status_code == 200, copy_resp.get_json()
        copied_ref = copy_resp.get_json()["data"]["items"][0]["entity_ref"]
        assert detail(client, copied_ref)["data"]["fields"]["due_date"] == "2026-10-15"

        conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
        conn.commit()
        operation_ref = detail(client, source_ref)["data"]["operations"][0]["ref"]
        mat_resp = post(
            client,
            "materials_update",
            {
                "removed_keys": [],
                "rows": [
                    {
                        "row_key": None,
                        "material_ref": ref_for(client, "material", "MAT1"),
                        "operation_ref": operation_ref,
                        "required_quantity": 10,
                        "available_quantity": 4,
                    }
                ],
            },
            key="prod-storedtext-mat-00001",
            ref=source_ref,
        )
        assert mat_resp.status_code == 200, mat_resp.get_json()
        split_ctx = detail(client, source_ref)
        split_prev_resp = client.post(
            BASE + "/" + source_ref + "/split-preview",
            json={"input": {"as_of_date": "2026-10-08"}, "snapshot_ref": split_ctx["meta"]["snapshot_ref"]},
        )
        assert split_prev_resp.status_code == 200, split_prev_resp.get_json()
        split_prev = split_prev_resp.get_json()["data"]
        split_confirm_resp = confirm(
            client, split_prev, path="/" + source_ref + "/split-confirm", key="prod-storedtext-split-001"
        )
        assert split_confirm_resp.status_code == 200, split_confirm_resp.get_json()
        split_child_ref = split_confirm_resp.get_json()["data"]["child_ref"]
        split_child = detail(client, split_child_ref)["data"]
        assert split_child["fields"]["due_date"] == "2026-10-15"
        assert split_child["fields"]["ready_date"] == "2026-10-08"

        conn.execute("UPDATE Batches SET due_date='bad-date' WHERE batch_id='FREE-001'")
        conn.commit()
        listed = list_data(client)
        listed_item = next(row for row in listed["data"]["entities"] if row["business_code"] == "FREE-001")
        assert listed_item["fields"]["due_date"] == "bad-date"
        assert {"code": "data_gap", "message": "交期原值不合法，请核对。"} in listed_item["issues"]
        det = detail(client, source_ref)["data"]
        assert det["fields"]["due_date"] == "bad-date"
        assert {"code": "data_gap", "message": "交期原值不合法，请核对。"} in det["issues"]
        dirty_copy = client.post(
            BASE + "/bulk-preview",
            json={
                "scope": {},
                "snapshot_ref": listed["meta"]["snapshot_ref"],
                "input": {"action": "copy", "refs": [source_ref], "patch": {}},
            },
        )
        dirty_err = assert_error(dirty_copy, "constraint_conflict", 409)["error"]
        assert dirty_err["conflicts"] == [
            {"entity_ref": source_ref, "business_code": "FREE-001", "field": "fields.due_date"}
        ]
    finally:
        conn.close()
