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

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_field_report_file import HEADERS as FIELD_REPORT_HEADERS
from core.models.workbench_resource_file import column_label
from core.services.workbench.execution.field_report_files_codec import decode_reports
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
            "INSERT INTO Machines(machine_id, name, category, status, remark, team_id, created_at, updated_at) "
            "VALUES ('M1', '数控车1', 'precision', 'active', '旧设备备注', 'T1', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'OT1')")
        conn.execute("INSERT INTO WorkbenchMachineGroupMembers(machine_id, group_id) VALUES ('M1', 'MG1')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, team_id, created_at, updated_at) VALUES "
            "('O-UNDECL', '未登记员', 'active', 1, '旧人员备注', 'T1', ?, ?), "
            "('O-EMPTY', '无技能员', 'active', 1, '', 'T1', ?, ?), "
            "('O-SKILL', '有技能员', 'active', 1, '有技能备注', 'T1', ?, ?)",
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


def test_clearable_columns_clear_keep_and_escape_roundtrip_across_all_a_class_files(env: Tuple[Any, Path]) -> None:
    client, db_path = env

    # 1) 物料：已有值填“清除”清空为 None，空白格保持原值，\清除 落库为字面量“清除”并可导出/回导往返保真（CSV + XLSX）
    mat_csv = _csv_bytes(
        ("物料编号", "规格", "单位", "备注"),
        [["MAT-1", "清除", "", r"\清除"]],
    )
    mat_prev = _upload_preview(client, f"{API}/imports/material/preview", mat_csv)
    _confirm_preview(client, f"{API}/imports/material/confirm", mat_prev, "clear-proto-mat-01")

    mat_ref = _ref(db_path, "material", "MAT-1")
    mat_detail = client.get(f"{API}/entities/material/{mat_ref}").get_json()["data"]
    assert mat_detail["fields"]["spec"] is None
    assert mat_detail["fields"]["unit"] == "kg"
    assert mat_detail["fields"]["remark"] == "清除"

    mat_list = client.get(f"{API}/entities/material").get_json()
    mat_ep = client.post(
        f"{API}/exports/material/preview",
        json={"selection": "all", "scope": {}, "snapshot_ref": mat_list["meta"]["snapshot_ref"]},
    ).get_json()["data"]
    for fmt in ("csv", "xlsx"):
        dl = client.get(f"{API}/exports/material", query_string={"export_ref": mat_ep["export_ref"], "format": fmt})
        assert dl.status_code == 200
        if fmt == "csv":
            rows = _parse_csv_dicts(dl.data)
            mat1 = next(r for r in rows if r["物料编号"] == "'MAT-1")
            assert mat1["规格"] == "'清除"
            assert mat1["单位"] == "'kg"
            assert mat1["备注"] == r"'\清除"
        else:
            wb = openpyxl.load_workbook(BytesIO(dl.data))
            ws = wb.worksheets[0]
            headers = [cell.value for cell in ws[1]]
            xlsx_rows = [dict(zip(headers, [cell.value for cell in row])) for row in ws.iter_rows(min_row=2)]
            mat1 = next(r for r in xlsx_rows if r["物料编号"] == "MAT-1")
            assert mat1["规格"] == "清除"
            assert mat1["单位"] == "kg"
            assert mat1["备注"] == r"\清除"
        rt_prev = _upload_preview(client, f"{API}/imports/material/preview", dl.data, fmt=fmt)
        assert rt_prev["can_confirm"] is True
        assert {(r["business_code"], r["result"]) for r in rt_prev["rows"]} == {
            ("MAT-1", "unchanged"),
            ("MAT-0", "unchanged"),
            ("MAT-MISS", "unchanged"),
        }

    # 2) 资源（设备 + 外协工种）：设备组编号清空为 None、名称留空保持、备注 \清除 往返保真；工种外协周期策略清空
    mach_headers = tuple(column_label("machine", k) for k in ("business_code", "label", "group_code", "remark"))
    mach_csv = _csv_bytes(mach_headers, [["M1", "", "清除", r"\清除"]])
    mach_prev = _upload_preview(client, f"{API}/imports/machine/preview", mach_csv)
    _confirm_preview(client, f"{API}/imports/machine/confirm", mach_prev, "clear-proto-mach-01")

    m1_ref = _ref(db_path, "machine", "M1")
    m1_detail = client.get(f"{API}/entities/machine/{m1_ref}").get_json()["data"]
    assert m1_detail["label"] == "数控车1"
    assert m1_detail["fields"]["remark"] == "清除"
    with closing(open_test_connection(str(db_path))) as conn:
        assert (
            conn.execute("SELECT group_id FROM WorkbenchMachineGroupMembers WHERE machine_id='M1'").fetchone() is None
        )

    mach_list = client.get(f"{API}/entities/machine").get_json()
    mach_ep = client.post(
        f"{API}/exports/machine/preview",
        json={"selection": "all", "scope": {}, "snapshot_ref": mach_list["meta"]["snapshot_ref"]},
    ).get_json()["data"]
    mach_dl = client.get(f"{API}/exports/machine", query_string={"export_ref": mach_ep["export_ref"], "format": "csv"})
    assert mach_dl.status_code == 200
    m1_exported = next(
        r for r in _parse_csv_dicts(mach_dl.data) if r[column_label("machine", "business_code")] == "'M1"
    )
    assert m1_exported[column_label("machine", "group_code")] == "'清除"
    assert m1_exported[column_label("machine", "remark")] == r"'\清除"
    mach_rt = _upload_preview(client, f"{API}/imports/machine/preview", mach_dl.data)
    assert mach_rt["can_confirm"] is True and [r["result"] for r in mach_rt["rows"]] == ["unchanged"]

    ot_headers = tuple(column_label("op_type", k) for k in ("business_code", "default_merge_mode", "remark"))
    ot_csv = _csv_bytes(ot_headers, [["OT-EXT", "清除", ""]])
    ot_prev = _upload_preview(client, f"{API}/imports/op_type/preview", ot_csv, extra={"category": "external"})
    _confirm_preview(client, f"{API}/imports/op_type/confirm", ot_prev, "clear-proto-ot-01")
    with closing(open_test_connection(str(db_path))) as conn:
        assert (
            conn.execute("SELECT default_merge_mode FROM WorkbenchOpTypePolicies WHERE op_type_id='OT-EXT'").fetchone()
            is None
        )
        assert conn.execute("SELECT remark FROM OpTypes WHERE op_type_id='OT-EXT'").fetchone()[0] == "旧外协备注"

    # 3) 工艺路线文件：备注清空为 None、名称与路线留空保持、\清除 落库与导出/回导往返保真
    route_clear = _csv_bytes(("图号", "名称", "工艺路线", "备注"), [["P1", "", "", "清除"]])
    r_prev1 = _upload_preview(client, f"{API}/process-files/route/preview", route_clear)
    _confirm_preview(client, f"{API}/process-files/route/confirm", r_prev1, "clear-proto-route-01")
    with closing(open_test_connection(str(db_path))) as conn:
        p1_row = conn.execute("SELECT part_name, route_raw, remark FROM Parts WHERE part_no='P1'").fetchone()
        assert (p1_row["part_name"], p1_row["route_raw"], p1_row["remark"]) == ("主轴", "10: 车削", None)

    route_lit = _csv_bytes(("图号", "备注"), [["P1", r"\清除"]])
    r_prev2 = _upload_preview(client, f"{API}/process-files/route/preview", route_lit)
    _confirm_preview(client, f"{API}/process-files/route/confirm", r_prev2, "clear-proto-route-02")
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
    p_ep = p_ep_resp.get_json()["data"]
    p_dl = client.get(f"{API}/process-files/route/export", query_string={"export_ref": p_ep["export_ref"]})
    assert p_dl.status_code == 200, p_dl.get_json()
    p1_exported = next(r for r in _parse_csv_dicts(p_dl.data) if r["图号"] == "'P1")
    assert p1_exported["备注"] == r"'\清除"
    p_rt = _upload_preview(client, f"{API}/process-files/route/preview", p_dl.data)
    assert p_rt["can_confirm"] is True and [r["result"] for r in p_rt["rows"]] == ["unchanged"]

    # 4) 全局工作日历文件：备注清空为 None、其它列留空保持、\清除 落库与导出/回导往返保真
    tpl = client.get(f"{API}/calendar-files/work_calendar/template", query_string={"format": "csv"})
    assert tpl.status_code == 200
    cal_headers = tuple(next(csv.reader(StringIO(tpl.data.decode("utf-8-sig")))))
    cal_seed = _csv_bytes(cal_headers, [["2026-11-10", "工作日", "08:00", "16:00", "100", "是", "是", "旧日历备注"]])
    _confirm_preview(
        client,
        f"{API}/calendar-files/work_calendar/confirm",
        _upload_preview(client, f"{API}/calendar-files/work_calendar/preview", cal_seed),
        "clear-proto-cal-01",
    )
    cal_clear = _csv_bytes(("日期", "备注"), [["2026-11-10", "清除"]])
    _confirm_preview(
        client,
        f"{API}/calendar-files/work_calendar/confirm",
        _upload_preview(client, f"{API}/calendar-files/work_calendar/preview", cal_clear),
        "clear-proto-cal-02",
    )
    with closing(open_test_connection(str(db_path))) as conn:
        assert conn.execute("SELECT remark FROM WorkCalendar WHERE date='2026-11-10'").fetchone()[0] is None

    cal_lit = _csv_bytes(("日期", "备注"), [["2026-11-10", r"\清除"]])
    _confirm_preview(
        client,
        f"{API}/calendar-files/work_calendar/confirm",
        _upload_preview(client, f"{API}/calendar-files/work_calendar/preview", cal_lit),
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
    c_exported = next(r for r in _parse_csv_dicts(cal_dl.data) if r["日期"] == "'2026-11-10")
    assert c_exported["备注"] == r"'\清除"
    cal_rt = _upload_preview(client, f"{API}/calendar-files/work_calendar/preview", cal_dl.data)
    assert cal_rt["can_confirm"] is True and [r["result"] for r in cal_rt["rows"]] == ["unchanged"]


def test_zero_legacy_compatibility_and_conflict_family_escaping(env: Tuple[Any, Path]) -> None:
    client, db_path = env

    # 1) \N 不再触发清空，而是按字面量原样落库并原样导出；普通反斜杠路径不被双写，\清除 / \\清除 冲突族精确往返
    mat_literal_csv = _csv_bytes(("物料编号", "规格", "单位", "备注"), [["MAT-0", r"\N", r"C:\bin", r"\\清除"]])
    mat_prev = _upload_preview(client, f"{API}/imports/material/preview", mat_literal_csv)
    _confirm_preview(client, f"{API}/imports/material/confirm", mat_prev, "literal-backslash-mat-01")
    with closing(open_test_connection(str(db_path))) as conn:
        spec, unit, remark = conn.execute(
            "SELECT spec, unit, remark FROM Materials WHERE material_id='MAT-0'"
        ).fetchone()
        assert (spec, unit, remark) == (r"\N", r"C:\bin", r"\清除")

    mat_list = client.get(f"{API}/entities/material").get_json()
    mat_ep = client.post(
        f"{API}/exports/material/preview",
        json={"selection": "all", "scope": {}, "snapshot_ref": mat_list["meta"]["snapshot_ref"]},
    ).get_json()["data"]
    mat_dl = client.get(f"{API}/exports/material", query_string={"export_ref": mat_ep["export_ref"], "format": "csv"})
    assert mat_dl.status_code == 200
    mat0 = next(r for r in _parse_csv_dicts(mat_dl.data) if r["物料编号"] == "'MAT-0")
    assert (mat0["规格"], mat0["单位"], mat0["备注"]) == (r"'\N", r"'C:\bin", r"'\\清除")
    mat_rt = _upload_preview(client, f"{API}/imports/material/preview", mat_dl.data)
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

    op_list = client.get(f"{API}/entities/operator").get_json()
    op_ep = client.post(
        f"{API}/exports/operator/preview",
        json={"selection": "all", "scope": {}, "snapshot_ref": op_list["meta"]["snapshot_ref"]},
    ).get_json()["data"]
    op_dl = client.get(f"{API}/exports/operator", query_string={"export_ref": op_ep["export_ref"], "format": "csv"})
    assert op_dl.status_code == 200
    o_skill_row = next(
        r for r in _parse_csv_dicts(op_dl.data) if r[column_label("operator", "business_code")] == "'O-SKILL"
    )
    assert o_skill_row[column_label("operator", "skill_codes")] == r"'\清除"
    op_rt = _upload_preview(client, f"{API}/imports/operator/preview", op_dl.data)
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
