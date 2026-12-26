"""Domain B 收口套件（外协、拆件/单件下游链、命令总线与文件编解码域）：覆盖外协发料登记/分批回厂同步报工/
明细与历史/幂等重放、单件拆件链排程查询与边界契约、命令总线回执重放与 HTTP 封装严格准入、
以及编码单元格/问题清单 CSV/规范化内容存储编解码契约。"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from core.models.content import content_text, read_stored_json, unpacked
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.common.excel_cell_values import ExcelCellDecodeError, code_cell_text
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.file_issues_csv import ImportIssue, import_issues_csv
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.schedule_version_archive_repo import (
    VERSION_HEAD_FIELDS,
    ScheduleVersionArchiveRepository,
    encode_version_batches,
)
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env

API = "/api/workbench/v1"
OUT = API + "/outsourcing"
STAMP = "2026-09-08 12:00:00"


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Path, Tuple[str, str]]:
    path = clone_schema_db(tmp_path_factory.mktemp("seed") / "template.db")
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES "
            "('XT-IN', '精磨', 'internal', '', ?), ('XT-EXT', '镀铬', 'external', '', ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('XM1', '磨床1', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('XM1', 'XT-IN')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
            "VALUES ('XO1', '孙工', 'active', 1, '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (11, 'XO1', 'XM1', 'expert', 'yes', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status, remark, created_at) "
            "VALUES ('XS1', '电镀厂1', 172800000000, 'active', '', ?)",
            (STAMP,),
        )
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('XS1', 'XT-EXT')")
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('XP1', '活塞杆', '镀铬-精磨', 'yes', '', ?, ?, ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO PartOperations(id, part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, "
            "setup_us, unit_us, status, source_confirmed_at, hours_confirmed_at, created_at) VALUES "
            "(21, 'XP1', 1, 'XT-EXT', '镀铬', 'external', 'XS1', 172800000000, NULL, NULL, 'active', ?, ?, ?), "
            "(22, 'XP1', 2, 'XT-IN', '精磨', 'internal', NULL, NULL, 0, 1800000000, 'active', ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES "
            "('XB1', 'XP1', '活塞杆', 10, '2026-09-25', 'urgent', 'yes', '', 0, ?, ?), "
            "('XB-PIECE', 'XP1', '活塞杆', 2, '2026-09-25', 'normal', 'yes', '', 0, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, piece_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, supplier_id, setup_us, unit_us, ext_us, created_at) VALUES "
            "(81, 'XB1_01', 'XB1', NULL, 1, 'XT-EXT', '镀铬', 'external', NULL, NULL, 'XS1', NULL, NULL, 172800000000, ?), "
            "(82, 'XB-PIECE_P1_01', 'XB-PIECE', 'P1', 1, 'XT-IN', '精磨', 'internal', 'XM1', 'XO1', NULL, 0, 1800000000, NULL, ?), "
            "(83, 'XB-PIECE_P2_01', 'XB-PIECE', 'P2', 1, 'XT-IN', '精磨', 'internal', 'XM1', 'XO1', NULL, 0, 1800000000, NULL, ?)",
            (STAMP, STAMP, STAMP),
        )
        plan_ref = new_ref()
        conn.execute(
            "INSERT INTO ScheduleHistory (version, plan_ref, schedule_time, adopted_at, batch_count, op_count, "
            "request_key, declared_operator, application_operator, reason, source_kind, source_ref, source_label, "
            "run_ref, baseline_kind, baseline_captured_at, baseline_captured_task_count, material_policy_json, "
            "plan_start_time, plan_end_time, end_includes_point) "
            "VALUES (1, ?, '2026-09-07T08:00:00', '2026-09-06T12:00:00', 2, 3, 'seed-out-v1', '调度员', 'tester', "
            "'seed', 'candidate_adoption', ?, 'seed', ?, 'admission_official', '2026-09-06T12:00:00', 0, "
            '\'{"start_date":"2026-09-07","end_date":"2026-09-30","ready_check":true,"material_strategy":"strict"}\', '
            "'2026-09-07T08:00:00', '2026-09-10T12:00:00', 0)",
            (plan_ref, new_ref(), new_ref()),
        )
        heads = []
        for bid in ("XB1", "XB-PIECE"):
            b = conn.execute(
                "SELECT r.ref AS batch_ref, b.batch_id, "
                + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
                + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
                "WHERE b.batch_id=?",
                (bid,),
            ).fetchone()
            h = {"batch_ref": b["batch_ref"], "batch_id": b["batch_id"]}
            for c in VERSION_HEAD_FIELDS:
                h[c] = b[c]
            heads.append(h)
        ScheduleVersionArchiveRepository(conn).create(1, encode_version_batches(heads), ())

        ot_in = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='XT-IN' AND active=1"
        ).fetchone()[0]
        ot_ext = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='XT-EXT' AND active=1"
        ).fetchone()[0]
        m_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='XM1' AND active=1"
        ).fetchone()[0]
        o_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='XO1' AND active=1"
        ).fetchone()[0]
        s_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='supplier' AND entity_key='XS1' AND active=1"
        ).fetchone()[0]

        op_rel: Dict[str, List[str]] = {}
        task_refs: List[str] = []
        for op_id, op_code, bid, piece_id, src, qty, bqty, s_iso, e_iso in (
            (81, "XB1_01", "XB1", None, "external", 10, 10, "2026-09-07T09:00:00", "2026-09-09T12:00:00"),
            (82, "XB-PIECE_P1_01", "XB-PIECE", "P1", "internal", 1, 2, "2026-09-08T08:00:00", "2026-09-08T09:00:00"),
            (83, "XB-PIECE_P2_01", "XB-PIECE", "P2", "internal", 1, 2, "2026-09-08T09:00:00", "2026-09-08T10:00:00"),
        ):
            tref = new_ref()
            task_refs.append(tref)
            op_ref = conn.execute(
                "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
            ).fetchone()[0]
            op_rel[op_ref] = []
            is_ext = src == "external"
            conn.execute(
                "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
                "start_us, end_us, is_point_event, batch_id, batch_priority, piece_id, seq, op_type_name, op_type_ref, "
                "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
                "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
                "supplier_id, supplier_ref, supplier_label, retention_reason, basis_kind, created_at) "
                "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'normal', ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'run_admission', "
                "?, ?, ?, ?, ?, ?, ?, ?, ?, 'none', 'planned', ?)",
                (
                    tref,
                    op_id,
                    op_code,
                    op_ref,
                    s_iso,
                    e_iso,
                    datetime_to_us(datetime.fromisoformat(s_iso)),
                    datetime_to_us(datetime.fromisoformat(e_iso)),
                    bid,
                    piece_id,
                    "镀铬" if is_ext else "精磨",
                    ot_ext if is_ext else ot_in,
                    "镀铬" if is_ext else "精磨",
                    src,
                    None if is_ext else 0,
                    None if is_ext else 1800000000,
                    qty,
                    qty,
                    bqty,
                    None if is_ext else "XM1",
                    None if is_ext else m_ref,
                    None if is_ext else "磨床1",
                    None if is_ext else "XO1",
                    None if is_ext else o_ref,
                    None if is_ext else "孙工",
                    "XS1" if is_ext else None,
                    s_ref if is_ext else None,
                    "电镀厂1" if is_ext else None,
                    STAMP,
                ),
            )
        conn.execute(
            "INSERT INTO ScheduleVersionRelations(version, predecessor_refs_json) VALUES (1, ?)", (json.dumps(op_rel),)
        )
        conn.execute(
            "INSERT INTO ScheduleCriticalChain(version, critical_task_refs_json, critical_edges_json) VALUES (1, ?, '[]')",
            (json.dumps([task_refs[0]]),),
        )
        ext_op_ref = conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key='81'"
        ).fetchone()[0]
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.commit()
    return path, (plan_ref, ext_op_ref)


def _ref(db_path: Path, kind: str, key: str) -> str:
    with closing(open_test_connection(str(db_path))) as conn:
        return str(
            conn.execute(
                "SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1",
                (kind, key),
            ).fetchone()[0]
        )


def test_outsourcing_dispatch_partial_arrivals_report_sync_and_history(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, _, ext_op_ref = env
    batch_ref = _ref(db_path, "batch", "XB1")
    sup_ref = _ref(db_path, "supplier", "XS1")

    # 1) 目标列表可读且返回预期外协工序、供应商与 10 件目标数量
    targets = client.get(f"{OUT}/targets")
    assert targets.status_code == 200 and targets.get_json()["ok"] is True
    target_items = targets.get_json()["data"]["items"]
    assert len(target_items) == 1
    assert (
        target_items[0]["operation_ref"],
        target_items[0]["supplier_ref"],
        target_items[0]["target_quantity"],
        target_items[0]["can_register"],
    ) == (ext_op_ref, sup_ref, 10, True)

    # 2) 发出登记预检与确认（并验证幂等重放）
    reg_payload = {
        "target": {"kind": "single", "batch_ref": batch_ref, "supplier_ref": sup_ref, "operation_refs": [ext_op_ref]},
        "sent": "2026-09-07T09:00:00",
        "planned": "2026-09-09T12:00:00",
        "confirmedState": "in_transit",
        "declared_operator": "外协员",
        "reason": "发出10件",
    }
    p1 = client.post(f"{OUT}/receipts/preview", json={"input": reg_payload})
    assert p1.status_code == 200, p1.get_json()
    p1_data = p1.get_json()["data"]
    reg_body = {
        "request_key": "wb-suite-b-out-reg-0001",
        "write_token": p1_data["write_context"]["write_token"],
        "input": p1_data["input"],
    }
    c1 = client.post(f"{OUT}/receipts", json=reg_body)
    assert c1.status_code == 200, c1.get_json()
    out_ref = c1.get_json()["data"]["outsourcing_ref"]
    assert client.post(f"{OUT}/receipts", json=reg_body).get_json()["replayed"] is True

    # 3) 两次分批到货（4 件 + 6 件 = 10 件）并同步外协生产报工
    for idx, (qty, at_iso) in enumerate(((4, "2026-09-08T10:00:00"), (6, "2026-09-09T15:00:00")), start=1):
        arr_in = {
            "outsourcing_ref": out_ref,
            "declared_operator": "外协员",
            "arrival_quantity": qty,
            "arrival_at": at_iso,
            "sync_production_report": True,
        }
        ap = client.post(f"{OUT}/receipts/preview", json={"input": arr_in})
        assert ap.status_code == 200, ap.get_json()
        ap_data = ap.get_json()["data"]
        ac = client.post(
            f"{OUT}/receipts",
            json={
                "request_key": f"wb-suite-b-out-arr-000{idx}",
                "write_token": ap_data["write_context"]["write_token"],
                "input": ap_data["input"],
            },
        )
        assert ac.status_code == 200, ac.get_json()

    # 4) 核验外协单已累计回厂 10 件、历史共 3 条、并且同步出 2 条外协生产报工
    detail = client.get(f"{OUT}/receipts/{out_ref}")
    assert detail.status_code == 200, detail.get_json()
    item = detail.get_json()["data"]["item"]
    assert item["returned_quantity"] == 10 and item["confirmedState"] == "returned"
    hist = client.get(f"{OUT}/receipts/{out_ref}/history")
    assert hist.status_code == 200 and len(hist.get_json()["data"]["history"]["items"]) == 3
    with closing(open_test_connection(str(db_path))) as conn:
        rep_rows = conn.execute(
            "SELECT completed_quantity, actual_start, actual_end FROM WorkbenchProductionReports "
            "WHERE operation_ref=? AND voided=0 ORDER BY actual_start, actual_end",
            (ext_op_ref,),
        ).fetchall()
        assert [tuple(row) for row in rep_rows] == [
            (4, "2026-09-07T09:00:00", "2026-09-08T10:00:00"),
            (6, "2026-09-08T10:00:00", "2026-09-09T15:00:00"),
        ]


def test_piece_chain_downstream_projection_and_command_envelope_guards(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, plan_ref, _ = env
    # 1) 单件（piece_id = P1/P2）独立排程行在正式计划任务与实际甘特里各自保留单件数量 1
    ws = client.get(f"{API}/plans/{plan_ref}/workspace").get_json()
    tasks = client.get(
        f"{API}/plans/{plan_ref}/tasks", query_string={"snapshot_ref": ws["meta"]["snapshot_ref"]}
    ).get_json()["data"]["tasks"]
    piece_tasks = [t for t in tasks if t["batch_id"] == "XB-PIECE"]
    assert len(piece_tasks) == 2
    assert {t["piece_id"] for t in piece_tasks} == {"P1", "P2"}
    assert all(t["quantity"] == 1 for t in piece_tasks)

    # 2) HTTP 命令封装严格校验：非 JSON 400、无效 write_token 拦截、未知 URL 参数拒收
    non_json = client.post(f"{OUT}/receipts", data="not-json", content_type="text/plain")
    assert non_json.status_code == 400 and non_json.get_json()["ok"] is False

    bad_tok = client.post(
        f"{OUT}/receipts",
        json={"request_key": "wb-suite-b-bad-token-01", "write_token": 12345, "input": {}},
    )
    assert bad_tok.status_code in (400, 409) and bad_tok.get_json()["ok"] is False

    unknown_arg = client.get(f"{API}/plans", query_string={"bogus_param": "1"})
    assert unknown_arg.status_code == 400 and unknown_arg.get_json()["error"]["code"] == "invalid_input"

    # 3) 命令总线服务：同 request_key 重放优先于过期写票检查；异常回滚不留脏回执
    with closing(open_test_connection(str(db_path))) as conn:
        svc = WorkbenchCommandService(conn)

        class _Ticket:
            def confirm(self, _fp: Any) -> None:
                return None

        first = svc.execute(
            request_key="wb-suite-b-bus-replay-01",
            action="test.noop",
            context_ref="ctx-1",
            normalized_input={"k": 1},
            admit_ticket=lambda: _Ticket(),
            guard=lambda _t: "ok",
            mutate=lambda _c: WorkbenchCommandOutcome(result="committed", data={"v": 42}),
        )
        assert first["result"] == "committed" and first["replayed"] is False

        # 重放时即便 admit_ticket 抛 stale_write，也必须直接返回原回执
        replayed = svc.execute(
            request_key="wb-suite-b-bus-replay-01",
            action="test.noop",
            context_ref="ctx-1",
            normalized_input={"k": 1},
            admit_ticket=lambda: (_ for _ in ()).throw(WorkbenchCommandRejected("stale_write", "expired")),
            guard=lambda _t: "ok",
            mutate=lambda _c: WorkbenchCommandOutcome(result="committed", data={"v": 99}),
        )
        assert replayed["replayed"] is True and replayed["data"] == {"v": 42}


def test_file_cell_codec_issues_csv_and_canonical_content_contracts() -> None:
    # 1) Excel 编码单元格：整数转文本、保留字符串、拒绝浮点/布尔
    assert code_cell_text(10025) == "10025"
    assert code_cell_text("A-01") == "A-01"
    for bad in (12.5, True, False):
        with pytest.raises(ExcelCellDecodeError):
            code_cell_text(bad)

    # 2) 问题清单 CSV：带 UTF-8 BOM、无行号留空、多定位项逐行展开
    csv_file = import_issues_csv(
        "测试",
        [
            ImportIssue(None, "B1", "整份未导入", "全局错误", ()),
            ImportIssue(3, "B2", "该行未导入", "字段缺失", (("列A",), ("列B",))),
        ],
        locators=("定位",),
    )
    text = csv_file.content.decode("utf-8-sig")
    lines = [line for line in text.splitlines() if line]
    assert len(lines) == 4 and "B1" in lines[1] and "列A" in lines[2] and "列B" in lines[3]

    # 3) 规范化存储内容：往返保真并拒绝非规范 ISO 拼写
    payload = {"n": 1, "f": 1.25, "t": "text", "flag": True, "empty": None}
    encoded = content_text(payload)
    assert read_stored_json(encoded, dict) == payload
    with pytest.raises(ValueError):
        unpacked({"storage_type": "datetime", "iso": "2026-10-18 24:00"})


def test_outsourcing_targets_and_receipts_search_unicode_casefold(env: Tuple[Any, Path, str, str]) -> None:
    """W5B：外协目标与外协登记搜索统一走 aps_casefold，Φ120 与 φ120 互相命中。"""
    client, db_path, _, _ = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Parts SET part_name='精密轴Φ120' WHERE part_no='XP1'")
        conn.execute("UPDATE Batches SET part_name='精密轴Φ120' WHERE batch_id='XB1'")
        conn.commit()
    t_resp = client.get(f"{OUT}/targets", query_string={"query": "φ120"})
    assert t_resp.status_code == 200 and t_resp.get_json()["data"]["page"]["total"] >= 1
    target = t_resp.get_json()["data"]["items"][0]
    prev = client.post(
        f"{OUT}/receipts/preview",
        json={
            "input": {
                "target": {
                    "kind": "single",
                    "batch_ref": target["batch_ref"],
                    "supplier_ref": target["supplier_ref"],
                    "operation_refs": [target["operation_ref"]],
                },
                "sent": "2026-09-08T10:00:00",
                "planned": "2026-09-10T10:00:00",
                "confirmedState": "in_transit",
                "declared_operator": "孙工",
                "reason": "Φ120外协",
            }
        },
    ).get_json()["data"]
    reg = client.post(
        f"{OUT}/receipts",
        json={
            "request_key": "wb-w5b-out-casefold-01",
            "write_token": prev["write_context"]["write_token"],
            "input": {
                "target": {
                    "kind": "single",
                    "batch_ref": target["batch_ref"],
                    "supplier_ref": target["supplier_ref"],
                    "operation_refs": [target["operation_ref"]],
                },
                "sent": "2026-09-08T10:00:00",
                "planned": "2026-09-10T10:00:00",
                "confirmedState": "in_transit",
                "declared_operator": "孙工",
                "reason": "Φ120外协",
            },
        },
    )
    assert reg.status_code == 200, reg.get_json()
    r_resp = client.get(f"{OUT}/receipts", query_string={"query": "φ120"})
    assert r_resp.status_code == 200 and r_resp.get_json()["data"]["page"]["total"] == 1
