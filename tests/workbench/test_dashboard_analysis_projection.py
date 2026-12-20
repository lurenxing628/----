"""Compact analysis keeps execution facts and reuses its complete task scope."""

import copy

import pytest

from core.models.workbench_dashboard import DashboardAnalysisQuery
from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis
from core.services.workbench.dashboard.execution import actual
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from tests._support.gantt_current_js import run_current_js
from tests.workbench.dashboard_support import NOW, api
from tests.workbench.dashboard_support import dashboard_case as dashboard_case  # noqa: F401

BASE = "/api/workbench/v1/dashboard"
TASK_FIELDS = {"kind", "plan_ref", "operation_ref", "batch_id", "planned_start", "planned_end"}


def source_and_analysis(case):
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    reader.project(sources)
    original = copy.deepcopy(actual(sources.facts)[0][0]["source"])
    compact = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("actual"))
    assert actual(sources.facts)[0][0]["source"] == original
    return original, compact


@pytest.mark.parametrize("quantity,hours", [(2, 1.5), (None, None)])
def test_analysis_preserves_actual_values_unknowns_and_evidence_references(dashboard_case, quantity, hours):
    case = dashboard_case
    case.report(quantity=quantity, effective_processing_hours=hours)
    original, compact = source_and_analysis(case)
    row = compact["execution"][0]
    task = compact["tasks"][0]
    assert set(row) == {"source", "batch_ref"}
    assert row["source"] == {key: value for key, value in original.items() if key not in TASK_FIELDS}
    assert row["source"]["task_ref"] == task["task_ref"] and row["batch_ref"] == task["batch_ref"]
    assert task["plan_ref"] == original["plan_ref"]
    assert task["operation_ref"] == original["operation_ref"]
    assert (task["start"], task["end"]) == (original["planned_start"], original["planned_end"])
    assert row["source"]["report_refs"]
    if quantity is None:
        assert row["source"]["data_quality"] == "incomplete"
        assert row["source"]["data_gaps"]
        assert row["source"]["hours"]["effective_processing_hours"] is None
        assert row["source"]["hours"]["overrun"] is None
        assert row["source"]["completion_basis"] is None
    else:
        assert row["source"]["execution_state"] == "complete"
        assert row["source"]["confirmed_finish"] == "2026-09-09T10:20:00"
        assert row["source"]["hours"]["effective_processing_hours"] == 1.5
        assert row["source"]["hours"]["overrun"] is True
        assert row["source"]["finish_deviation_minutes"] == 20


@pytest.mark.parametrize(
    ("reported_hours", "expected_overrun", "expected_active", "expected_code", "expected_risks"),
    [
        (0.0, False, False, "no_deviation", []),
        (0.5, True, True, "processing_hours_overrun", ["processing_hours_overrun"]),
    ],
)
def test_zero_unit_hours_reports_evaluate_quota_and_reuse_planned_end_interval(
    dashboard_case, monkeypatch, reported_hours, expected_overrun, expected_active, expected_code, expected_risks
):
    from core.services.workbench.facts import execution_values

    case = dashboard_case
    case.conn.execute("UPDATE BatchOperations SET unit_us=0 WHERE id=?", (case.op,))
    case.conn.execute("UPDATE Schedule SET unit_us=0 WHERE version=1 AND op_id=?", (case.op,))
    case.conn.commit()
    case.report(quantity=2, effective_processing_hours=reported_hours, actual_end="2026-09-09T10:00:00")
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    parsed_inputs = []
    real_parse = execution_values.parse_local_datetime
    monkeypatch.setattr(
        execution_values,
        "parse_local_datetime",
        lambda value: (parsed_inputs.append(value), real_parse(value))[1],
    )
    items, summary = actual(sources.facts)
    assert parsed_inputs == ["2026-09-09T10:00:00"]
    assert summary["assessed_count"] == 1 and summary["unknown_count"] == 0
    item = items[0]
    assert item["risk"]["active"] is expected_active
    assert item["risk"]["code"] == expected_code
    assert item["source"]["risk_codes"] == expected_risks
    assert item["source"]["hours"] == {
        "effective_processing_hours": reported_hours,
        "known_effective_processing_hours": reported_hours,
        "unknown_hour_reports": 0,
        "quota_processing_hours": 0.0,
        "overrun": expected_overrun,
        "basis": "reported_processing_hours_vs_frozen_plan_quota",
        "setup_or_elapsed_hours_included": False,
    }


@pytest.mark.parametrize(
    ("unit_us", "target", "reports", "expected_quota", "expected_overrun"),
    [
        # 0.15h × 3 × 1.2 恰好是 0.54h：浮点乘法会得到 0.5399999999999999 并误判超耗。
        (540_000_000, 3, [(3, 0.54)], 0.45, False),
        (540_000_000, 3, [(3, 0.541)], 0.45, True),
    ],
)
def test_processing_hours_overrun_compares_exact_120_percent_of_quota(
    dashboard_case, unit_us, target, reports, expected_quota, expected_overrun
):
    case = dashboard_case
    case.conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (unit_us, case.op))
    case.conn.execute("UPDATE Batches SET quantity=? WHERE batch_id='DB1'", (target,))
    case.conn.execute(
        "UPDATE Schedule SET unit_us=?, quantity=? WHERE version=1 AND op_id=?",
        (unit_us, target, case.op),
    )
    case.conn.commit()
    for quantity, hours in reports:
        case.report(quantity=quantity, effective_processing_hours=hours)
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    items, _summary = actual(sources.facts)
    hours = items[0]["source"]["hours"]
    assert hours["quota_processing_hours"] == expected_quota
    assert hours["effective_processing_hours"] == sum(value for _quantity, value in reports)
    assert hours["overrun"] is expected_overrun
    assert ("processing_hours_overrun" in items[0]["source"]["risk_codes"]) is expected_overrun


