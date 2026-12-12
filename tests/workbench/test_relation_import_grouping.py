"""Relationship file import and export: per-row primaries, read-snapshot reuse and identity guards."""

from datetime import datetime

import pytest
from flask import Blueprint, Flask, g

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_query import ResourcePageRequest
from core.models.workbench_table_descriptor import WHITESPACE_ONLY_CELL_MESSAGE
from core.services.workbench.facts import file_writer
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.services.workbench.resource.relation_files import files as module
from core.services.workbench.resource.relation_files.file_codec import read_relation_file
from core.services.workbench.resource.relation_files.file_writer import write_relation_file
from tests.workbench.calendar_file_support import file_bytes
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.resource_entity_support import identity_for, resource_database  # noqa: F401
from web.routes.workbench.relation_files import register_relation_file_routes
from web.routes.workbench.resources import register_resource_routes
from web.runtime_host import install_wall_clock


def test_relation_import_two_primary_rows_for_one_operator_make_both_primary_and_keep_the_old_one(resource_conn):
    conn = resource_conn
    for code in ("M2", "M3"):
        insert_row(conn, "Machines", {"machine_id": code, "name": code})
        insert_row(conn, "MachineOpTypes", {"machine_id": code, "op_type_id": "OT1"})
    insert_row(conn, "OperatorMachine", {"operator_id": "O1", "machine_id": "M2", "skill_level": "normal", "is_primary": "no"})
    conn.commit()
    service = module.WorkbenchRelationFileService(conn, "operator_machine")
    content = file_bytes([("O1", "M2", "", "是"), ("O1", "M3", "", "是")], headers=("工号", "设备编号", "技能等级", "主操设备"))
    preview = service.preview_import(content, file_format="csv", mode="upsert")
    rows = preview.as_dict()["rows"]
    assert [(row["result"], row["changes"]) for row in rows] == [
        ("update", {"is_primary": {"before": "no", "after": "yes"}}), ("new", {})]
    assert rows[1]["after"]["skill_level"] == "normal" and rows[1]["after"]["is_primary"] == "yes"
    assert not any(row["errors"] or row["notes"] or row["requires_confirmation"] for row in rows)
    with service.tx.transaction():
        outcome = service.confirm_import(preview)
    assert outcome.result == "committed"
    stored = [tuple(row) for row in conn.execute(
        "SELECT machine_id, skill_level, is_primary FROM OperatorMachine WHERE operator_id='O1' ORDER BY machine_id")]
    # 原主操 M1 文件里没写，保持原样；同一个人现在有三台主操设备。
    assert stored == [("M1", "expert", "yes"), ("M2", "normal", "yes"), ("M3", "normal", "yes")]


