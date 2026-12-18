"""工艺列表批量改派供应商：预检与确认、独立写票、合并段全承接规则、结算器联动与批次冻结隔离。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.services.process.workflow_settlement import settle_part_workflows
from tests.workbench.process_collection_api_support import (
    collection_api_fixture,
    enforce_readonly,
    rejected,
    success,
)
from tests.workbench.test_process_file_closure_binding import update_resource

_fixture = collection_api_fixture

FROZEN_ROW_KEYS = {
    "row",
    "entity_ref",
    "business_code",
    "label",
    "scope_kind",
    "sequence",
    "start_sequence",
    "end_sequence",
    "op_type_label",
    "kept_days",
    "new_supplier_default_days",
    "result",
    "reason",
}


def _entity_ref(api, kind: str, code: str) -> str:
    with api.database() as conn:
        row = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1",
            (kind, code),
        ).fetchone()
    assert row is not None, (kind, code)
    return row[0]


def _seed_reassign_catalog(api) -> dict:
    """构造批量改派共用的工种与供应商目录：
    - EX-HEAT（热处理）、EX-COAT（表面处理）、EX-GRIND（外圆磨）均为外协工种
    - SUP-OLD：原供应商，承接全部 3 种外协工种，默认周期 5 天
    - SUP-NEW：可用新供应商，仅承接 EX-HEAT 与 EX-COAT（不承接 EX-GRIND），默认周期 2.5 天
    - SUP-OTHER：第三家可用供应商，承接 EX-HEAT，默认周期 4 天
    - SUP-OFF：已停用供应商（status='inactive'）
    - SUP-PENDING：经供应商状态写口置为待复核的供应商（存成停用加待复核原因）
    """
    with api.database() as conn:
        conn.executemany(
            "INSERT INTO OpTypes(op_type_id, name, category) VALUES (?, ?, 'external')",
            [
                ("EX-HEAT", "渗碳热处理"),
                ("EX-COAT", "发黑处理"),
                ("EX-GRIND", "外圆精磨"),
            ],
        )
        conn.executemany(
            "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status) VALUES (?, ?, ?, ?)",
            [
                ("SUP-OLD", "旧外协厂", 432000000000, "active"),
                ("SUP-NEW", "新外协厂", 216000000000, "active"),
                ("SUP-OTHER", "他家外协厂", 345600000000, "active"),
                ("SUP-OFF", "停用外协厂", 259200000000, "inactive"),
                ("SUP-PENDING", "待复核外协厂", 259200000000, "active"),
            ],
        )
        conn.executemany(
            "INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES (?, ?)",
            [
                ("SUP-OLD", "EX-HEAT"),
                ("SUP-OLD", "EX-COAT"),
                ("SUP-OLD", "EX-GRIND"),
                ("SUP-NEW", "EX-HEAT"),
                ("SUP-NEW", "EX-COAT"),
                ("SUP-OTHER", "EX-HEAT"),
                ("SUP-OFF", "EX-HEAT"),
                ("SUP-PENDING", "EX-HEAT"),
            ],
        )
        conn.commit()
    update_resource(api, "supplier", "SUP-PENDING", {"fields": {"status": "pending_review"}})
    return {
        code: _entity_ref(api, "supplier", code)
        for code in ("SUP-OLD", "SUP-NEW", "SUP-OTHER", "SUP-OFF", "SUP-PENDING")
    }


def _preview_body(api, refs, from_ref, to_ref, scope=None, size=20):
    base = api.bound(refs, scope, size)
    base["from_supplier_ref"] = from_ref
    base["to_supplier_ref"] = to_ref
    return base


def _confirm_body(preview_data, request_key=None):
    return {
        "request_key": request_key or ("reassign-" + uuid.uuid4().hex),
        "write_token": preview_data["write_context"]["write_token"],
        "input": {"preview_ref": preview_data["preview_ref"]},
    }


def test_reassign_supplier_validation_readonly_and_isolated_ticket(collection_api, monkeypatch):
    api = collection_api
    sups = _seed_reassign_catalog(api)
    part_ref = api.ref(code="PROC-001")

    # 1) 缺键/多余键 → 400
    bad_shape = api.send("reassign-supplier-preview", {"refs": [part_ref], "scope": {}, "snapshot_ref": "x"})
    rejected(bad_shape, "invalid_input", 400)

    # 2) 空 snapshot_ref → 409 snapshot_stale
    rejected(
        api.send(
            "reassign-supplier-preview",
            {
                "refs": [part_ref],
                "from_supplier_ref": sups["SUP-OLD"],
                "to_supplier_ref": sups["SUP-NEW"],
                "scope": {},
                "snapshot_ref": "",
            },
        ),
        "snapshot_stale",
        409,
    )

    # 3) 相同供应商 / 空 refs → 422
    rejected(
        api.send("reassign-supplier-preview", _preview_body(api, [part_ref], sups["SUP-OLD"], sups["SUP-OLD"])),
        "invalid_input",
        422,
    )
    rejected(
        api.send("reassign-supplier-preview", _preview_body(api, [], sups["SUP-OLD"], sups["SUP-NEW"])),
        "invalid_input",
        422,
    )

    # 4) 不存在的供应商 → 404
    rejected(
        api.send("reassign-supplier-preview", _preview_body(api, [part_ref], "f" * 48, sups["SUP-NEW"])),
        "entity_not_found",
        404,
    )
    rejected(
        api.send("reassign-supplier-preview", _preview_body(api, [part_ref], sups["SUP-OLD"], "e" * 48)),
        "entity_not_found",
        404,
    )

    # 5) 新供应商停用或待复核 → 409 constraint_conflict
    for bad_to in (sups["SUP-OFF"], sups["SUP-PENDING"]):
        rejected(
            api.send("reassign-supplier-preview", _preview_body(api, [part_ref], sups["SUP-OLD"], bad_to)),
            "constraint_conflict",
            409,
        )

    # 6) 预检严格只读，且写票与批量删除票完全隔离
    before = api.snapshot()
    with monkeypatch.context() as patch:
        seen = enforce_readonly(patch)
        prev_resp = success(
            api.send("reassign-supplier-preview", _preview_body(api, [part_ref], sups["SUP-OLD"], sups["SUP-NEW"]))
        )
    assert seen and api.snapshot() == before
    preview = prev_resp["data"]
    assert preview["operation"] == "part.bulk_reassign_supplier"
    assert preview["write_context"]["capabilities"] == {"process_bulk.reassign_supplier": True}

    # 拿删除票去提交改派 → 拒绝；拿改派票去提交删除 → 拒绝
    delete_cmd = api.delete_body([api.ref(code="PROC-002")])
    rejected(api.send("reassign-supplier-confirm", delete_cmd), "stale_write", 409)
    rejected(api.send("bulk-confirm", _confirm_body(preview)), "stale_write", 409)


def test_reassign_single_operations_keeps_days_settles_stamps_and_leaves_batches_frozen(collection_api):
    api = collection_api
    sups = _seed_reassign_catalog(api)

    with api.database() as conn:
        # 停用 SUP-OLD，使挂 SUP-OLD 的零件失去归属章与工时章
        conn.execute("UPDATE Suppliers SET status='inactive' WHERE supplier_id='SUP-OLD'")
        conn.execute(
            "INSERT INTO WorkbenchSupplierProfiles(supplier_id, inactive_reason) VALUES ('SUP-OLD', 'disabled')"
        )
        conn.execute("INSERT INTO Parts(part_no, part_name, route_raw, route_parsed) VALUES ('RS-OP-1', '单序件', '10车削 20渗碳热处理', 'yes')")
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us, status) "
            "VALUES ('RS-OP-1', 10, 'PROC-IN', '车削', 'internal', 1800000000, 900000000, 'active')"
        )
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, status) "
            "VALUES ('RS-OP-1', 20, 'EX-HEAT', '渗碳热处理', 'external', 'SUP-OLD', 388800000000, 'active')"
        )
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, status) "
            "VALUES ('RS-OP-1', 30, 'EX-HEAT', '渗碳热处理', 'external', 'SUP-OTHER', 259200000000, 'active')"
        )
        # 历史已删外协工序不应被改派
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, status) "
            "VALUES ('RS-OP-1', 40, 'EX-HEAT', '渗碳热处理', 'external', 'SUP-OLD', 604800000000, 'deleted')"
        )
        # 一条归属 separate 外协组的外协工序也应按逐序改派
        conn.execute(
            "INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id) "
            "VALUES ('SEP-G1', 'RS-OP-1', 50, 50, 'separate', NULL, NULL)"
        )
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, ext_group_id, status) "
            "VALUES ('RS-OP-1', 50, 'EX-COAT', '发黑处理', 'external', 'SUP-OLD', 561600000000, 'SEP-G1', 'active')"
        )
        # 已有批次及其冻结外协上下文
        conn.execute("INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date) VALUES ('B-RS-1', 'RS-OP-1', '单序件', 10, '2026-12-01')")
        cur = conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, supplier_id, ext_us) "
            "VALUES ('B-RS-1-20', 'B-RS-1', 20, 'EX-HEAT', '渗碳热处理', 'external', 'SUP-OLD', 388800000000)"
        )
        batch_op_id = cur.lastrowid
        conn.execute(
            "INSERT INTO BatchExternalContexts(operation_id, part_no, sequence, template_operation_id, template_status, "
            "template_operation_ref, origin, captured_at) VALUES (?, 'RS-OP-1', 20, 1, 'active', ?, 'template_copy', '2026-09-09T08:00:00')",
            (batch_op_id, "a" * 48),
        )
        conn.commit()
        with TransactionManager(conn).transaction(begin_immediate=True):
            settled_before = settle_part_workflows(conn, ["RS-OP-1"], now=datetime(2026, 9, 9, 8, 0, 0))
        assert settled_before["RS-OP-1"].stamps["route_confirmed_at"] is not None
        assert settled_before["RS-OP-1"].stamps["source_confirmed_at"] is None
        assert settled_before["RS-OP-1"].stamps["hours_confirmed_at"] is None

    part_ref = api.ref(code="RS-OP-1")
    before_batches = api.snapshot()[1]["Batches"]
    before_batch_ops = api.snapshot()[1]["BatchOperations"]
    before_batch_ctx = api.snapshot()[1]["BatchExternalContexts"]

    preview = success(
        api.send("reassign-supplier-preview", _preview_body(api, [part_ref], sups["SUP-OLD"], sups["SUP-NEW"]))
    )["data"]
    assert preview["can_confirm"] is True
    assert preview["summary"] == {"new": 0, "update": 2, "unchanged": 0, "delete": 0, "rejected": 0}
    assert len(preview["rows"]) == 2
    for row in preview["rows"]:
        assert set(row.keys()) == FROZEN_ROW_KEYS
    row20, row50 = preview["rows"]
    assert row20 == {
        "row": 1,
        "entity_ref": part_ref,
        "business_code": "RS-OP-1",
        "label": "单序件",
        "scope_kind": "operation",
        "sequence": 20,
        "start_sequence": None,
        "end_sequence": None,
        "op_type_label": "渗碳热处理",
        "kept_days": 4.5,
        "new_supplier_default_days": 2.5,
        "result": "update",
        "reason": None,
    }
    assert row50["sequence"] == 50 and row50["kept_days"] == 6.5 and row50["new_supplier_default_days"] == 2.5

    cmd = _confirm_body(preview)
    confirmed = success(api.send("reassign-supplier-confirm", cmd))
    assert confirmed["result"] == "committed"
    # 回执只带预检摘要计数与实际改派的零件数、工序数，不带逐工序明细
    assert confirmed["data"] == {
        "summary": {"new": 0, "update": 2, "unchanged": 0, "delete": 0, "rejected": 0},
        "updated_part_count": 1,
        "updated_operation_count": 2,
    }

    # 首发响应、持久回执与同 request_key 重放三者一致
    (stored,) = api.rows("WorkbenchCommandReceipts", "request_key=?", (cmd["request_key"],))
    assert json.loads(stored["outcome_json"]) == {key: confirmed[key] for key in ("result", "data", "warnings")}
    assert success(api.send("reassign-supplier-confirm", cmd)) == dict(confirmed, replayed=True)

    # 验证库内结果：仅活跃匹配序改派、周期原值保持、结算器自动重盖三章、已删与他商不动、批次冻结不动
    with api.database() as conn:
        ops = {
            row["seq"]: dict(row)
            for row in conn.execute("SELECT * FROM PartOperations WHERE part_no='RS-OP-1'")
        }
        part = dict(conn.execute("SELECT * FROM Parts WHERE part_no='RS-OP-1'").fetchone())
        sep_group = dict(conn.execute("SELECT * FROM ExternalGroups WHERE group_id='SEP-G1'").fetchone())
    assert ops[20]["supplier_id"] == "SUP-NEW" and ops[20]["ext_us"] == 388800000000
    assert ops[50]["supplier_id"] == "SUP-NEW" and ops[50]["ext_us"] == 561600000000
    assert ops[30]["supplier_id"] == "SUP-OTHER" and ops[30]["ext_us"] == 259200000000
    assert ops[40]["supplier_id"] == "SUP-OLD" and ops[40]["status"] == "deleted"
    assert sep_group["supplier_id"] is None and sep_group["merge_mode"] == "separate"
    assert part["route_confirmed_at"] == settled_before["RS-OP-1"].stamps["route_confirmed_at"]
    assert part["source_confirmed_at"] is not None
    assert part["hours_confirmed_at"] is not None
    assert ops[20]["source_confirmed_at"] is not None and ops[20]["hours_confirmed_at"] is not None
    assert ops[50]["source_confirmed_at"] is not None and ops[50]["hours_confirmed_at"] is not None
    assert api.snapshot()[1]["Batches"] == before_batches
    assert api.snapshot()[1]["BatchOperations"] == before_batch_ops
    assert api.snapshot()[1]["BatchExternalContexts"] == before_batch_ctx


def test_reassign_merged_groups_all_capable_vs_partial_incapable_and_mixed_skips(collection_api):
    api = collection_api
    sups = _seed_reassign_catalog(api)

    with api.database() as conn:
        # 零件 A：20 热处理、25 外圆精磨、30 表面处理原同属合并段 G-SEED
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed) "
            "VALUES ('RS-MG-OK', '整段可改派', '20渗碳热处理25外圆精磨30发黑处理', 'yes')"
        )
        conn.execute(
            "INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id) "
            "VALUES ('G-SEED', 'RS-MG-OK', 20, 30, 'merged', 518400000000, 'SUP-OLD')"
        )
        conn.executemany(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_group_id, status) "
            "VALUES ('RS-MG-OK', ?, ?, ?, 'external', 'SUP-OLD', 'G-SEED', 'active')",
            [
                (20, "EX-HEAT", "渗碳热处理"),
                (25, "EX-GRIND", "外圆精磨"),
                (30, "EX-COAT", "发黑处理"),
            ],
        )
        # 零件 B：合并段 G-BLOCK（10 渗碳热处理 + 20 外圆精磨，新供应商不承接外圆精磨 → 整段跳过）+ 逐序 30 外圆精磨（不承接 → 跳过）
        conn.execute("INSERT INTO Parts(part_no, part_name, route_parsed) VALUES ('RS-MG-SKIP', '整段受阻件', 'yes')")
        conn.execute(
            "INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id) "
            "VALUES ('G-BLOCK', 'RS-MG-SKIP', 10, 20, 'merged', 691200000000, 'SUP-OLD')"
        )
        conn.executemany(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, ext_group_id, status) "
            "VALUES ('RS-MG-SKIP', ?, ?, ?, 'external', 'SUP-OLD', ?, ?, 'active')",
            [
                (10, "EX-HEAT", "渗碳热处理", None, "G-BLOCK"),
                (20, "EX-GRIND", "外圆精磨", None, "G-BLOCK"),
                (30, "EX-GRIND", "外圆精磨", 172800000000, None),
            ],
        )
        conn.commit()
        with TransactionManager(conn).transaction(begin_immediate=True):
            settle_part_workflows(conn, ["RS-MG-OK", "RS-MG-SKIP"], now=datetime(2026, 9, 9, 9, 0, 0))

    # 路线删去 25 序：G-SEED 整段解除，25 序脱段后软删成为历史工序；再把 20、30 两序重新合成整段 G-OK（全承接）
    seed_ref = api.detail("RS-MG-OK")["data"]["external_groups"][0]["ref"]
    api.confirm(
        "route_confirm",
        {"route": {"mode": "text", "route_raw": "20渗碳热处理30发黑处理"}, "discard_group_refs": [seed_ref]},
        "RS-MG-OK",
    )
    active_refs = [row["ref"] for row in api.detail("RS-MG-OK")["data"]["operations"] if row["status"] == "active"]
    api.confirm(
        "groups_confirm",
        {
            "groups": [{"ref": None, "operation_refs": active_refs, "supplier_ref": sups["SUP-OLD"], "total_days": 6.0}],
            "discard_group_refs": [],
        },
        "RS-MG-OK",
    )
    (history,) = api.rows("PartOperations", "part_no='RS-MG-OK' AND status='deleted'")
    assert (history["seq"], history["ext_group_id"], history["supplier_id"]) == (25, None, "SUP-OLD")
    (part_ok_before,) = api.rows("Parts", "part_no='RS-MG-OK'")
    assert part_ok_before["hours_confirmed_at"] is not None

    ref_ok = api.ref(code="RS-MG-OK")
    ref_skip = api.ref(code="RS-MG-SKIP")

    preview = success(
        api.send("reassign-supplier-preview", _preview_body(api, [ref_ok, ref_skip], sups["SUP-OLD"], sups["SUP-NEW"]))
    )["data"]
    assert preview["can_confirm"] is True
    assert preview["summary"] == {"new": 0, "update": 1, "unchanged": 2, "delete": 0, "rejected": 0}
    row_ok, row_mg_skip, row_op_skip = preview["rows"]
    assert row_ok == {
        "row": 1,
        "entity_ref": ref_ok,
        "business_code": "RS-MG-OK",
        "label": "整段可改派",
        "scope_kind": "merged_group",
        "sequence": None,
        "start_sequence": 20,
        "end_sequence": 30,
        "op_type_label": "渗碳热处理、发黑处理",
        "kept_days": 6.0,
        "new_supplier_default_days": 2.5,
        "result": "update",
        "reason": None,
    }
    assert row_mg_skip["scope_kind"] == "merged_group" and row_mg_skip["result"] == "unchanged"
    assert row_mg_skip["start_sequence"] == 10 and row_mg_skip["end_sequence"] == 20
    assert "20" in row_mg_skip["reason"] and "外圆精磨" in row_mg_skip["reason"]
    assert row_op_skip["scope_kind"] == "operation" and row_op_skip["sequence"] == 30 and row_op_skip["result"] == "unchanged"
    assert "外圆精磨" in row_op_skip["reason"]

    confirmed = success(api.send("reassign-supplier-confirm", _confirm_body(preview)))
    assert confirmed["result"] == "committed"
    assert confirmed["data"] == {"summary": preview["summary"], "updated_part_count": 1, "updated_operation_count": 2}

    with api.database() as conn:
        g_ok = dict(conn.execute("SELECT * FROM ExternalGroups WHERE part_no='RS-MG-OK'").fetchone())
        g_block = dict(conn.execute("SELECT * FROM ExternalGroups WHERE group_id='G-BLOCK'").fetchone())
        ok_ops = {r["seq"]: dict(r) for r in conn.execute("SELECT * FROM PartOperations WHERE part_no='RS-MG-OK'")}
        skip_ops = {r["seq"]: dict(r) for r in conn.execute("SELECT * FROM PartOperations WHERE part_no='RS-MG-SKIP'")}
        part_ok = dict(conn.execute("SELECT * FROM Parts WHERE part_no='RS-MG-OK'").fetchone())
    # G-OK 整段改派且周期保持，已脱段的历史工序不动，原本已齐全的三章时刻不翻转
    assert g_ok["supplier_id"] == "SUP-NEW" and g_ok["total_us"] == 518400000000
    assert ok_ops[20]["supplier_id"] == "SUP-NEW" and ok_ops[30]["supplier_id"] == "SUP-NEW"
    assert ok_ops[25] == history
    assert part_ok["hours_confirmed_at"] == part_ok_before["hours_confirmed_at"]
    # G-BLOCK 与 30 序原封不动
    assert g_block["supplier_id"] == "SUP-OLD" and g_block["total_us"] == 691200000000
    assert all(skip_ops[seq]["supplier_id"] == "SUP-OLD" for seq in (10, 20, 30))


@pytest.mark.parametrize(
    "mutation,code",
    [
        ("UPDATE PartOperations SET ext_us=777600000000 WHERE part_no='RS-STALE' AND seq=10", "stale_write"),
        ("UPDATE Suppliers SET default_ext_us=820800000000 WHERE supplier_id='SUP-NEW'", "stale_write"),
        ("DELETE FROM WorkbenchSupplierOpTypes WHERE supplier_id='SUP-NEW' AND op_type_id='EX-HEAT'", "stale_write"),
        ("UPDATE Suppliers SET status='inactive' WHERE supplier_id='SUP-NEW'", "constraint_conflict"),
    ],
)
def test_reassign_confirm_rejects_stale_or_deactivated_changes_atomically(collection_api, mutation, code):
    api = collection_api
    sups = _seed_reassign_catalog(api)
    with api.database() as conn:
        conn.execute("INSERT INTO Parts(part_no, part_name, route_parsed) VALUES ('RS-STALE', '防并发件', 'yes')")
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, status) "
            "VALUES ('RS-STALE', 10, 'EX-HEAT', '渗碳热处理', 'external', 'SUP-OLD', 259200000000, 'active')"
        )
        conn.commit()
    part_ref = api.ref(code="RS-STALE")
    preview = success(
        api.send("reassign-supplier-preview", _preview_body(api, [part_ref], sups["SUP-OLD"], sups["SUP-NEW"]))
    )["data"]
    api.execute(mutation)
    before = api.snapshot()
    rejected(api.send("reassign-supplier-confirm", _confirm_body(preview)), code, 409)
    assert api.snapshot() == before


def test_reassign_rejected_missing_part_and_unchanged_all_skipped(collection_api):
    api = collection_api
    sups = _seed_reassign_catalog(api)
    with api.database() as conn:
        conn.execute("INSERT INTO Parts(part_no, part_name, route_parsed) VALUES ('RS-ONLY-SKIP', '全跳过件', 'yes')")
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, status) "
            "VALUES ('RS-ONLY-SKIP', 10, 'EX-GRIND', '外圆精磨', 'external', 'SUP-OLD', 259200000000, 'active')"
        )
        # 停用 SUP-OLD，再测一件 ext_us 留空的件：改派后周期仍留空，仅盖归属章、不盖工时章
        conn.execute("INSERT INTO Parts(part_no, part_name, route_parsed) VALUES ('RS-NULL-DAYS', '空周期件', 'yes')")
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, status) "
            "VALUES ('RS-NULL-DAYS', 10, 'EX-HEAT', '渗碳热处理', 'external', 'SUP-OLD', NULL, 'active')"
        )
        conn.execute("UPDATE Suppliers SET status='inactive' WHERE supplier_id='SUP-OLD'")
        conn.commit()
        with TransactionManager(conn).transaction(begin_immediate=True):
            settle_part_workflows(conn, ["RS-NULL-DAYS"], now=datetime(2026, 9, 9, 8))
    skip_ref, null_ref = api.ref(code="RS-ONLY-SKIP"), api.ref(code="RS-NULL-DAYS")

    # 1) 混入不存在的零件 ref → rejected，禁止确认
    bad_preview = success(
        api.send("reassign-supplier-preview", _preview_body(api, ["d" * 48, skip_ref], sups["SUP-OLD"], sups["SUP-NEW"]))
    )["data"]
    assert bad_preview["can_confirm"] is False and bad_preview["summary"]["rejected"] == 1
    assert bad_preview["rows"][0]["result"] == "rejected" and set(bad_preview["rows"][0].keys()) == FROZEN_ROW_KEYS
    before = api.snapshot()
    rejected(api.send("reassign-supplier-confirm", _confirm_body(bad_preview)), "constraint_conflict", 409)
    assert api.snapshot() == before

    # 2) 新供应商不承接、全部跳过时确认返回 unchanged，数据库无改动
    skip_preview = success(
        api.send("reassign-supplier-preview", _preview_body(api, [skip_ref], sups["SUP-OLD"], sups["SUP-NEW"]))
    )["data"]
    assert skip_preview["can_confirm"] is True and skip_preview["summary"] == {"new": 0, "update": 0, "unchanged": 1, "delete": 0, "rejected": 0}
    res = success(api.send("reassign-supplier-confirm", _confirm_body(skip_preview)))
    assert res["result"] == "unchanged" and res["data"]["updated_part_count"] == 0 and res["data"]["summary"]["unchanged"] == 1

    # 3) ext_us 留空时改派保持 NULL（不填新商默认周期），结算器仅盖归属章、不盖工时章
    null_preview = success(
        api.send("reassign-supplier-preview", _preview_body(api, [null_ref], sups["SUP-OLD"], sups["SUP-NEW"]))
    )["data"]
    assert null_preview["rows"][0]["kept_days"] is None and null_preview["rows"][0]["new_supplier_default_days"] == 2.5
    assert success(api.send("reassign-supplier-confirm", _confirm_body(null_preview)))["result"] == "committed"
    with api.database() as conn:
        op = dict(conn.execute("SELECT * FROM PartOperations WHERE part_no='RS-NULL-DAYS' AND seq=10").fetchone())
        part = dict(conn.execute("SELECT * FROM Parts WHERE part_no='RS-NULL-DAYS'").fetchone())
    assert op["supplier_id"] == "SUP-NEW" and op["ext_us"] is None
    assert part["source_confirmed_at"] is not None and part["hours_confirmed_at"] is None
    assert op["source_confirmed_at"] is not None and op["hours_confirmed_at"] is None
