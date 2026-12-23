"""One transaction for inline receipt status, immutable facts and shared command receipts."""

import pytest

from core.infrastructure.database import get_connection
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from tests.workbench.wb_ledger_support import original_rows
from tests.workbench.wb_ledger_support import outsourcing_case as _outsourcing_case  # noqa: F401


def test_double_connection_stale_and_replay_before_expired_context(outsourcing_case):
    case = outsourcing_case
    other = get_connection(str(case.path))
    try:
        preview = case.preview(case.payload())
        key = "outsourcing-double-connection-key"
        first = case.confirm(preview, conn=other, key=key)
        writer = case.writer()
        replay = writer.execute(
            preview["input"],
            request_key=key,
            admit_context=lambda *_: pytest.fail("committed replay must not resolve expired preview"),
        )
        assert replay["replayed"] is True
        assert replay["receipt_ref"] == first["receipt_ref"]
        receipt = WorkbenchCommandService(other).repo.get(key)
        assert receipt is not None
        assert WorkbenchCommandService(other).repo.public_result(receipt)["data"] == first["data"]
        with pytest.raises(WorkbenchCommandRejected) as conflict:
            case.confirm(preview, key=key, payload={**preview["input"], "reason": "different intent"})
        assert conflict.value.code == "request_key_conflict"
        ref = first["data"]["outsourcing_ref"]
        update = {
            "outsourcing_ref": ref,
            "declared_operator": "Inspector",
            "reason": "Current check",
        }
        left, right = case.preview(update), case.preview(update, other)
        second = case.confirm(left)
        with pytest.raises(WorkbenchCommandRejected) as stale:
            case.confirm(right, conn=other)
        assert stale.value.code == "stale_write"
        assert case.detail(ref)["history_count"] == 2
        stored_receipt = case.conn.execute(
            "SELECT latest_fact_ref, history_count, reason FROM WorkbenchOutsourcingReceipts WHERE outsourcing_ref=?",
            (ref,),
        ).fetchone()
        assert stored_receipt["latest_fact_ref"] == second["data"]["fact_ref"]
        assert stored_receipt["history_count"] == 2
        assert stored_receipt["reason"] == "Current check"
    finally:
        other.close()


def test_saved_receipt_documents_enforce_size_limit_while_unrelated_part_remark_is_not_stored(
    outsourcing_case, monkeypatch
):
    from core.models import workbench_outsourcing

    case = outsourcing_case
    monkeypatch.setattr(workbench_outsourcing, "MAX_BYTES", 1024)
    # Parts.remark is not persisted into Facts or Receipts after removing source_facts_json.
    case.conn.execute("UPDATE Parts SET remark=? WHERE part_no='XP1'", ("x" * 2048,))
    case.conn.commit()
    with case.reader.read_snapshot():
        targets = case.reader.targets(size=1, bind_snapshot=lambda _content: None)
    assert len(targets["items"]) == 1 and targets["page"]["total"] == 3
    first_preview = case.preview(case.payload())
    committed = case.confirm(first_preview, key="outsourcing-unrelated-part-remark-ok")
    assert committed["result"] == "committed"
    fact_columns = {row[1] for row in case.conn.execute('PRAGMA table_info("WorkbenchOutsourcingFacts")')}
    assert "source_facts_json" not in fact_columns

    # Oversized origin_json / identity_json (e.g. BatchOperations.op_type_name) is rejected and rolled back.
    case.conn.execute(
        "UPDATE BatchOperations SET op_type_name=? WHERE op_code='XO2'",
        ("热" * 500,),
    )
    case.conn.commit()
    second_payload = case.payload()
    second_payload["target"]["operation_refs"] = [case.operation_ref("XO2")]
    second_preview = case.preview(second_payload)
    with pytest.raises(WorkbenchCommandRejected) as oversized:
        case.confirm(second_preview, key="outsourcing-real-document-limit")
    assert oversized.value.code == "query_too_large" and oversized.value.status == 413
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchOutsourcingReceipts").fetchone()[0] == 1
    assert WorkbenchCommandService(case.conn).repo.get("outsourcing-real-document-limit") is None