def test_relation_export_in_read_snapshot_reuses_loaded_table_facts(resource_conn, monkeypatch):
    conn = resource_conn
    reader = WorkbenchResourceQueryService(conn, "operator")
    service = module.WorkbenchRelationFileService(conn, "operator_machine", reader=reader)
    operator = identity_for(conn, "operator")

    statements = []
    conn.set_trace_callback(statements.append)
    try:
        with reader.read_snapshot() as scope:
            _, cold_count = service.preview_export(scope, "selected", request=ResourcePageRequest(kind="operator"),
                                                   selected_refs=[operator.ref])
    finally:
        conn.set_trace_callback(None)
    selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    assert cold_count == 1 and len(selects) <= 3, selects

    def unexpected(*args, **kwargs):
        raise AssertionError("export inside read_snapshot must reuse table_facts instead of querying repo/links")

    monkeypatch.setattr(service.links, "list_simple_rows_for_operators", unexpected)
    monkeypatch.setattr(service.repo, "raw_many", unexpected)
    filtered_request = ResourcePageRequest(kind="operator", sort="skill_refs")
    with reader.read_snapshot() as scope:
        scope.page(filtered_request)
        args, count = service.preview_export(scope, "filtered", request=filtered_request)
        rows = service.export_rows(scope, **args)
    assert count >= 1 and len(rows) == count
    assert any(row["operator_code"] == "O1" and row["machine_code"] == "M1" for row in rows)

    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="relation-export-capacity")
    bp = Blueprint("relation_export_capacity", __name__)
    register_resource_routes(bp)
    register_relation_file_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = conn

    client = app.test_client()
    listed = client.get("/api/workbench/v1/entities/operator", query_string={"query": "O1"})
    assert listed.status_code == 200
    preview = client.post(
        "/api/workbench/v1/relation-files/operator_machine/export-preview",
        json={
            "selection": "selected",
            "scope": {"query": "O1"},
            "snapshot_ref": listed.get_json()["meta"]["snapshot_ref"],
            "refs": [operator.ref],
        },
    )
    assert preview.status_code == 200
    export_ref = preview.get_json()["data"]["export_ref"]

    monkeypatch.setattr(file_writer, "XLSX_MAX_ROWS", 2)
    boundary_xlsx = client.get(
        "/api/workbench/v1/relation-files/operator_machine/export",
        query_string={"export_ref": export_ref, "format": "xlsx"},
    )
    assert boundary_xlsx.status_code == 200

    projected, original_rows_for = [], module.WorkbenchRelationFileService._rows_for

    def tracked_rows_for(self, scope, codes, **kwargs):
        projected.append(list(codes))
        return original_rows_for(self, scope, codes, **kwargs)

    monkeypatch.setattr(module.WorkbenchRelationFileService, "_rows_for", tracked_rows_for)
    monkeypatch.setattr(file_writer, "XLSX_MAX_ROWS", 1)
    over_xlsx = client.get(
        "/api/workbench/v1/relation-files/operator_machine/export",
        query_string={"export_ref": export_ref, "format": "xlsx"},
    )
    assert over_xlsx.status_code == 422 and over_xlsx.get_json()["error"]["code"] == "invalid_input"
    assert projected == []

    csv_ok = client.get(
        "/api/workbench/v1/relation-files/operator_machine/export",
        query_string={"export_ref": export_ref, "format": "csv"},
    )
    assert csv_ok.status_code == 200 and len(projected) == 1

    projected.clear()
    conn.execute("UPDATE OperatorMachine SET skill_level='normal' WHERE operator_id='O1' AND machine_id='M1'")
    conn.commit()
    stale_xlsx = client.get(
        "/api/workbench/v1/relation-files/operator_machine/export",
        query_string={"export_ref": export_ref, "format": "xlsx"},
    )
    assert stale_xlsx.status_code == 409 and stale_xlsx.get_json()["error"]["code"] == "snapshot_stale"
    assert projected == []


def test_relation_confirm_import_rejects_operator_recreated_with_identical_row(resource_conn):
    conn = resource_conn
    operator = {"operator_id": "OP-REF", "name": "王五",
                "created_at": "2026-01-01 08:00:00", "updated_at": "2026-01-01 08:00:00"}
    insert_row(conn, "Operators", operator)
    conn.commit()
    service = module.WorkbenchRelationFileService(conn, "operator_machine")
    content = file_bytes([("OP-REF", "M1", "普通", "否")], headers=("工号", "设备编号", "技能等级", "主操设备"))
    preview = service.preview_import(content, file_format="csv", mode="upsert")
    row, = preview.as_dict()["rows"]
    assert row["result"] == "new"

    # 删除后按同编号同字段重建人员：触发器换出新的永久 ref，Operators 行逐字段相同。
    conn.execute("DELETE FROM Operators WHERE operator_id='OP-REF'")
    insert_row(conn, "Operators", operator)
    conn.commit()
    assert identity_for(conn, "operator", "OP-REF").ref != row["expected"]["operator"]["identity"]["ref"]

    with pytest.raises(WorkbenchCommandRejected) as exc:
        with service.tx.transaction():
            service.confirm_import(preview)
    assert exc.value.code == "stale_write"
    assert not conn.execute("SELECT 1 FROM OperatorMachine WHERE operator_id='OP-REF'").fetchall()


def test_relation_xlsx_roundtrip_keeps_crlf_in_reference_labels(monkeypatch):
    import openpyxl.xml

    monkeypatch.setattr(openpyxl.xml, "LXML", False)
    download = write_relation_file(
        "operator_machine",
        [{
            "operator_code": "O1",
            "operator_label": "张\r\n三",
            "machine_code": "M1",
            "machine_label": "设\r\n备",
            "skill_level": "掌握",
            "is_primary": "是",
            "action": "",
        }],
        "xlsx",
    )
    parsed_rows, _ = read_relation_file("operator_machine", download.content, "xlsx")
    assert parsed_rows[0]["values"]["operator_label"] == "张\r\n三"
    assert parsed_rows[0]["values"]["machine_label"] == "设\r\n备"


