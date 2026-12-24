"""Pure JS algorithm contracts and cross-language Python/JS vocabulary, sort-column, and isspace reconciliation."""

import json
from datetime import datetime
from pathlib import Path

from core.models import workbench_outsourcing, workbench_terms
from core.models.enums import PYTHON38_ISSPACE_CODEPOINTS, RETENTION_REASON_VALUES
from core.models.objective import OBJECTIVE_SPECS
from core.models.process_route_text import parse_explicit_route, serialize_route_rows
from core.services.report.plan_labels import NOT_APPLICABLE_LABEL, UNSPECIFIED_SUPPLIER_LABEL, planned_review_labels
from core.services.workbench.facts.execution_projection import EXECUTION_STATE_TEXT
from core.services.workbench.facts.export_cells import csv_cell as py_csv_cell
from core.services.workbench.report.columns import DEFAULT_REPORT_TOPIC, REPORT_TOPICS
from core.services.workbench.report.compact_facts import ReportPlanRow
from core.shared.local_datetime import datetime_to_us
from scripts.workbench.build import build, retired_generated_assets
from tests._support.node_runtime_support import run_node

ROOT = Path(__file__).resolve().parents[2]
APP_DIR = ROOT / "frontend/workbench/app"


def _eval_esm_json(body: str) -> dict:
    script = (
        "'use strict';\n"
        "const path = require('node:path');\n"
        "const { pathToFileURL } = require('node:url');\n"
        f"const appDir = {json.dumps(str(APP_DIR))};\n"
        "const load = rel => import(pathToFileURL(path.join(appDir, rel)).href);\n"
        "(async () => {\n"
        f"{body}\n"
        "})().catch(err => { console.error(err); process.exit(1); });\n"
    )
    result = run_node(["-"], input=script, cwd=ROOT)
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_pure_js_contracts_suite():
    result = run_node([ROOT / "tests/workbench/pure_js_contracts.cjs"], cwd=ROOT, label="pure_js_contracts")
    assert "pure_js_contracts passed" in result.stdout


def test_workbench_production_assets_match_sources(tmp_path):
    output = tmp_path / "workbench"
    build(ROOT, output)
    published = ROOT / "static/workbench"
    files = [path.relative_to(output) for path in output.rglob("*") if path.is_file()]
    assert not retired_generated_assets(published, ["workbench/" + path.as_posix() for path in files])
    stale = [path for path in files if (published / path).read_bytes() != (output / path).read_bytes()]
    assert not stale, f"Rebuild with scripts/workbench/build.py: {stale}"


def test_cross_language_objectives_execution_states_and_executors_match():
    expected_objectives = {key: spec.candidate_label for key, spec in OBJECTIVE_SPECS.items()}
    start_us = datetime_to_us(datetime.fromisoformat("2026-10-09T08:00:00"))
    end_us = datetime_to_us(datetime.fromisoformat("2026-10-11T08:00:00"))
    external_samples = []
    for supplier_ref, supplier_label in (("S1", "精密外协厂"), (None, None)):
        row = ReportPlanRow(
            operation_ref="o" * 48,
            task_ref="t" * 48,
            task_plan_ref="p" * 48,
            batch_id="B1",
            op_code="B1_10",
            op_type_name="电镀",
            source="external",
            supplier_ref=supplier_ref,
            supplier_label=supplier_label,
            start_us=start_us,
            end_us=end_us,
            machine_id=None,
            operator_id=None,
            machine_name=None,
            operator_name=None,
        )
        external_samples.append(
            {
                "supplier_label": supplier_label,
                "planned_resource_label": planned_review_labels(row)["planned_resource_label"],
            }
        )

    report = _eval_esm_json(
        f"""
        const G = await load('RunGenerationContract.js');
        const T = (await load('WorkbenchTerms.js')).default;
        const E = (await load('ArrangementExecutor.js')).default;
        const objKeys = {json.dumps(list(expected_objectives), ensure_ascii=False)};
        const samples = {json.dumps(external_samples, ensure_ascii=False)};
        console.log(JSON.stringify({{
          objectives: Object.fromEntries(objKeys.map(k => [k, G.objective(k) ? G.objectiveLabel(k) : null])),
          execution_states: T.execution_states,
          retention_reasons: T.retention_reasons,
          not_applicable: T.arrangement_executors.not_applicable,
          unassigned_supplier: T.arrangement_executors.unassigned_supplier,
          external_slot: E.slot('external', '未选设备'),
          internal_supplier_slot: E.supplierSlot('internal', null),
          external_supplier_slot: E.supplierSlot('external', null),
          planned_resource_summaries: samples.map(s => E.summary('external', s.supplier_label, 'unused')),
          planned_resource_texts: samples.map(s => E.supplierText(s.supplier_label)),
        }}));
        """
    )

    assert report["objectives"] == expected_objectives
    assert report["execution_states"] == EXECUTION_STATE_TEXT
    assert tuple(report["retention_reasons"]) == RETENTION_REASON_VALUES
    assert tuple(workbench_terms.RETENTION_REASON_LABELS) == RETENTION_REASON_VALUES
    assert report["not_applicable"] == NOT_APPLICABLE_LABEL
    assert report["unassigned_supplier"] == UNSPECIFIED_SUPPLIER_LABEL
    assert report["external_slot"] == NOT_APPLICABLE_LABEL
    assert report["internal_supplier_slot"] == NOT_APPLICABLE_LABEL
    assert report["external_supplier_slot"] == UNSPECIFIED_SUPPLIER_LABEL
    expected_labels = [item["planned_resource_label"] for item in external_samples]
    assert report["planned_resource_summaries"] == expected_labels
    assert report["planned_resource_texts"] == expected_labels