def test_http_analysis_dedup_does_not_reduce_list_or_detail_evidence(dashboard_case):
    case = dashboard_case
    case.report()
    client = api(case)
    listing = client.get(BASE)
    assert listing.status_code == 200
    document = listing.get_json()
    item = next(row for row in document["data"]["items"] if row["category"] == "actual")
    assert TASK_FIELDS <= set(item["source"])
    overview = document["data"]["analysis"]
    assert overview["execution"] == [] and overview["pagination"]["totals"]["execution"] == 1
    detail = client.get(BASE + "/items/" + item["item_ref"], query_string={"snapshot_ref": document["meta"]["snapshot_ref"]})
    assert detail.status_code == 200
    assert detail.get_json()["data"]["item"]["source"] == item["source"]
    standalone = client.get(BASE + "/analysis", query_string={"section": "actual"})
    assert standalone.status_code == 200
    analysis = standalone.get_json()["data"]
    compact = analysis["execution"][0]["source"]
    assert not TASK_FIELDS.intersection(compact)
    assert compact == {key: value for key, value in item["source"].items() if key not in TASK_FIELDS}
    assert analysis["pagination"]["total"] == overview["pagination"]["totals"]["execution"]


def test_shipped_react_analysis_uses_task_identity_for_both_navigation_handlers(dashboard_case):
    client = api(dashboard_case)
    document = client.get(BASE + "/analysis", query_string={"section": "actual"}).get_json()
    program = r"""
const DashboardAnalysisPanels = h.module('DashboardAnalysisPanels.jsx').DashboardAnalysisPanels;
const data = sourceData.data;
const tasks = new Map(data.tasks.map(task => [task.task_ref, task]));
const calls = [];
h.serve({'GET /api/workbench/v1/dashboard/analysis': () => sourceData});
const mounted = h.mount(DashboardAnalysisPanels.Workspace, {
  data: {plan: data.plan},
  snapshotRef: sourceData.meta.snapshot_ref,
  category: 'actual',
  selected: null,
  onSelect: () => {},
  onCompare: () => {},
  navigate: entry => calls.push(entry),
  ownedIssues: [],
});
const tree = await mounted.settle();
const actualSection = h.walk(tree).find(node => node.props['aria-label'] === '工序执行偏差');
const buttons = h.walk(actualSection).filter(node => node.type === 'button');
assert.strictEqual(buttons.length, data.execution.length * 2);
data.execution.forEach((row, index) => {
  const task = tasks.get(row.source.task_ref);
  assert(h.text(actualSection).includes(task.batch_id + ' · ' + task.process_label));
  buttons[index * 2].props.onClick({currentTarget: {}, preventDefault() {}});
  buttons[index * 2 + 1].props.onClick({currentTarget: {}, preventDefault() {}});
  for (const [entry, view] of [[calls[calls.length - 2], 'field'], [calls[calls.length - 1], 'fieldgantt']]) {
    assert.strictEqual(entry.view, view); assert.strictEqual(entry.enabled, true);
    assert.strictEqual(entry.context.plan_ref, data.plan.plan_ref);
    assert.strictEqual(entry.context.task_ref, task.task_ref);
    assert.strictEqual(entry.context.operation_ref, task.operation_ref);
  }
});
mounted.unmount();
return {navigation_clicks: calls.length, shipped_react: true};
"""
    assert run_current_js(program, document)["result"]["navigation_clicks"] == 2


def test_each_analysis_section_owns_only_its_source_notices(dashboard_case, schema_conn):
    """概览带班表与报工两类读取说明；资源压力与逐日明细只带班表说明，执行明细只带报工说明，其余分区不带。没有正式计划时待排齐套明细不带计划说明。"""
    from core.services.workbench.dashboard.analysis import read_dashboard_analysis

    def read(conn, section, **query):
        return read_dashboard_analysis(
            conn, query=DashboardAnalysisQuery(section, **query), as_of=NOW
        )[0]

    overview, pressure = read(dashboard_case.conn, "overview"), read(dashboard_case.conn, "pressure")
    calendar = pressure["issues"]
    assert {issue["code"] for issue in calendar} == {"assignment_machine_downtime", "assignment_outside_calendar"}
    assert overview["issues"] == calendar and overview["resource_common"]["calendar_state"] == pressure["resource_common"]["calendar_state"]
    days = read(dashboard_case.conn, "resource_days", resource_ref=pressure["resources"][0]["resource_ref"])
    assert days["issues"] == calendar
    for section in ("delivery", "timeline", "actual", "material", "downtime"):
        assert read(dashboard_case.conn, section)["issues"] == [], section
    missing = read(schema_conn, "overview")
    assert [issue["code"] for issue in missing["issues"]] == ["no_official_plan"]
    for section in ("delivery", "timeline", "actual", "downtime", "pressure"):
        assert read(schema_conn, section)["issues"] == missing["issues"], section
    assert read(schema_conn, "material")["issues"] == []