def test_relation_import_rejects_null_marker_on_required_columns(resource_conn):
    service = module.WorkbenchRelationFileService(resource_conn, "operator_machine")
    content = file_bytes([("O1", "M1", r"\N", r"\N")], headers=("工号", "设备编号", "技能等级", "主操设备"))
    preview = service.preview_import(content, file_format="csv", mode="upsert").as_dict()
    assert preview["summary"]["rejected"] == 1
    row = preview["rows"][0]
    assert row["result"] == "rejected"
    assert [error["field"] for error in row["errors"]] == ["skill_level", "is_primary"]


def test_relation_import_preserves_internal_whitespace_without_touching_sibling(resource_conn):
    conn = resource_conn
    insert_row(conn, "Operators", {"operator_id": "O 1", "name": "内部空格人员"})
    insert_row(conn, "Machines", {"machine_id": "M 1", "name": "内部空格设备"})
    insert_row(conn, "MachineOpTypes", {"machine_id": "M 1", "op_type_id": "OT1"})
    insert_row(conn, "OperatorMachine", {"operator_id": "O 1", "machine_id": "M 1",
                                         "skill_level": "normal", "is_primary": "no"})
    conn.commit()
    trimmed_before = tuple(
        conn.execute("SELECT skill_level, is_primary FROM OperatorMachine WHERE operator_id='O1' AND machine_id='M1'").fetchone()
    )

    service = module.WorkbenchRelationFileService(conn, "operator_machine")
    with service.reader.read_snapshot() as scope:
        args, count = service.preview_export(scope, "all", request=ResourcePageRequest(kind="operator"))
        exported_rows = service.export_rows(scope, **args)
    assert count == len(exported_rows) == 2
    assert {(r["operator_code"], r["machine_code"]) for r in exported_rows} == {("O1", "M1"), ("O 1", "M 1")}

    for fmt in ("csv", "xlsx"):
        exported_file = write_relation_file("operator_machine", exported_rows, fmt)
        roundtrip = service.preview_import(exported_file.content, file_format=fmt, mode="upsert").as_dict()
        assert roundtrip["summary"] == {"new": 0, "update": 0, "unchanged": 2, "delete": 0, "rejected": 0}
        assert [r["result"] for r in roundtrip["rows"]] == ["unchanged", "unchanged"]

    update_content = file_bytes(
        [("O 1", "M 1", "熟练", "否")],
        headers=("工号", "设备编号", "技能等级", "主操设备"),
    )
    update_preview = service.preview_import(update_content, file_format="csv", mode="upsert")
    update_dict = update_preview.as_dict()
    assert update_dict["summary"] == {"new": 0, "update": 1, "unchanged": 0, "delete": 0, "rejected": 0}
    update_row, = update_dict["rows"]
    assert update_row["result"] == "update"
    assert update_row["business_code"] == "O 1 / M 1"
    assert update_row["changes"] == {"skill_level": {"before": "normal", "after": "expert"}}
    with service.tx.transaction():
        outcome = service.confirm_import(update_preview)
    assert outcome.result == "committed"
    assert tuple(
        conn.execute("SELECT skill_level, is_primary FROM OperatorMachine WHERE operator_id='O 1' AND machine_id='M 1'").fetchone()
    ) == ("expert", "no")
    assert tuple(
        conn.execute("SELECT skill_level, is_primary FROM OperatorMachine WHERE operator_id='O1' AND machine_id='M1'").fetchone()
    ) == trimmed_before

    missing_content = file_bytes(
        [(" O-MISS ", "M 1", "普通", "否"), ("O 1", " M-MISS ", "普通", "否"), ("O-MISS", "M1", "普通", "否")],
        headers=("工号", "设备编号", "技能等级", "主操设备"),
    )
    missing_preview = service.preview_import(missing_content, file_format="csv", mode="upsert").as_dict()
    assert missing_preview["summary"]["rejected"] == 3
    assert [(r["errors"][0]["field"], r["errors"][0]["message"]) for r in missing_preview["rows"]] == [
        ("operator_code", "编号不能有首尾空格，请修正后重新导入。"),
        ("machine_code", "编号不能有首尾空格，请修正后重新导入。"),
        ("operator_code", "系统里找不到这个编号，这一行没有导入。请先在「基础资料 → 人员」维护好再导入。"),
    ]


