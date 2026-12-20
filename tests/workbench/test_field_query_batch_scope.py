"""现场记录查询的批次范围、计划完工日与时间范围：批次编号整串精确匹配，批次条件按版本索引读 Schedule，
完工日与时间范围在准入时一次算成微秒边界。"""

from datetime import datetime

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.execution.field_workspace_scope import normalize_scope
from core.shared.local_datetime import datetime_to_us
from data.repositories.workbench_field_query_repo import (
    WorkbenchFieldQueryRepository,
    summarize_field_matches,
)
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.schedule_batch_support import (
    assert_schedule_read_by_version_index,
    capture_statements,
    publish_batch_plan,
)


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ({"batch_ids": ["B1", "B3"]}, ["B1", "B3"]),
        ({"batch_ids": ["B4"]}, ["B4"]),
        ({"batch_ids": ["B9"]}, []),
        ({"batch_ids": ["B3", "B4"]}, ["B3", "B4"]),
        ({"plan_finish_date_from": "2026-09-09", "plan_finish_date_to": "2026-09-11"}, ["B1", "B2", "B4"]),
        ({"plan_finish_date_from": "2026-09-12", "plan_finish_date_to": "2026-09-12", "batch_ids": ["B1", "B3"]}, ["B3"]),
        ({"range_start": "2026-09-10T00:00:00", "range_end": "2026-09-11T09:00:00"}, ["B2", "B4"]),
    ],
)
def test_field_rows_match_batches_exactly_and_finish_days_inclusively(ledger_case, scope, expected):
    case = ledger_case
    publish_batch_plan(case)
    repo = WorkbenchFieldQueryRepository(case.conn)
    # 与现场读取同一条链路：先准入（完工日在准入时算成闭区间），再经生产两步入口读。
    admitted = normalize_scope(scope)
    matches = repo.field_page_matches(2, admitted.filters, finish_bounds_us=admitted.finish_bounds_us,
                                      range_bounds_us=admitted.range_bounds_us, archived=False)
    _, matched_refs, _ = summarize_field_matches(matches, selected_state=admitted.filters.get("state"))
    rows = repo.field_task_rows_by_refs(2, matched_refs, archived=False) if matched_refs else []
    # 现场记录按批次编号排序。
    assert [row["batch_id"] for row in rows] == sorted(expected)


def test_field_batch_scope_reads_schedule_through_its_version_index(ledger_case, monkeypatch):
    case = ledger_case
    publish_batch_plan(case)
    repo = WorkbenchFieldQueryRepository(case.conn)
    statements = capture_statements(monkeypatch, repo)
    scope = normalize_scope({"plan_finish_date_from": "2026-09-10", "plan_finish_date_to": "2026-09-12",
                             "batch_ids": ["B2", "B3"]})
    matches = repo.field_page_matches(2, scope.filters, finish_bounds_us=scope.finish_bounds_us,
                                      range_bounds_us=scope.range_bounds_us, archived=False)
    _, matched_refs, _ = summarize_field_matches(matches, selected_state=scope.filters.get("state"))
    rows = repo.field_task_rows_by_refs(2, matched_refs, archived=False)
    assert [row["batch_id"] for row in rows] == ["B2", "B3"]
    sql, params = statements[0]
    assert_schedule_read_by_version_index(case.conn, sql, params)
    # 宽行点查通过 json_each CROSS JOIN 命中 Schedule(task_ref) 唯一索引并按传入顺序返回。
    by_refs_sql, by_refs_params = statements[1]
    plan_steps = [
        row[3]
        for row in case.conn.execute("EXPLAIN QUERY PLAN " + by_refs_sql, by_refs_params).fetchall()
    ]
    assert any(
        ("SEARCH" in step or "USING INDEX" in step) and "(task_ref=?)" in step
        for step in plan_steps
    ), plan_steps
    assert not any("idx_schedule_version_batch" in step for step in plan_steps), plan_steps
    reversed_rows = repo.field_task_rows_by_refs(2, list(reversed(matched_refs)), archived=False)
    assert [row["task_ref"] for row in reversed_rows] == list(reversed(matched_refs))


def test_field_batch_ids_containing_nul_are_rejected_at_the_scope_boundary():
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        normalize_scope({"batch_ids": ["B1\x00other"]})
    assert (rejected.value.code, rejected.value.status, str(rejected.value)) == (
        "invalid_input", 400, "批次范围须为明确的非空批次号列表。")