def test_cross_language_backend_export_terms_match_frontend_js_tables():
    direct_term_attrs = {
        "EFFORT_QUANTITY_BASIS_LABELS": "effort_quantity_bases",
        "SETUP_STATE_LABELS": "setup_states",
        "EFFORT_ROLE_LABELS": "effort_roles",
        "PREPARATION_ALLOCATION_LABELS": "preparation_allocations",
        "EFFORT_BASIS_LABELS": "effort_basis_labels",
        "CHANGEOVER_SIDE_LABELS": "changeover_sides",
        "RESOURCE_VIEW_LABELS": "resource_views",
        "DELIVERY_COMPLETION_STATE_LABELS": "delivery_completion_states",
        "DUE_STATE_LABELS": "due_states",
        "DUE_ISSUE_LABELS": "due_issues",
        "CANDIDATE_STATUS_LABELS": "candidate_statuses",
        "REPORT_ACTION_LABELS": "report_actions",
        "REPORT_SOURCE_LABELS": "report_sources",
        "RESOURCE_STATE_LABELS": "resource_states",
        "DELIVERY_RISK_LABELS": "delivery_risks",
        "EFFORT_STATE_LABELS": "effort_states",
        "METRIC_SCOPE_LABELS": "metric_scopes",
        "DECISION_ARRANGEMENT_STATE_LABELS": "arrangement_states",
        "RECOMMENDATION_STATE_LABELS": "delta_states",
        "DECISION_DIRECTION_LABELS": "delta_directions",
        "RETENTION_REASON_LABELS": "retention_reasons",
        "PLAN_IMPACT_COLOR_TIER_LABELS": "plan_impact_color_tiers",
        "PLAN_IMPACT_ATTRIBUTION_LABELS": "plan_impact_attributions",
        "PLAN_IMPACT_REASON_LABELS": "plan_impact_reasons",
        "STRATEGY_ROLE_LABELS": "strategy_roles",
    }
    lookup_keys = {
        "DELIVERY_ISSUE_LABELS": list(workbench_terms.DELIVERY_ISSUE_LABELS),
        "SEARCH_STAGE_LABELS": list(workbench_terms.SEARCH_STAGE_LABELS),
        "SEARCH_DEPTH_TIER_LABELS": list(workbench_terms.SEARCH_DEPTH_TIER_LABELS),
        "PROCESS_FLAG_LABELS": list(workbench_terms.PROCESS_FLAG_LABELS),
        "SORT_STRATEGY_LABELS": list(workbench_terms.SORT_STRATEGY_LABELS),
        "DISPATCH_MODE_LABELS": list(workbench_terms.DISPATCH_MODE_LABELS),
        "DISPATCH_RULE_LABELS": list(workbench_terms.DISPATCH_RULE_LABELS),
        "ACTUAL_DELIVERY_COMPLETION_LABELS": list(workbench_terms.ACTUAL_DELIVERY_COMPLETION_LABELS),
        "ACTUAL_DELIVERY_RISK_LABELS": list(workbench_terms.ACTUAL_DELIVERY_RISK_LABELS),
        "INACTIVE_REASON_LABELS": list(workbench_terms.INACTIVE_REASON_LABELS),
    }

    report = _eval_esm_json(
        f"""
        const T = (await load('WorkbenchTerms.js')).default;
        const O = await load('OutsourcingContract.js');
        const RC = await load('resource-contract.js');
        const AG = await load('ActualGanttModel.js');
        const Cal = await load('CalibrationAPI.js');
        const directAttrs = {json.dumps(direct_term_attrs)};
        const keys = {json.dumps(lookup_keys)};
        const out = {{}};
        for (const [pyName, jsProp] of Object.entries(directAttrs)) out[pyName] = T[jsProp];
        out.BASELINE_KIND_LABELS = {{ candidate: T.candidate, admission_official: T.baseline_plan }};
        out.DELIVERY_ISSUE_LABELS = Object.fromEntries(keys.DELIVERY_ISSUE_LABELS.map(k => [k, T.delivery_issue(k)]));
        out.SEARCH_STAGE_LABELS = Object.fromEntries(keys.SEARCH_STAGE_LABELS.map(k => [k, T.search_stage(k)]));
        out.SEARCH_DEPTH_TIER_LABELS = Object.fromEntries(keys.SEARCH_DEPTH_TIER_LABELS.map(k => [k, T.condition_value('search_depth_tier', k)]));
        out.PROCESS_FLAG_LABELS = Object.fromEntries(keys.PROCESS_FLAG_LABELS.map(k => [k, T.process_flag(k)]));
        out.SORT_STRATEGY_LABELS = Object.fromEntries(keys.SORT_STRATEGY_LABELS.map(k => [k, T.condition_value('sort_strategy', k)]));
        out.DISPATCH_MODE_LABELS = Object.fromEntries(keys.DISPATCH_MODE_LABELS.map(k => [k, T.condition_value('dispatch_mode', k)]));
        out.DISPATCH_RULE_LABELS = Object.fromEntries(keys.DISPATCH_RULE_LABELS.map(k => [k, T.condition_value('dispatch_rule', k)]));
        out.ACTUAL_DELIVERY_COMPLETION_LABELS = Object.fromEntries(keys.ACTUAL_DELIVERY_COMPLETION_LABELS.map(k => [k, T.delivery_completion_label({{ delivery_source: k }})]));
        out.ACTUAL_DELIVERY_RISK_LABELS = Object.fromEntries(keys.ACTUAL_DELIVERY_RISK_LABELS.map(k => [k, T.delivery_risk_label(k, 'completed_actual')]));
        out.INACTIVE_REASON_LABELS = Object.fromEntries(keys.INACTIVE_REASON_LABELS.map(k => [k, RC.fieldValue('operator', 'inactive_reason', k)]));
        out.ACTUAL_GANTT_LATE_FILTER_LABELS = AG.lateLabels;
        out.ACTUAL_GANTT_FEEDBACK_FILTER_LABELS = AG.feedbackLabels;
        out.CALIBRATION_SORT_LABELS = Cal.sorts;
        out.OUTSOURCING_STATE_LABELS = O.states;
        out.OUTSOURCING_RECORDABLE_STATES = O.recordableStates;
        console.log(JSON.stringify(out));
        """
    )

    assert len(report) >= 39
    for py_name, actual in report.items():
        if py_name == "OUTSOURCING_STATE_LABELS":
            assert actual == workbench_outsourcing.STATE_LABELS
        elif py_name == "OUTSOURCING_RECORDABLE_STATES":
            assert tuple(actual) == workbench_outsourcing.RECORDABLE_STATES
        else:
            expected = getattr(workbench_terms, py_name)
            assert (tuple(actual) if isinstance(expected, tuple) else actual) == expected, py_name


