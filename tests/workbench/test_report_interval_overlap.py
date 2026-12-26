"""同一道工序的正时长报工段之间可以留空、不能重叠：表单逐条与 Excel 多行导入都按同一个判定当场拦下，并指出重叠的那条报工。"""

from datetime import datetime

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.projection import overlapping_segments
from core.services.workbench.execution.field_report_files_codec import decode_reports, encode_reports
from tests.workbench.wb_catalog_support import all_rows
from tests.workbench.wb_catalog_support import ledger_case as _ledger_fixture  # noqa: F401
from tests.workbench.wb_ledger_support import FIELD_BASE as BASE  # noqa: F401
from tests.workbench.wb_ledger_support import field_api as _field_api  # noqa: F401
from tests.workbench.wb_ledger_support import field_success as success


def _at(hour, minute=0):
    return datetime(2026, 9, 9, hour, minute)


def test_overlap_is_judged_between_neighbours_by_start_and_touching_spans_do_not_overlap():
    first, touching, gapped = (_at(8), _at(10), "A"), (_at(10), _at(11), "B"), (_at(13), _at(14), "C")
    assert overlapping_segments((first, touching, gapped)) is None
    assert overlapping_segments((first,)) is None and overlapping_segments(()) is None
    same = (_at(8), _at(10), "D")
    assert overlapping_segments((first, same, touching)) == (first, same)
    # 第一段很长、压住了后面第三段：按开始排序后它和紧挨着的第二段也重叠，相邻比较就能发现。
    long, inner, later = (_at(8), _at(14), "E"), (_at(9), _at(9, 30), "F"), (_at(13), _at(15), "G")
    assert overlapping_segments((long, inner, later)) == (long, inner)


def test_form_report_overlapping_another_report_of_its_operation_is_rejected_and_a_gap_is_accepted(ledger_case):
    case = ledger_case
    task = case.task(1, case.op_id)
    first = case.command("create", task, case.values(1))["data"]["rows"][0]
    before = all_rows(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as overlapping:
        case.command(
            "create",
            task,
            case.values(
                1, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=1
            ),
        )
    assert (
        overlapping.value.code,
        overlapping.value.status,
        overlapping.value.fields,
        overlapping.value.row_number,
    ) == ("constraint_conflict", 409, ("actual_start", "actual_end"), 1)
    assert str(overlapping.value) == (
        "这条报工的实际起止时间和报工单 "
        + first["report_no"]
        + "（2026-09-09 08:00:00 至 2026-09-09 10:00:00）重叠了。"
        "同一道工序的报工时段不能重叠，中间留空可以；请核对实际起止时间。"
    )
    assert all_rows(case.conn) == before

    # 首尾相接不算重叠；更正到和第一条重叠又被拦下，改成中间留空的时段才通过。
    second = case.command(
        "create",
        task,
        case.values(
            1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=1
        ),
    )
    second_row = second["data"]["rows"][0]
    assert second["result"] == "committed"
    with pytest.raises(WorkbenchCommandRejected) as corrected_onto:
        case.command(
            "correct",
            second_row["report_ref"],
            {
                "original_revision_ref": second_row["revision_ref"],
                "reason": "核对开工",
                "actual_start": "2026-09-09T09:30:00",
            },
        )
    assert corrected_onto.value.code == "constraint_conflict" and first["report_no"] in str(corrected_onto.value)
    corrected = case.command(
        "correct",
        second_row["report_ref"],
        {
            "original_revision_ref": second_row["revision_ref"],
            "reason": "午休后开工",
            "actual_start": "2026-09-09T13:00:00",
            "actual_end": "2026-09-09T14:00:00",
        },
    )
    assert corrected["result"] == "committed"
    assert [(report.actual_start, report.actual_end) for report in case.task_projection(task).reports] == [
        ("2026-09-09T08:00:00", "2026-09-09T10:00:00"),
        ("2026-09-09T13:00:00", "2026-09-09T14:00:00"),
    ]


def test_excel_row_overlapping_an_earlier_row_is_rejected_on_its_own_row(field_api):
    api, case = field_api, field_api.case
    task_ref = case.task(1, case.op_id)
    reading = api.read()
    template = api.client.post(
        BASE + "/files/template",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"], "new_rows_per_operation": 3},
    )
    assert template.status_code == 200
    tpl_rows = [
        row["values"] for row in decode_reports(template.data, parsed_times={}) if row["values"]["task_ref"] == task_ref
    ]
    assert len(tpl_rows) == 3
    first_report_no = tpl_rows[0]["report_no"]
    assert all(str(r["report_no"]).startswith("BG-T-") for r in tpl_rows)
    assert len({r["report_no"] for r in tpl_rows}) == 3
    rows = [
        dict(
            tpl_row,
            completed_quantity=1,
            actual_start=start,
            actual_end=end,
            effective_processing_hours=0.5,
            remark="",
            planned_machine_label="M1",
            planned_operator_label="O1",
        )
        for tpl_row, (start, end) in zip(
            tpl_rows,
            (
                ("2026-09-09 08:00:00", "2026-09-09 09:00:00"),
                ("2026-09-09 10:00:00", "2026-09-09 11:00:00"),
                ("2026-09-09 08:30:00", "2026-09-09 09:30:00"),
            ),
        )
    ]
    preview = success(api.upload(encode_reports(rows, summaries=(), metadata=())))["data"]
    assert preview["can_confirm"] is False
    assert [(row["row"], row["result"]) for row in preview["rows"]][-1] == (4, "rejected")
    (error,) = preview["rows"][-1]["errors"]
    assert error["code"] == "constraint_conflict"
    assert f"报工单 {first_report_no}（2026-09-09 08:00:00 至 2026-09-09 09:00:00）重叠了" in error["message"]
    assert not any(row["errors"] for row in preview["rows"][:-1])