def test_http_preview_enforces_its_actual_utf8_envelope_limit(outsourcing_case, monkeypatch):
    from core.models.workbench_outsourcing import MAX_BYTES
    from tests.workbench.wb_ledger_support import OUTSOURCING_ROOT as ROOT
    from tests.workbench.wb_ledger_support import outsourcing_api as api

    case = outsourcing_case
    case.conn.execute(
        "UPDATE BatchOperations SET op_type_name=? WHERE op_code='XO1'",
        ("工" * (MAX_BYTES // 3 + 1),),
    )
    case.conn.commit()
    before = original_rows(case.conn)
    response = api(case, monkeypatch).post(ROOT + "/receipts/preview", json={"input": case.payload()})
    assert response.status_code == 413 and response.get_json()["error"]["code"] == "query_too_large"
    assert original_rows(case.conn) == before
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts").fetchone()[0] == 0


_STATE = "确认状态必须是在途或待确认。"


@pytest.mark.parametrize(
    ("patch", "paths", "message"),
    [
        ({"declared_operator": " "}, ["declared_operator"], "请填写有效的经办人，不能留空或使用非文字内容。"),
        ({"reason": ""}, ["reason"], "请填写有效的本次核实或更正原因，不能留空或使用非文字内容。"),
        ({"sent": "2026-09-07 09:00"}, ["sent"], "登记时间格式不对，请按 2026-09-13 08:30:00 这样填写。"),
        ({"planned": "2026-02-30T12:00:00"}, ["planned"], "登记时间不是有效日期。"),
        ({"confirmedState": "lost"}, ["confirmedState"], _STATE),
        ({"planned": "2026-09-06T12:00:00"}, ["planned"], "计划回厂不能早于实际发出时间。"),
        (
            {"sent": "2026-09-11T09:00:00", "planned": "2026-09-12T09:00:00"},
            ["sent"],
            "实际发出和到货时间不能晚于当前时间。",
        ),
        # 已回厂只由累计到货件数推出，不能直接选。
        ({"confirmedState": "returned"}, ["confirmedState"], _STATE),
    ],
    ids=["operator", "reason", "time-shape", "time-day", "state", "planned-early", "sent-future", "state-returned"],
)
def test_http_preview_and_confirm_point_at_the_receipt_fields(outsourcing_case, monkeypatch, patch, paths, message):
    from tests.workbench.wb_ledger_support import OUTSOURCING_ROOT as ROOT
    from tests.workbench.wb_ledger_support import outsourcing_api as api

    case = outsourcing_case
    client = api(case, monkeypatch)
    token = client.post(ROOT + "/receipts/preview", json={"input": case.payload()}).get_json()["data"]["write_context"][
        "write_token"
    ]
    before = original_rows(case.conn)
    for path, body in (
        (ROOT + "/receipts/preview", {"input": case.payload(**patch)}),
        (
            ROOT + "/receipts",
            {"request_key": "outsourcing-field-path-01", "write_token": token, "input": case.payload(**patch)},
        ),
    ):
        response = client.post(path, json=body)
        assert response.status_code == 422, response.get_json()
        error = response.get_json()["error"]
        assert (error["code"], error["message"]) == ("invalid_input", message)
        assert error["fields"] == [{"path": field, "message": message} for field in paths]
    assert original_rows(case.conn) == before
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts").fetchone()[0] == 0


def test_concurrent_new_registration_reports_stale_write_instead_of_constraint_conflict(outsourcing_case):
    """双窗同时预览登记同一外协工序：窗口 A 先提交后，窗口 B 核票时应报 stale_write 而非同版本 constraint_conflict。"""
    case = outsourcing_case
    other = get_connection(str(case.path))
    try:
        payload = case.payload()
        left = case.preview(payload)
        right = case.preview(payload, other)
        committed = case.confirm(left, key="outsourcing-concurrent-left-001")
        assert committed["result"] == "committed"
        with pytest.raises(WorkbenchCommandRejected) as stale:
            case.confirm(right, conn=other, key="outsourcing-concurrent-right-001")
        assert (stale.value.code, stale.value.status) == ("stale_write", 409)
    finally:
        other.close()