def test_cross_language_report_api_sorts_match_backend_columns():
    report = _eval_esm_json(
        """
        const ReportAPI = await load('ReportAPI.js');
        const defaultSorts = Object.fromEntries(ReportAPI.topics.map(t => [t, ReportAPI.table({}, t).sort]));
        console.log(JSON.stringify({
          topics: ReportAPI.topics,
          topicLabels: ReportAPI.topicLabels,
          sorts: ReportAPI.sorts,
          defaultSorts,
          defaultTopic: ReportAPI.table({}).topic,
        }));
        """
    )
    assert report["defaultTopic"] == DEFAULT_REPORT_TOPIC
    assert report["topics"] == list(REPORT_TOPICS.keys())
    assert len(REPORT_TOPICS) > 0
    for topic, spec in REPORT_TOPICS.items():
        assert report["topicLabels"][topic] == spec.title
        assert report["sorts"][topic] == list(spec.sorts)
        assert report["defaultSorts"][topic] == spec.sorts[0]


def test_cross_language_process_route_draft_matches_python38_isspace():
    single_line_codepoints = [cp for cp in PYTHON38_ISSPACE_CODEPOINTS if cp not in (10, 13)]
    assert len(single_line_codepoints) == 27
    report = _eval_esm_json(
        f"""
        const assert = require('node:assert/strict');
        const Kit = await load('shared/contract/kit.js');
        const Draft = await load('ProcessRouteDraft.js');
        for (const cp of {json.dumps(list(PYTHON38_ISSPACE_CODEPOINTS))}) {{
          const ch = String.fromCodePoint(cp);
          assert.equal(Kit.isBlankPySpace(ch), true);
          assert.equal(Kit.trimPySpace(ch + '10' + ch), '10');
          assert.equal(Kit.hasSurroundingPySpace(ch + '10'), true);
          assert.equal(Kit.hasSurroundingPySpace('10' + ch), true);
          assert.equal(Draft.serialize([{{ seq: ch, op_type_name: ch }}]), '');
        }}
        const serializedByCp = {{}};
        for (const cp of {json.dumps(single_line_codepoints)}) {{
          const ch = String.fromCodePoint(cp);
          serializedByCp[String(cp)] = [
            Draft.serialize([{{ seq: '10', op_type_name: ch + '车削' }}]),
            Draft.serialize([{{ seq: '10', op_type_name: '车削' + ch }}]),
            Draft.serialize([{{ seq: '10', op_type_name: ch + '车削' + ch }}]),
          ];
        }}
        const nonSpace = Draft.serialize([{{ seq: '10', op_type_name: '\\u200b车削\\u200b' }}]);
        const lineSafe = JSON.stringify({{ serializedByCp, nonSpace }}).replace(
          /[\\x1c-\\x1f\\x85\\u2028\\u2029]/g,
          ch => '\\\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0')
        );
        console.log(lineSafe);
        """
    )

    assert report["nonSpace"] == "10: \u200b车削\u200b"
    assert report["nonSpace"] == serialize_route_rows([("10", "\u200b车削\u200b")])
    assert parse_explicit_route(report["nonSpace"]) == [("10", "\u200b车削\u200b")]
    for cp in single_line_codepoints:
        ch = chr(cp)
        cases = (f"{ch}车削", f"车削{ch}", f"{ch}车削{ch}")
        for name, actual in zip(cases, report["serializedByCp"][str(cp)]):
            assert actual == serialize_route_rows([("10", name)])
            assert parse_explicit_route(actual) == [("10", name)]


def test_cross_language_csv_cell_matches_backend_export_cells():
    samples = [
        None,
        "",
        "普通文本",
        '含"引号"文本',
        "'abc",
        "''",
        "'=1+1",
        "=SUM(A1:A2)",
        "  =1+1",
        "+1",
        "-2.5",
        "@cmd",
        "\tleading-tab",
        "\rleading-cr",
        "\nleading-lf",
        "000001",
        "1234567890123456",
        "1e5",
        ".5",
        0,
        12.5,
    ]
    report = _eval_esm_json(
        f"""
        const {{ csvCell }} = await load('shared/csv.js');
        const samples = {json.dumps(samples, ensure_ascii=False)};
        console.log(JSON.stringify({{ cells: samples.map(csvCell) }}));
        """
    )
    assert len(report["cells"]) == len(samples)
    for sample, js_cell in zip(samples, report["cells"]):
        py_val = py_csv_cell(sample)
        expected = py_val if type(sample) in (int, float) else '"' + py_val.replace('"', '""') + '"'
        assert js_cell == expected, f"Mismatch for {sample!r}: js={js_cell!r}, expected={expected!r}"