@pytest.mark.parametrize("batch_ids", ["", []])
def test_field_empty_batch_scope_is_rejected_and_only_omission_means_all_batches(batch_ids):
    # 空串和空列表一样不是“全部批次”；只有不传或传 null 才不按批次筛。
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        normalize_scope({"batch_ids": batch_ids})
    assert (rejected.value.code, rejected.value.status, str(rejected.value)) == (
        "invalid_input", 400, "批次范围须为明确的非空批次号列表。")
    assert "batch_ids" not in normalize_scope({}).filters
    assert "batch_ids" not in normalize_scope({"batch_ids": None}).filters
    # 文字筛选键的空串仍表示不筛；引用键空串进入校验被拒，不静默放宽查询范围。
    assert normalize_scope({"query": ""}).filters == {}
    for ref_key in ("plan_ref", "resource_ref"):
        with pytest.raises(WorkbenchCommandRejected) as ref_rejected:
            normalize_scope({ref_key: ""})
        assert (ref_rejected.value.code, ref_rejected.value.status) == ("invalid_input", 400)


def test_field_time_range_is_parsed_once_into_microsecond_bounds_kept_with_the_plan():
    scope = normalize_scope({"range_start": "2026-09-10T00:00:00", "range_end": "2026-09-11T09:00:00"})
    bounds = (datetime_to_us(datetime(2026, 9, 10)), datetime_to_us(datetime(2026, 9, 11, 9)))
    assert scope.range_bounds_us == bounds
    assert scope.filters == {"range_start": "2026-09-10T00:00:00", "range_end": "2026-09-11T09:00:00"}
    assert scope.with_plan("a" * 48).range_bounds_us == bounds
    assert normalize_scope({}).range_bounds_us is None
    # R5-MIN09：复用 workbench_plan_scope.parse_local_time，与计划范围同口径：整秒或 6 位非零微秒。
    micro = normalize_scope({"range_start": "2026-09-10T00:00:00.123456", "range_end": "2026-09-10T00:00:00.500000"})
    assert micro.range_bounds_us == (
        datetime_to_us(datetime(2026, 9, 10, 0, 0, 0, 123456)),
        datetime_to_us(datetime(2026, 9, 10, 0, 0, 0, 500000)),
    )
    for bad_start in (
        "2026-09-10T00:00:00.5",
        "2026-09-10T00:00:00.000000",
        "2026-09-10T00:00:00.1234567",
    ):
        with pytest.raises(WorkbenchCommandRejected) as bad_micro:
            normalize_scope({"range_start": bad_start, "range_end": "2026-09-11T00:00:00"})
        assert (bad_micro.value.code, bad_micro.value.status) == ("invalid_input", 400)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        normalize_scope({"range_start": "2026-09-11T09:00:00", "range_end": "2026-09-11T09:00:00"})
    assert (rejected.value.code, str(rejected.value)) == ("invalid_input", "计划范围起止顺序无效。")


def test_field_check_task_ref_admission_and_mutual_exclusion():
    ref_a = "a" * 48
    ref_b = "b" * 48
    # 默认仅列表端点允许 check_task_ref，详情及文件路由拒绝。
    with pytest.raises(WorkbenchCommandRejected) as disallowed:
        normalize_scope({"check_task_ref": ref_a})
    assert (disallowed.value.code, disallowed.value.status) == ("invalid_input", 400)

    admitted = normalize_scope({"check_task_ref": ref_a}, allow_check_task_ref=True)
    assert admitted.filters == {}
    assert normalize_scope({"check_task_ref": None}, allow_check_task_ref=True).filters == {}

    for bad_ref in ("not-a-ref", "A" * 48, "a" * 47, 123):
        with pytest.raises(WorkbenchCommandRejected) as bad:
            normalize_scope({"check_task_ref": bad_ref}, allow_check_task_ref=True)
        assert (bad.value.code, bad.value.status) == ("invalid_input", 400)

    for conflict in (
        {"check_task_ref": ref_a, "task_ref": ref_b},
        {"check_task_ref": ref_a, "operation_ref": ref_b},
    ):
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            normalize_scope(conflict, allow_check_task_ref=True)
        assert (rejected.value.code, rejected.value.status) == ("invalid_input", 400)
