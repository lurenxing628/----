"""A 类可回导文件唯一“清除”协议、零旧兼容拒收、人员技能三态、无假低库存与资料总览 CSV 契约回归。"""

from __future__ import annotations

import csv
import json
import re
from contextlib import closing
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Dict, List, Tuple

import openpyxl
import pytest
from openpyxl.chart import BarChart, Reference

from core.errors import BusinessError, ErrorCode, ValidationError
from core.models.operation_log_labels import operation_log_summary
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_field_report_file import HEADERS as FIELD_REPORT_HEADERS
from core.models.workbench_resource_file import column_label
from core.services.workbench.execution.field_report_files_codec import decode_reports
from core.services.workbench.facts.file_source import UNCACHED_FORMULA_MESSAGE
from core.shared.app_error_messages import user_visible_app_error_message
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env

API = "/api/workbench/v1"
STAMP = "2026-09-01 08:00:00"
_ENGLISH_RULE_CODE_RE = re.compile(r"\b(?:missing_[a-z_]+|[a-z]+\.[a-z_]+(?:\.[a-z_]+)*)\b")


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Path, Tuple[()]]:
    path = clone_schema_db(tmp_path_factory.mktemp("clear_proto") / "template.db")
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES "
            "('OT1', '车削', 'internal', '旧内制备注', ?), "
            "('OT2', '铣削', 'internal', '', ?), "
            "('OT-EXT', '热处理', 'external', '旧外协备注', ?)",
            (STAMP, STAMP, STAMP),
        )
        conn.execute("INSERT INTO WorkbenchOpTypePolicies(op_type_id, default_merge_mode) VALUES ('OT-EXT', 'merged')")
        conn.execute(
            "INSERT INTO WorkbenchMachineGroups(group_id, name, status, remark, created_at) "
            "VALUES ('MG1', '数控组', 'active', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO WorkbenchShiftProfiles(profile_id, name, anchor_date, cycle_days, status, remark, created_at) "
            "VALUES ('SP1', '白班', '2026-09-01', 1, 'active', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO WorkbenchShiftPatternDays(profile_id, day_offset, is_rest, periods_json) "
            'VALUES (\'SP1\', 0, 0, \'[{"start":"08:00","end":"16:00","day_offset":0}]\')'
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('M1', '数控车1', 'precision', 'active', '旧设备备注', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'OT1')")
        conn.execute("INSERT INTO WorkbenchMachineGroupMembers(machine_id, group_id) VALUES ('M1', 'MG1')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) VALUES "
            "('O-UNDECL', '未登记员', 'active', 1, '旧人员备注', ?, ?), "
            "('O-EMPTY', '无技能员', 'active', 1, '', ?, ?), "
            "('O-SKILL', '有技能员', 'active', 1, '有技能备注', ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO WorkbenchOperatorProfiles(operator_id, shift_profile_id, skills_declared, inactive_reason) VALUES "
            "('O-UNDECL', 'SP1', 0, NULL), "
            "('O-EMPTY', NULL, 1, NULL), "
            "('O-SKILL', 'SP1', 1, NULL)"
        )
        conn.execute(
            "INSERT INTO OperatorSkill(id, operator_id, op_type_id, skill_level, is_primary, created_at) "
            "VALUES (101, 'O-SKILL', 'OT1', 'normal', 'yes', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status, remark, created_at) "
            "VALUES ('S1', '协力厂1', 259200000000, 'active', '旧供应商备注', ?)",
            (STAMP,),
        )
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('S1', 'OT-EXT')")
        conn.execute(
            "INSERT INTO Materials(material_id, name, spec, unit, stock_qty, status, remark, created_at) VALUES "
            "('MAT-1', '不锈钢棒', 'D30', 'kg', 10.0, 'active', '旧物料备注', ?), "
            "('MAT-0', '铜棒', 'D10', 'kg', 0.0, 'active', '零库存备注', ?), "
            "('MAT-MISS', '缺规格料', '', '', 10.0, 'active', '', ?)",
            (STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('P1', '主轴', '10: 车削', 'yes', '旧路线备注', ?, ?, ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO PartOperations(id, part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us, "
            "status, source_confirmed_at, hours_confirmed_at, created_at) "
            "VALUES (201, 'P1', 10, 'OT1', '车削', 'internal', 1800000000, 900000000, 'active', ?, ?, ?)",
            (STAMP, STAMP, STAMP),
        )
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.commit()
    return path, ()


def _csv_bytes(headers: Tuple[str, ...], rows: List[List[Any]]) -> bytes:
    buf = StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


def _parse_csv_dicts(raw: bytes) -> List[Dict[str, str]]:
    return list(csv.DictReader(StringIO(raw.decode("utf-8-sig"))))


def _ref(db_path: Path, kind: str, key: str) -> str:
    with closing(open_test_connection(str(db_path))) as conn:
        row = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1",
            (kind, key),
        ).fetchone()
        assert row is not None, (kind, key)
        return str(row[0])


def _upload_preview(
    client: Any, url: str, content: bytes, *, fmt: str = "csv", extra: Dict[str, Any] = None
) -> Dict[str, Any]:
    form: Dict[str, Any] = {"file": (BytesIO(content), f"upload.{fmt}"), "format": fmt, "mode": "upsert"}
    if extra:
        form.update(extra)
    resp = client.post(url, data=form, content_type="multipart/form-data")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["data"]


def _confirm_preview(client: Any, url: str, preview: Dict[str, Any], request_key: str) -> Dict[str, Any]:
    assert preview["can_confirm"] is True, preview.get("rows")
    payload: Dict[str, Any] = {"preview_ref": preview["preview_ref"]}
    if "/process-files/" in url:
        payload["discard_group_refs"] = []
    resp = client.post(
        url,
        json={
            "request_key": request_key,
            "write_token": preview["write_context"]["write_token"],
            "input": payload,
        },
    )
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _import_commit(
    client: Any, base_url: str, content: bytes, request_key: str, *, fmt: str = "csv", extra: Dict[str, Any] = None
) -> Dict[str, Any]:
    prev = _upload_preview(client, f"{base_url}/preview", content, fmt=fmt, extra=extra)
    return _confirm_preview(client, f"{base_url}/confirm", prev, request_key)


def _export_entity(client: Any, kind: str, *, fmt: str = "csv") -> bytes:
    listed = client.get(f"{API}/entities/{kind}").get_json()
    ep = client.post(
        f"{API}/exports/{kind}/preview",
        json={"selection": "all", "scope": {}, "snapshot_ref": listed["meta"]["snapshot_ref"]},
    ).get_json()["data"]
    dl = client.get(f"{API}/exports/{kind}", query_string={"export_ref": ep["export_ref"], "format": fmt})
    assert dl.status_code == 200
    return dl.data


def test_clearable_columns_clear_keep_and_escape_roundtrip_across_all_a_class_files(env: Tuple[Any, Path]) -> None:
    client, db_path = env

    # 1) 物料：已有值填“清除”清空为 None，空白格保持原值，\清除 落库为字面量“清除”并可导出/回导往返保真（CSV + XLSX）
    _import_commit(
        client,
        f"{API}/imports/material",
        _csv_bytes(("物料编号", "规格", "单位", "备注"), [["MAT-1", "清除", "", r"\清除"]]),
        "clear-proto-mat-01",
    )
    mat_detail = client.get(f"{API}/entities/material/{_ref(db_path, 'material', 'MAT-1')}").get_json()["data"]
    assert (mat_detail["fields"]["spec"], mat_detail["fields"]["unit"], mat_detail["fields"]["remark"]) == (
        None,
        "kg",
        "清除",
    )

    for fmt in ("csv", "xlsx"):
        raw = _export_entity(client, "material", fmt=fmt)
        if fmt == "csv":
            mat1 = next(r for r in _parse_csv_dicts(raw) if r["物料编号"] == "'MAT-1")
            assert (mat1["规格"], mat1["单位"], mat1["备注"]) == ("'清除", "'kg", r"'\清除")
        else:
            wb = openpyxl.load_workbook(BytesIO(raw))
            ws = wb.worksheets[0]
            headers = [cell.value for cell in ws[1]]
            xlsx_rows = [dict(zip(headers, [cell.value for cell in row])) for row in ws.iter_rows(min_row=2)]
            mat1 = next(r for r in xlsx_rows if r["物料编号"] == "MAT-1")
            assert (mat1["规格"], mat1["单位"], mat1["备注"]) == ("清除", "kg", r"\清除")
        rt_prev = _upload_preview(client, f"{API}/imports/material/preview", raw, fmt=fmt)
        assert rt_prev["can_confirm"] is True
        assert {(r["business_code"], r["result"]) for r in rt_prev["rows"]} == {
            ("MAT-1", "unchanged"),
            ("MAT-0", "unchanged"),
            ("MAT-MISS", "unchanged"),
        }

    # 2) 资源（设备 + 外协工种）：设备组编号清空为 None、名称留空保持、备注 \清除 往返保真；工种外协周期策略清空
    mach_headers = tuple(column_label("machine", k) for k in ("business_code", "label", "group_code", "remark"))
    _import_commit(
        client,
        f"{API}/imports/machine",
        _csv_bytes(mach_headers, [["M1", "", "清除", r"\清除"]]),
        "clear-proto-mach-01",
    )
    m1_detail = client.get(f"{API}/entities/machine/{_ref(db_path, 'machine', 'M1')}").get_json()["data"]
    assert m1_detail["label"] == "数控车1" and m1_detail["fields"]["remark"] == "清除"
    with closing(open_test_connection(str(db_path))) as conn:
        assert (
            conn.execute("SELECT group_id FROM WorkbenchMachineGroupMembers WHERE machine_id='M1'").fetchone() is None
        )

    mach_raw = _export_entity(client, "machine")
    m1_exported = next(r for r in _parse_csv_dicts(mach_raw) if r[column_label("machine", "business_code")] == "'M1")
    assert (
        m1_exported[column_label("machine", "group_code")],
        m1_exported[column_label("machine", "remark")],
    ) == ("'清除", r"'\清除")
    mach_rt = _upload_preview(client, f"{API}/imports/machine/preview", mach_raw)
    assert mach_rt["can_confirm"] is True and [r["result"] for r in mach_rt["rows"]] == ["unchanged"]

    ot_headers = tuple(column_label("op_type", k) for k in ("business_code", "default_merge_mode", "remark"))
    _import_commit(
        client,
        f"{API}/imports/op_type",
        _csv_bytes(ot_headers, [["OT-EXT", "清除", ""]]),
        "clear-proto-ot-01",
        extra={"category": "external"},
    )
    with closing(open_test_connection(str(db_path))) as conn:
        assert (
            conn.execute("SELECT default_merge_mode FROM WorkbenchOpTypePolicies WHERE op_type_id='OT-EXT'").fetchone()
            is None
        )
        assert conn.execute("SELECT remark FROM OpTypes WHERE op_type_id='OT-EXT'").fetchone()[0] == "旧外协备注"

    # 3) 工艺路线文件：备注清空为 None、名称与路线留空保持、\清除 落库与导出/回导往返保真
    _import_commit(
        client,
        f"{API}/process-files/route",
        _csv_bytes(("图号", "名称", "工艺路线", "备注"), [["P1", "", "", "清除"]]),
        "clear-proto-route-01",
    )
    with closing(open_test_connection(str(db_path))) as conn:
        p1_row = conn.execute("SELECT part_name, route_raw, remark FROM Parts WHERE part_no='P1'").fetchone()
        assert (p1_row["part_name"], p1_row["route_raw"], p1_row["remark"]) == ("主轴", "10: 车削", None)

    _import_commit(
        client, f"{API}/process-files/route", _csv_bytes(("图号", "备注"), [["P1", r"\清除"]]), "clear-proto-route-02"
    )
    with closing(open_test_connection(str(db_path))) as conn:
        assert conn.execute("SELECT remark FROM Parts WHERE part_no='P1'").fetchone()[0] == "清除"

    part_list = client.get(f"{API}/entities/part", query_string={"size": 20}).get_json()
    p_ep_resp = client.post(
        f"{API}/process-files/route/export-preview",
        json={
            "format": "csv",
            "selection": "all",
            "scope": {},
            "page_size": 20,
            "snapshot_ref": part_list["meta"]["snapshot_ref"],
        },
    )
    assert p_ep_resp.status_code == 200, p_ep_resp.get_json()
    p_dl = client.get(
        f"{API}/process-files/route/export", query_string={"export_ref": p_ep_resp.get_json()["data"]["export_ref"]}
    )
    assert p_dl.status_code == 200, p_dl.get_json()
    assert next(r for r in _parse_csv_dicts(p_dl.data) if r["图号"] == "'P1")["备注"] == r"'\清除"
    p_rt = _upload_preview(client, f"{API}/process-files/route/preview", p_dl.data)
    assert p_rt["can_confirm"] is True and [r["result"] for r in p_rt["rows"]] == ["unchanged"]

    # 4) 全局工作日历文件：备注清空为 None、其它列留空保持、\清除 落库与导出/回导往返保真
    tpl = client.get(f"{API}/calendar-files/work_calendar/template", query_string={"format": "csv"})
    assert tpl.status_code == 200
    cal_headers = tuple(next(csv.reader(StringIO(tpl.data.decode("utf-8-sig")))))
    _import_commit(
        client,
        f"{API}/calendar-files/work_calendar",
        _csv_bytes(cal_headers, [["2026-11-10", "工作日", "08:00", "16:00", "100", "是", "是", "旧日历备注"]]),
        "clear-proto-cal-01",
    )
    _import_commit(
        client,
        f"{API}/calendar-files/work_calendar",
        _csv_bytes(("日期", "备注"), [["2026-11-10", "清除"]]),
        "clear-proto-cal-02",
    )
    with closing(open_test_connection(str(db_path))) as conn:
        assert conn.execute("SELECT remark FROM WorkCalendar WHERE date='2026-11-10'").fetchone()[0] is None

    _import_commit(
        client,
        f"{API}/calendar-files/work_calendar",
        _csv_bytes(("日期", "备注"), [["2026-11-10", r"\清除"]]),
        "clear-proto-cal-03",
    )
    with closing(open_test_connection(str(db_path))) as conn:
        assert conn.execute("SELECT remark FROM WorkCalendar WHERE date='2026-11-10'").fetchone()[0] == "清除"

    cal_ep = client.post(
        f"{API}/calendar-files/work_calendar/export-preview",
        json={"range": {"start_date": "2026-11-10", "end_date": "2026-11-10"}},
    ).get_json()["data"]
    cal_dl = client.get(
        f"{API}/calendar-files/work_calendar/export",
        query_string={"export_ref": cal_ep["export_ref"], "format": "csv"},
    )
    assert cal_dl.status_code == 200
    assert next(r for r in _parse_csv_dicts(cal_dl.data) if r["日期"] == "'2026-11-10")["备注"] == r"'\清除"
    cal_rt = _upload_preview(client, f"{API}/calendar-files/work_calendar/preview", cal_dl.data)
    assert cal_rt["can_confirm"] is True and [r["result"] for r in cal_rt["rows"]] == ["unchanged"]


def test_zero_legacy_compatibility_and_conflict_family_escaping(env: Tuple[Any, Path]) -> None:
    client, db_path = env

    # 1) \N 不再触发清空，而是按字面量原样落库并原样导出；普通反斜杠路径不被双写，\清除 / \\清除 冲突族精确往返
    _import_commit(
        client,
        f"{API}/imports/material",
        _csv_bytes(("物料编号", "规格", "单位", "备注"), [["MAT-0", r"\N", r"C:\bin", r"\\清除"]]),
        "literal-backslash-mat-01",
    )
    with closing(open_test_connection(str(db_path))) as conn:
        spec, unit, remark = conn.execute(
            "SELECT spec, unit, remark FROM Materials WHERE material_id='MAT-0'"
        ).fetchone()
        assert (spec, unit, remark) == (r"\N", r"C:\bin", r"\清除")

    mat_raw = _export_entity(client, "material")
    mat0 = next(r for r in _parse_csv_dicts(mat_raw) if r["物料编号"] == "'MAT-0")
    assert (mat0["规格"], mat0["单位"], mat0["备注"]) == (r"'\N", r"'C:\bin", r"'\\清除")
    mat_rt = _upload_preview(client, f"{API}/imports/material/preview", mat_raw)
    assert mat_rt["can_confirm"] is True
    assert {(r["business_code"], r["result"]) for r in mat_rt["rows"]} == {
        ("MAT-1", "unchanged"),
        ("MAT-0", "unchanged"),
        ("MAT-MISS", "unchanged"),
    }

    # 2) A-01 回归：工种编号字面量就是“清除”时，多值列导出为 \清除、回导还原为 ["清除"] 而非误清空为 []
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES ('清除', '字面清除工种', 'internal', '', ?)",
            (STAMP,),
        )
        conn.commit()
    skill_lit_csv = _csv_bytes(
        (column_label("operator", "business_code"), column_label("operator", "skill_codes")),
        [["O-SKILL", r"\清除"]],
    )
    skill_lit_prev = _upload_preview(client, f"{API}/imports/operator/preview", skill_lit_csv)
    assert skill_lit_prev["rows"][0]["result"] == "update"
    assert skill_lit_prev["rows"][0]["requires_confirmation"] is True
    assert skill_lit_prev["rows"][0]["notes"] == [
        "该记录已被其他资料使用，或涉及状态、排产资格变更，请核对影响后确认导入。"
    ]
    _confirm_preview(client, f"{API}/imports/operator/confirm", skill_lit_prev, "skill-literal-clear-01")
    with closing(open_test_connection(str(db_path))) as conn:
        skills = [
            row[0]
            for row in conn.execute("SELECT op_type_id FROM OperatorSkill WHERE operator_id='O-SKILL'").fetchall()
        ]
        assert skills == ["清除"]

    op_raw = _export_entity(client, "operator")
    o_skill_row = next(
        r for r in _parse_csv_dicts(op_raw) if r[column_label("operator", "business_code")] == "'O-SKILL"
    )
    assert o_skill_row[column_label("operator", "skill_codes")] == r"'\清除"
    op_rt = _upload_preview(client, f"{API}/imports/operator/preview", op_raw)
    assert op_rt["can_confirm"] is True
    assert {(r["business_code"], r["result"]) for r in op_rt["rows"]} == {
        ("O-UNDECL", "unchanged"),
        ("O-EMPTY", "unchanged"),
        ("O-SKILL", "unchanged"),
    }

    # 3) 旧表头与英文表头均整份拒收
    for url, content in (
        (
            f"{API}/process-files/hours/preview",
            _csv_bytes(("图号", "工序", "换型时间(h)", "单件工时(h)"), [["P1", "10", "0.75", "0.5"]]),
        ),
        (
            f"{API}/process-files/hours/preview",
            _csv_bytes(("business_code", "sequence", "unit_hours"), [["P1", "10", "0.5"]]),
        ),
        (
            f"{API}/imports/operator/preview",
            _csv_bytes(("编号", "备注（只读）"), [["O-SKILL", "未填写"]]),
        ),
    ):
        resp = client.post(
            url,
            data={"file": (BytesIO(content), "legacy.csv"), "format": "csv", "mode": "upsert"},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 422, resp.get_json()

    # 4) 报工旧表头 有效加工工时(h) 拒收
    legacy_report_headers = ["有效加工工时(h)" if h == "有效加工工时（小时）" else h for h in FIELD_REPORT_HEADERS]
    wb = openpyxl.Workbook()
    ws = wb.worksheets[0]
    ws.append(legacy_report_headers)
    buf = BytesIO()
    wb.save(buf)
    with pytest.raises(WorkbenchCommandRejected):
        decode_reports(buf.getvalue(), parsed_times={})

    # 5) 人员/供应商旧状态词“可用”及工艺工时英文归属代号“internal”均行级拒收
    op_headers = tuple(column_label("operator", k) for k in ("business_code", "label", "status"))
    op_bad = _upload_preview(
        client, f"{API}/imports/operator/preview", _csv_bytes(op_headers, [["O-LEGACY", "老状态员", "可用"]])
    )
    assert op_bad["can_confirm"] is False
    assert op_bad["rows"][0]["errors"][0]["field"] == "status"

    sup_headers = tuple(column_label("supplier", k) for k in ("business_code", "label", "status", "default_days"))
    sup_bad = _upload_preview(
        client, f"{API}/imports/supplier/preview", _csv_bytes(sup_headers, [["S-LEGACY", "老状态供应商", "可用", "4"]])
    )
    assert sup_bad["can_confirm"] is False
    assert sup_bad["rows"][0]["errors"][0]["field"] == "status"

    hours_en = _upload_preview(
        client,
        f"{API}/process-files/hours/preview",
        _csv_bytes(("图号", "工序", "归属"), [["P1", "10", "internal"]]),
    )
    assert hours_en["can_confirm"] is False
    assert hours_en["rows"][0]["errors"][0]["field"] == "source"

    # 6) 人员可操作设备关系文件：操作列填“清除”或非法值给出明确中文指路
    rel_bad = _upload_preview(
        client,
        f"{API}/relation-files/operator_machine/preview",
        _csv_bytes(("工号", "设备编号", "操作"), [["O-SKILL", "M1", "清除"], ["O-SKILL", "M1", "移除"]]),
    )
    assert rel_bad["can_confirm"] is False
    assert [row["row"] for row in rel_bad["rows"]] == [2, 3]
    for expected_row, bad_row in zip((2, 3), rel_bad["rows"]):
        action_errors = [e for e in bad_row["errors"] if e["field"] == "action"]
        assert action_errors == [
            {
                "row": expected_row,
                "field": "action",
                "code": "invalid_input",
                "message": "操作列留空表示新增或更新关联，要解除关联请填“删除”。",
            }
        ]


def test_non_clearable_columns_reject_clear_token(env: Tuple[Any, Path]) -> None:
    client, _ = env

    # 1) 工艺路线 route_raw 与必填键 business_code 拒收“清除”
    route_bad = _upload_preview(
        client,
        f"{API}/process-files/route/preview",
        _csv_bytes(("图号", "工艺路线"), [["P1", "清除"], ["清除", "10: 车削"]]),
    )
    assert route_bad["can_confirm"] is False
    assert route_bad["rows"][0]["errors"] == [
        {
            "row": 2,
            "field": "route_raw",
            "code": "invalid_input",
            "message": "已有工艺路线不能在文件里清除，请到工艺资料页面操作。",
        }
    ]
    assert route_bad["rows"][1]["errors"] == [
        {
            "row": 3,
            "field": "business_code",
            "code": "invalid_input",
            "message": "「图号」这一列为必填项，不能填“清除”。",
        }
    ]

    # 2) 物料必填键与不可清空列（名称、库存数量）拒收“清除”
    mat_bad = _upload_preview(
        client,
        f"{API}/imports/material/preview",
        _csv_bytes(("物料编号", "名称", "库存数量"), [["MAT-1", "清除", "清除"], ["清除", "新料", "5"]]),
    )
    assert mat_bad["can_confirm"] is False
    assert {(e["field"], e["message"]) for e in mat_bad["rows"][0]["errors"]} == {
        ("label", "「名称」这一列不能填“清除”，留空即可保持原值。"),
        ("stock_qty", "「库存数量」这一列不能填“清除”，留空即可保持原值。"),
    }
    assert any(
        e["field"] == "business_code" and e["message"] == "「物料编号」这一列为必填项，不能填“清除”。"
        for e in mat_bad["rows"][1]["errors"]
    )

    # 3) 资源不可清空列（人员同时看机上限、状态）拒收“清除”
    op_bad = _upload_preview(
        client,
        f"{API}/imports/operator/preview",
        _csv_bytes(
            (
                column_label("operator", "business_code"),
                column_label("operator", "status"),
                column_label("operator", "max_concurrent_machines"),
            ),
            [["O-SKILL", "清除", "清除"]],
        ),
    )
    assert op_bad["can_confirm"] is False
    assert {(e["field"], e["message"]) for e in op_bad["rows"][0]["errors"]} == {
        ("status", "「状态」这一列不能填“清除”，留空即可保持原值。"),
        ("max_concurrent_machines", "「同时看机上限」这一列不能填“清除”，留空即可保持原值。"),
    }

    # 4) 日历非备注列（类型）拒收“清除”
    cal_bad = _upload_preview(
        client,
        f"{API}/calendar-files/work_calendar/preview",
        _csv_bytes(("日期", "类型"), [["2026-11-10", "清除"]]),
    )
    assert cal_bad["can_confirm"] is False
    assert cal_bad["rows"][0]["errors"][0]["field"] == "day_type"
    assert "“清除”只用来清除备注" in cal_bad["rows"][0]["errors"][0]["message"]


def test_operator_skills_three_states_and_readonly_column_ignored(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    code_col = column_label("operator", "business_code")
    label_col = column_label("operator", "label")
    status_col = column_label("operator", "status")
    skill_col = column_label("operator", "skill_codes")
    decl_col = column_label("operator", "skills_declared")

    # 1) 导出三态核验（CSV & XLSX）：未登记为空白、明确无技能导出“清除”、已有技能导出工种列表；CSV 与 XLSX 原件回导全 unchanged
    op_list = client.get(f"{API}/entities/operator").get_json()
    op_ep = client.post(
        f"{API}/exports/operator/preview",
        json={"selection": "all", "scope": {}, "snapshot_ref": op_list["meta"]["snapshot_ref"]},
    ).get_json()["data"]
    csv_dl = client.get(f"{API}/exports/operator", query_string={"export_ref": op_ep["export_ref"], "format": "csv"})
    assert csv_dl.status_code == 200
    exported_by_code = {r[code_col]: r for r in _parse_csv_dicts(csv_dl.data)}
    assert (exported_by_code["'O-UNDECL"][skill_col], exported_by_code["'O-UNDECL"][decl_col]) == ("", "'否")
    assert (exported_by_code["'O-EMPTY"][skill_col], exported_by_code["'O-EMPTY"][decl_col]) == ("'清除", "'是")
    assert (exported_by_code["'O-SKILL"][skill_col], exported_by_code["'O-SKILL"][decl_col]) == ("'OT1", "'是")

    xlsx_dl = client.get(f"{API}/exports/operator", query_string={"export_ref": op_ep["export_ref"], "format": "xlsx"})
    assert xlsx_dl.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(xlsx_dl.data))
    ws = wb.worksheets[0]
    x_headers = [c.value for c in ws[1]]
    x_by_code = {
        row[code_col]: row for row in (dict(zip(x_headers, [c.value for c in r])) for r in ws.iter_rows(min_row=2))
    }
    assert (x_by_code["O-UNDECL"][skill_col], x_by_code["O-UNDECL"][decl_col]) == (None, "否")
    assert (x_by_code["O-EMPTY"][skill_col], x_by_code["O-EMPTY"][decl_col]) == ("清除", "是")
    assert (x_by_code["O-SKILL"][skill_col], x_by_code["O-SKILL"][decl_col]) == ("OT1", "是")

    expected_unchanged = {("O-UNDECL", "unchanged"), ("O-EMPTY", "unchanged"), ("O-SKILL", "unchanged")}
    for fmt, payload_bytes in (("csv", csv_dl.data), ("xlsx", xlsx_dl.data)):
        rt = _upload_preview(client, f"{API}/imports/operator/preview", payload_bytes, fmt=fmt)
        assert rt["can_confirm"] is True
        assert {(r["business_code"], r["result"]) for r in rt["rows"]} == expected_unchanged

    # 2) 只读列彻底退出业务判定：已有未登记人员在“技能工种编号=清除”时，即使保留“技能已声明（只读）=否”也直接转为明确无技能
    declare_empty_csv = _csv_bytes((code_col, skill_col, decl_col), [["O-UNDECL", "清除", "否"]])
    decl_prev = _upload_preview(client, f"{API}/imports/operator/preview", declare_empty_csv)
    assert {(r["business_code"], r["result"]) for r in decl_prev["rows"]} == {("O-UNDECL", "update")}
    assert decl_prev["rows"][0]["after"]["skills_declared"] is True
    assert decl_prev["rows"][0]["requires_confirmation"] is True
    assert decl_prev["rows"][0]["notes"] == ["该记录已被其他资料使用，或涉及状态、排产资格变更，请核对影响后确认导入。"]
    _confirm_preview(client, f"{API}/imports/operator/confirm", decl_prev, "skills-declare-empty-01")
    with closing(open_test_connection(str(db_path))) as conn:
        assert (
            conn.execute(
                "SELECT skills_declared FROM WorkbenchOperatorProfiles WHERE operator_id='O-UNDECL'"
            ).fetchone()[0]
            == 1
        )
        assert conn.execute("SELECT COUNT(*) FROM OperatorSkill WHERE operator_id='O-UNDECL'").fetchone()[0] == 0

    # 3) 已有技能人员填“清除” -> 清空全部技能并保持 skills_declared=1
    clear_skill_csv = _csv_bytes((code_col, skill_col), [["O-SKILL", "清除"]])
    cs_prev = _upload_preview(client, f"{API}/imports/operator/preview", clear_skill_csv)
    assert {(r["business_code"], r["result"]) for r in cs_prev["rows"]} == {("O-SKILL", "update")}
    _confirm_preview(client, f"{API}/imports/operator/confirm", cs_prev, "skills-clear-existing-01")
    with closing(open_test_connection(str(db_path))) as conn:
        assert (
            conn.execute(
                "SELECT skills_declared FROM WorkbenchOperatorProfiles WHERE operator_id='O-SKILL'"
            ).fetchone()[0]
            == 1
        )
        assert conn.execute("SELECT COUNT(*) FROM OperatorSkill WHERE operator_id='O-SKILL'").fetchone()[0] == 0

    # 4) 新增人员三态：留空为未登记、填“清除”为明确无技能、填工种为有技能（只读列填“是/否”均不干扰），且核实 Operators 主表真实落库
    new_ops_csv = _csv_bytes(
        (code_col, label_col, status_col, skill_col, decl_col),
        [
            ["O-NEW-UNDECL", "新未登记", "在岗", "", "是"],
            ["O-NEW-EMPTY", "新明确无技能", "在岗", "清除", "否"],
            ["O-NEW-SKILL", "新有技能", "在岗", "OT1", "否"],
        ],
    )
    new_prev = _upload_preview(client, f"{API}/imports/operator/preview", new_ops_csv)
    assert {(r["business_code"], r["result"]) for r in new_prev["rows"]} == {
        ("O-NEW-UNDECL", "new"),
        ("O-NEW-EMPTY", "new"),
        ("O-NEW-SKILL", "new"),
    }
    by_new_code = {r["business_code"]: r for r in new_prev["rows"]}
    assert by_new_code["O-NEW-UNDECL"]["after"]["skills_declared"] is False
    assert by_new_code["O-NEW-EMPTY"]["after"]["skills_declared"] is True
    assert by_new_code["O-NEW-SKILL"]["after"]["skills_declared"] is True
    _confirm_preview(client, f"{API}/imports/operator/confirm", new_prev, "skills-new-boundary-01")
    with closing(open_test_connection(str(db_path))) as conn:
        created_ops = {
            row[0]
            for row in conn.execute(
                "SELECT operator_id FROM Operators WHERE operator_id IN ('O-NEW-UNDECL', 'O-NEW-EMPTY', 'O-NEW-SKILL')"
            ).fetchall()
        }
        assert created_ops == {"O-NEW-UNDECL", "O-NEW-EMPTY", "O-NEW-SKILL"}
        undecl_row = conn.execute(
            "SELECT skills_declared FROM WorkbenchOperatorProfiles WHERE operator_id='O-NEW-UNDECL'"
        ).fetchone()
        assert undecl_row is None or undecl_row[0] == 0
        empty_row = conn.execute(
            "SELECT skills_declared FROM WorkbenchOperatorProfiles WHERE operator_id='O-NEW-EMPTY'"
        ).fetchone()
        assert empty_row is not None and empty_row[0] == 1
        skill_row = conn.execute(
            "SELECT skills_declared FROM WorkbenchOperatorProfiles WHERE operator_id='O-NEW-SKILL'"
        ).fetchone()
        assert skill_row is not None and skill_row[0] == 1
        assert [
            r[0]
            for r in conn.execute("SELECT op_type_id FROM OperatorSkill WHERE operator_id='O-NEW-SKILL'").fetchall()
        ] == ["OT1"]


def test_material_on_hand_no_false_low_stock_and_master_overview_issues_csv_contract(env: Tuple[Any, Path]) -> None:
    client, db_path = env

    # 1) 有库存（on_hand_qty=10）及零库存（0）物料查询结果 issues == []，不再产生假低库存警告
    for code, expected_qty in (("MAT-1", 10.0), ("MAT-0", 0.0)):
        ref = _ref(db_path, "material", code)
        detail = client.get(f"{API}/entities/material/{ref}").get_json()["data"]
        assert detail["fields"]["stock_qty"] == expected_qty
        assert detail["issues"] == []

    listed = client.get(f"{API}/entities/material").get_json()["data"]
    by_code = {item["business_code"]: item for item in listed["entities"]}
    assert by_code["MAT-1"]["issues"] == []
    assert by_code["MAT-0"]["issues"] == []

    # 2) MasterOverview：MAT-1 零待维护项；issues 视图有真实待维护项（MAT-MISS 缺规格/单位等），CSV 导出恰为 6 列且不含英文规则码
    mat_overview = client.get(
        f"{API}/master-overview",
        query_string={"scope": json.dumps({"view": "entities", "domain": "material"})},
    )
    assert mat_overview.status_code == 200, mat_overview.get_json()
    mat_rows = {row["business_code"]: row for row in mat_overview.get_json()["data"]["rows"]}
    assert mat_rows["MAT-1"]["issue_count"] == 0 and mat_rows["MAT-1"]["status"] == "checked"
    assert mat_rows["MAT-MISS"]["issue_count"] >= 2

    issues_scope = json.dumps({"view": "issues"})
    issues_resp = client.get(f"{API}/master-overview", query_string={"scope": issues_scope})
    assert issues_resp.status_code == 200, issues_resp.get_json()
    issues_json = issues_resp.get_json()
    assert issues_json["data"]["page"]["total"] >= 2
    snap = issues_json["meta"]["snapshot_ref"]

    export_resp = client.get(
        f"{API}/master-overview/export",
        query_string={"scope": issues_scope, "snapshot_ref": snap},
    )
    assert export_resp.status_code == 200
    csv_rows = list(csv.reader(StringIO(export_resp.data.decode("utf-8-sig"))))
    assert len(csv_rows) >= 3
    headers, body = csv_rows[0], csv_rows[1:]
    assert headers == ["资料类别", "编号", "名称", "待维护项", "当前记录", "维护建议"]
    assert len(headers) == 6
    for row in body:
        assert len(row) == 6
        for idx, cell in enumerate(row):
            if idx == 1:
                continue  # 编号列是业务编码，非规则码
            assert _ENGLISH_RULE_CODE_RE.search(cell) is None, f"Unexpected English rule code in cell: {cell!r}"


def _build_chartsheet_first_xlsx(headers: Tuple[str, ...], row_values: List[Any]) -> bytes:
    """用 openpyxl 原生 API 构造首张标签为图表页、第二张标签为含未缓存公式的工作簿。"""
    wb = openpyxl.Workbook()
    ws = wb.worksheets[0]
    ws.title = "数据表"
    ws.append(list(headers))
    ws.append(row_values)
    chart = BarChart()
    chart.add_data(Reference(ws, min_col=3, min_row=2, max_row=2))
    wb.create_chartsheet("图表", 0).add_chart(chart)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def test_preview_retained_refresh_vs_prune_and_chartsheet_first_xlsx(env: Tuple[Any, Path]) -> None:
    client, db_path = env

    # 1) 首次剔错进入保留源；第二轮产生新错后，用该错误票再 refresh 仍保 [(2,1),(4,0)]，再 prune 得 [(4,0)]
    csv_bytes = _csv_bytes(
        ("物料编号", "名称", "单位"), [["MAT-1", "", "清除"], ["MAT-BAD", "", "kg"], ["MAT-0", "", "kg"]]
    )
    initial = _upload_preview(client, f"{API}/imports/material/preview", csv_bytes)
    assert initial["can_confirm"] is False
    assert [r["business_code"] for r in initial["rows"]] == ["MAT-1", "MAT-BAD", "MAT-0"]

    bad_action = client.post(
        f"{API}/imports/material/preview-retained",
        json={"preview_ref": initial["preview_ref"], "action": "unknown"},
    )
    assert bad_action.status_code == 400 and bad_action.get_json()["error"]["code"] == "invalid_input"

    pruned = client.post(
        f"{API}/imports/material/preview-retained",
        json={"preview_ref": initial["preview_ref"], "action": "prune"},
    ).get_json()["data"]
    assert pruned["can_confirm"] is True
    assert [(r["row"], r["business_code"]) for r in pruned["rows"]] == [(2, "MAT-1"), (4, "MAT-0")]

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity) VALUES ('B-MAT-LOCK', 'P1', '主轴', 1)"
        )
        conn.execute(
            "INSERT INTO BatchMaterials(batch_id, material_id, required_qty, ready_status) "
            "VALUES ('B-MAT-LOCK', 'MAT-1', 1.0, 'no')"
        )
        conn.commit()

    refreshed = client.post(
        f"{API}/imports/material/preview-retained",
        json={"preview_ref": pruned["preview_ref"], "action": "refresh"},
    ).get_json()["data"]
    assert refreshed["can_confirm"] is False
    assert [(r["row"], len(r["errors"])) for r in refreshed["rows"]] == [(2, 1), (4, 0)]

    refreshed_again = client.post(
        f"{API}/imports/material/preview-retained",
        json={"preview_ref": refreshed["preview_ref"], "action": "refresh"},
    ).get_json()["data"]
    assert refreshed_again["can_confirm"] is False
    assert [(r["row"], len(r["errors"])) for r in refreshed_again["rows"]] == [(2, 1), (4, 0)]

    pruned_second = client.post(
        f"{API}/imports/material/preview-retained",
        json={"preview_ref": refreshed_again["preview_ref"], "action": "prune"},
    ).get_json()["data"]
    assert pruned_second["can_confirm"] is True
    assert [(r["row"], len(r["errors"])) for r in pruned_second["rows"]] == [(4, 0)]

    # 2) M03：首张标签为 /chartsheet、第二张标签为 /worksheet 时命中未缓存公式格；并复用该全错来源验剔空保护 422
    xlsx_bytes = _build_chartsheet_first_xlsx(("物料编号", "名称", "库存数量"), ["MAT-FORMULA", "公式料", "=1+1"])
    formula_prev = _upload_preview(client, f"{API}/imports/material/preview", xlsx_bytes, fmt="xlsx")
    assert formula_prev["can_confirm"] is False and formula_prev["rows"][0]["business_code"] == "MAT-FORMULA"
    assert any(err["message"] == UNCACHED_FORMULA_MESSAGE for err in formula_prev["rows"][0]["errors"])
    assert (
        client.post(
            f"{API}/imports/material/preview-retained",
            json={"preview_ref": formula_prev["preview_ref"], "action": "prune"},
        ).status_code
        == 422
    )


def test_seven_file_import_families_log_once_per_commit_and_skip_replay_or_unchanged(env: Tuple[Any, Path]) -> None:
    client, db_path = env

    def _op_logs() -> List[Dict[str, Any]]:
        with closing(open_test_connection(str(db_path))) as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT module, action, target_type, target_id, operator, detail FROM OperationLogs ORDER BY id"
                ).fetchall()
            ]

    # 1) 物料（MAT-1 修改、MAT-0 原样 -> changed_rows=1, total_rows=2）
    mat_prev = _upload_preview(
        client,
        f"{API}/imports/material/preview",
        _csv_bytes(("物料编号", "备注"), [["MAT-1", "日志备注"], ["MAT-0", "零库存备注"]]),
    )
    _confirm_preview(client, f"{API}/imports/material/confirm", mat_prev, "audit-mat-commit-0001")
    # 幂等重放不重复写日志
    _confirm_preview(client, f"{API}/imports/material/confirm", mat_prev, "audit-mat-commit-0001")
    # 无改动确认（unchanged）不写日志
    mat_same = _upload_preview(
        client, f"{API}/imports/material/preview", _csv_bytes(("物料编号", "备注"), [["MAT-1", "日志备注"]])
    )
    res_same = _confirm_preview(client, f"{API}/imports/material/confirm", mat_same, "audit-mat-unchanged-001")
    assert res_same["result"] == "unchanged"

    # 2) 资源（设备）
    _import_commit(
        client,
        f"{API}/imports/machine",
        _csv_bytes(
            (column_label("machine", "business_code"), column_label("machine", "remark")), [["M1", "设备日志备注"]]
        ),
        "audit-mach-commit-001",
    )

    # 3) 工艺（路线）
    _import_commit(
        client,
        f"{API}/process-files/route",
        _csv_bytes(("图号", "备注"), [["P1", "工艺日志备注"]]),
        "audit-route-commit-01",
    )

    # 4) 批次（XLSX）
    batch_list = client.get(f"{API}/entities/batch").get_json()
    batch_tpl = client.get(f"{API}/entities/batch/template").data
    wb = openpyxl.load_workbook(BytesIO(batch_tpl))
    ws = wb.worksheets[0]
    headers = [c.value for c in ws[1]]
    row_map = {"批次号": "B-LOG-01", "图号": "P1", "数量": 5}
    ws.append([row_map.get(h) for h in headers])
    batch_buf = BytesIO()
    wb.save(batch_buf)
    b_prev_resp = client.post(
        f"{API}/entities/batch/import-preview",
        data={
            "file": (BytesIO(batch_buf.getvalue()), "batches.xlsx"),
            "mode": "append",
            "scope": json.dumps({}),
            "snapshot_ref": batch_list["meta"]["snapshot_ref"],
        },
        content_type="multipart/form-data",
    )
    assert b_prev_resp.status_code == 200, b_prev_resp.get_json()
    _confirm_preview(
        client, f"{API}/entities/batch/import-confirm", b_prev_resp.get_json()["data"], "audit-batch-commit-01"
    )

    # 5) 可操作设备关系
    _import_commit(
        client,
        f"{API}/relation-files/operator_machine",
        _csv_bytes(("工号", "设备编号", "技能等级", "主操设备"), [["O-SKILL", "M1", "熟练", "是"]]),
        "audit-rel-commit-0001",
    )

    # 6) 工作日历
    wc_tpl = client.get(f"{API}/calendar-files/work_calendar/template", query_string={"format": "csv"}).data
    wc_headers = tuple(next(csv.reader(StringIO(wc_tpl.decode("utf-8-sig")))))
    _import_commit(
        client,
        f"{API}/calendar-files/work_calendar",
        _csv_bytes(wc_headers, [["2026-11-12", "工作日", "08:00", "16:00", "100", "是", "是", "日历日志"]]),
        "audit-wc-commit-00001",
    )

    # 7) 个人日历
    oc_tpl = client.get(f"{API}/calendar-files/operator_calendar/template", query_string={"format": "csv"}).data
    oc_headers = tuple(next(csv.reader(StringIO(oc_tpl.decode("utf-8-sig")))))
    _import_commit(
        client,
        f"{API}/calendar-files/operator_calendar",
        _csv_bytes(oc_headers, [["O-SKILL", "2026-11-12", "工作日", "08:00", "16:00", "100", "是", "是", "个人日志"]]),
        "audit-oc-commit-00001",
    )

    logs = _op_logs()
    expected_pairs = [
        ("material", "import_material"),
        ("equipment", "import_machine"),
        ("process", "import_route"),
        ("batch", "import_batch"),
        ("personnel", "import_operator_machine"),
        ("calendar", "import_work_calendar"),
        ("calendar", "import_operator_calendar"),
    ]
    assert [(item["module"], item["action"]) for item in logs] == expected_pairs
    for idx, item in enumerate(logs):
        assert item["operator"] is None and item["target_id"]
        detail = json.loads(item["detail"])
        assert (detail["changed_rows"], detail["total_rows"]) == ((1, 2) if idx == 0 else (1, 1))
        summary = operation_log_summary(item["module"], item["action"])
        assert "其他模块" not in summary and "其他操作" not in summary