_HEADERS = ("工号", "设备编号", "技能等级", "主操设备", "操作")


def _relation_rows(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT operator_id, machine_id, skill_level, is_primary FROM OperatorMachine ORDER BY operator_id, machine_id")]


def test_relation_import_delete_rows_remove_only_the_named_links_and_count_as_deletions(resource_conn):
    conn = resource_conn
    for code in ("M2", "M3"):
        insert_row(conn, "Machines", {"machine_id": code, "name": code})
    insert_row(conn, "OperatorMachine", {"operator_id": "O1", "machine_id": "M2", "skill_level": "beginner", "is_primary": "no"})
    conn.commit()
    service = module.WorkbenchRelationFileService(conn, "operator_machine")
    # 删除行只认工号和设备编号：从导出文件改来的删除行带着原属性，照样删除，不导入这两列。
    content = file_bytes([("O1", "M2", "初级", "否", "删除"), ("O1", "M3", "普通", "", "")], headers=_HEADERS)
    preview = service.preview_import(content, file_format="csv", mode="upsert")
    body = preview.as_dict()
    assert body["summary"] == {"new": 1, "update": 0, "unchanged": 0, "delete": 1, "rejected": 0}
    deleted, added = body["rows"]
    assert (deleted["action"], deleted["result"], deleted["after"], deleted["changes"]) == ("delete", "delete", None, {})
    assert deleted["before"] == {"operator_code": "O1", "machine_code": "M2", "skill_level": "beginner", "is_primary": "no"}
    assert (added["action"], added["result"]) == ("upsert", "new")
    with service.tx.transaction():
        outcome = service.confirm_import(preview)
    assert outcome.result == "committed" and outcome.data["summary"]["delete"] == 1
    # 文件里没写的 O1 / M1 不动。
    assert _relation_rows(conn) == [("O1", "M1", "expert", "yes"), ("O1", "M3", "normal", "no")]


def test_relation_import_rejects_unknown_action_absent_deletion_and_delete_plus_update_of_one_pair(resource_conn):
    conn = resource_conn
    for code in ("M2", "M3", "M4"):
        insert_row(conn, "Machines", {"machine_id": code, "name": code})
    insert_row(conn, "OperatorMachine", {"operator_id": "O1", "machine_id": "M2", "skill_level": "beginner", "is_primary": "no"})
    conn.commit()
    service = module.WorkbenchRelationFileService(conn, "operator_machine")
    content = file_bytes([("O1", "M1", "", "", "停用"), ("O1", "M3", "", "", "删除"), ("O1", "M4", "", "", r"\N"),
                          ("O1", "M2", "", "", "删除"), ("O1", "M2", "熟练", "", "")], headers=_HEADERS)
    body = service.preview_import(content, file_format="csv", mode="upsert").as_dict()
    assert body["summary"]["rejected"] == 5
    errors = [(row["errors"][-1]["field"], row["errors"][-1]["message"]) for row in body["rows"]]
    assert errors[0] == ("action", "“操作”只能留空或填“删除”。")
    assert errors[1] == ("action", "系统里没有这条关系，不能删除。请核对工号和设备编号。")
    assert errors[2] == ("action", "“操作”只能留空或填“删除”。")
    assert all(field == "machine_code" and "重复的工号和设备编号组合" in message for field, message in errors[3:])
    assert _relation_rows(conn) == [("O1", "M1", "expert", "yes"), ("O1", "M2", "beginner", "no")]


def test_relation_import_delete_rows_skip_attribute_cells_while_upsert_rows_still_decode_them(resource_conn):
    conn = resource_conn
    for code in ("M2", "M3"):
        insert_row(conn, "Machines", {"machine_id": code, "name": code})
    insert_row(conn, "OperatorMachine", {"operator_id": "O1", "machine_id": "M2", "skill_level": "beginner", "is_primary": "no"})
    conn.commit()
    service = module.WorkbenchRelationFileService(conn, "operator_machine")
    # 删除行只认工号和设备编号：技能等级、主操设备格是真正的 Excel 公式或只填了空格，都不看，照样删除。
    xlsx = file_bytes([("O1", "M1", "=1+1", " ", "删除"), ("O1", "M2", " ", "=1+1", "删除")], fmt="xlsx", headers=_HEADERS)
    preview = service.preview_import(xlsx, file_format="xlsx", mode="upsert")
    body = preview.as_dict()
    assert body["summary"] == {"new": 0, "update": 0, "unchanged": 0, "delete": 2, "rejected": 0}
    assert not any(row["errors"] for row in body["rows"])
    csv_body = service.preview_import(file_bytes([("O1", "M2", " ", " ", "删除")], headers=_HEADERS),
                                      file_format="csv", mode="upsert").as_dict()
    assert csv_body["summary"]["delete"] == 1 and not csv_body["rows"][0]["errors"]
    with service.tx.transaction():
        outcome = service.confirm_import(preview)
    assert outcome.result == "committed" and outcome.data["summary"]["delete"] == 2
    assert _relation_rows(conn) == []
    # 新增或更新行照旧解码填了的属性格：公式和只填空格都拒绝，错误指向那一格。
    upserting = file_bytes([("O1", "M3", "=1+1", "", ""), ("O1", "M2", "", " ", "")], fmt="xlsx", headers=_HEADERS)
    rejected = service.preview_import(upserting, file_format="xlsx", mode="upsert").as_dict()
    assert rejected["summary"]["rejected"] == 2
    assert [[error["field"] for error in row["errors"]] for row in rejected["rows"]] == [["skill_level"], ["is_primary"]]


def test_relation_import_rejected_rows_read_the_recognized_person_and_pair_as_they_stand(resource_conn):
    # O1 已授权 M1（熟练、主操）。被拒的行照样按认出的工号给真实授权数、按认出的编号对给原关系；
    # 同一个人在同一屏不能一行 0 项一行 1 项。工号没认出的行关联数未知。
    conn = resource_conn
    insert_row(conn, "Machines", {"machine_id": "M2", "name": "M2"})
    conn.commit()
    service = module.WorkbenchRelationFileService(conn, "operator_machine")
    original = {"operator_code": "O1", "machine_code": "M1", "skill_level": "expert", "is_primary": "yes"}
    mixed = file_bytes([("O1", "M1", "高手", "", ""), ("O1", "M2", "", "", "删除"), ("", "M1", "", "", "")], headers=_HEADERS)
    rows = service.preview_import(mixed, file_format="csv", mode="upsert").as_dict()["rows"]
    assert [row["result"] for row in rows] == ["rejected"] * 3
    assert [row["reference_count"] for row in rows] == [1, 1, None]
    assert [row["before"] for row in rows] == [original, None, None]
    # 同一对上传两次：两行按重复整对拒绝，仍显示这个人的授权数与这条原关系。
    twice = file_bytes([("O1", "M1", "", "", ""), ("O1", "M1", "普通", "", "")], headers=_HEADERS)
    repeated = service.preview_import(twice, file_format="csv", mode="upsert").as_dict()["rows"]
    assert [(row["result"], row["errors"][-1]["code"]) for row in repeated] == [("rejected", "duplicate_entry")] * 2
    assert [(row["reference_count"], row["before"]) for row in repeated] == [(1, original)] * 2
    assert _relation_rows(conn) == [("O1", "M1", "expert", "yes")]


def test_relation_import_whitespace_action_cell_is_not_read_as_adding_the_link(resource_conn):
    # O1 尚未授权 M2：“操作”只填了空格，不能当成留空去新增；提示只让人删空格、按本列说明填，动作未识别。
    conn = resource_conn
    insert_row(conn, "Machines", {"machine_id": "M2", "name": "M2"})
    conn.commit()
    service = module.WorkbenchRelationFileService(conn, "operator_machine")
    content = file_bytes([("O1", "M2", "", "", " "), ("O1", "M1", " ", "", "")], headers=_HEADERS)
    action_cell, skill_cell = service.preview_import(content, file_format="csv", mode="upsert").as_dict()["rows"]
    assert (action_cell["action"], action_cell["result"], action_cell["after"]) == (None, "rejected", None)
    assert [(error["field"], error["message"]) for error in action_cell["errors"]] == [("action", WHITESPACE_ONLY_CELL_MESSAGE)]
    assert (skill_cell["action"], skill_cell["result"]) == ("upsert", "rejected")
    assert (skill_cell["errors"][0]["field"], skill_cell["errors"][0]["message"]) == ("skill_level", WHITESPACE_ONLY_CELL_MESSAGE)
    assert _relation_rows(conn) == [("O1", "M1", "expert", "yes")]