def test_upload_413_file_too_large_and_business_code_error_preservation(
    env: Tuple[Any, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from web.routes.workbench import batch_files, execution_files

    client, _ = env
    app = client.application

    # 1) 物料/批次/报工三路真实单文件超限统一返回 413 file_too_large（三路互斥上限 64/40/32，分别传 65/41/33 字节锁各自 limit）
    monkeypatch.setitem(app.config, "EXCEL_MAX_UPLOAD_BYTES", 64)
    monkeypatch.setattr(batch_files, "MAX_BYTES", 40)
    monkeypatch.setattr(execution_files, "BYTE_LIMIT", 32)
    batch_snap = client.get(f"{API}/entities/batch").get_json()["meta"]["snapshot_ref"]
    for url, form in (
        (
            f"{API}/imports/material/preview",
            {"file": (BytesIO(b"a" * 65), "big.csv"), "format": "csv", "mode": "upsert"},
        ),
        (
            f"{API}/entities/batch/import-preview",
            {"file": (BytesIO(b"a" * 41), "big.xlsx"), "mode": "append", "scope": "{}", "snapshot_ref": batch_snap},
        ),
        (f"{API}/execution/files/preview", {"file": (BytesIO(b"a" * 33), "big.xlsx")}),
    ):
        over = client.post(url, data=form, content_type="multipart/form-data")
        assert over.status_code == 413 and over.get_json()["error"]["code"] == "file_too_large", url

    # 2) MAX_CONTENT_LENGTH 触发整包超限（仅 1 字节文件，确保不命中单文件上限而只命中整包上限）返回 413 file_too_large
    monkeypatch.setitem(app.config, "MAX_CONTENT_LENGTH", 64)
    over_body = client.post(
        f"{API}/imports/material/preview",
        data={"file": (BytesIO(b"b"), "tiny.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert over_body.status_code == 413 and over_body.get_json()["error"]["code"] == "file_too_large"

    # 3) normalize_read_failure 绝不覆盖已有 413 专用错误码信封
    with app.test_request_context(f"{API}/imports/material/preview"):
        from web.api_responses import failure as api_failure
        from web.routes.workbench.pages import normalize_read_failure

        for preserved_code in ("query_too_large", "export_too_large", "candidate_capacity_exceeded"):
            kept = normalize_read_failure(api_failure(preserved_code, "超出上限。", 413))
            assert kept.status_code == 413 and kept.get_json()["error"]["code"] == preserved_code

    # 4) M12 后端：含业务编码的中文报错原样保真；纯英文、无同名 field 的系统内部字段、精确字段名与路径继续拦截
    for kept_msg in (
        "批次 BATCH_01 不存在",
        "批次 batch_01 已结案",
        "设备 CNC_01 已停用",
        "零件 PART.01 未维护",
        "零件 part.01 未维护",
        "规格 100/A 不匹配",
    ):
        assert user_visible_app_error_message(BusinessError(ErrorCode.NOT_FOUND, kept_msg)) == kept_msg
        assert user_visible_app_error_message(ValidationError(kept_msg, field="batch_id")) == kept_msg
    assert user_visible_app_error_message(ValidationError("物料 valid 不可用", field="id")) == "物料 valid 不可用"
    assert "id" not in user_visible_app_error_message(ValidationError("字段id不能为空", field="id"))
    assert "expected_state_revision" not in user_visible_app_error_message(
        BusinessError(ErrorCode.SCHEDULE_CONFLICT, "参数 expected_state_revision 已过期")
    )
    assert "database is locked" not in user_visible_app_error_message(
        BusinessError(ErrorCode.DB_QUERY_ERROR, "database is locked")
    )
    assert "/etc/passwd" not in user_visible_app_error_message(
        BusinessError(ErrorCode.NOT_FOUND, "无法读取 /etc/passwd")
    )
